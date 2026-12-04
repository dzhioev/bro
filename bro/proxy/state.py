"""The tracked children, their queued batches and applied journal events,
persisted under one lock."""

import contextlib
import dataclasses
import fcntl
import json
import os
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from bro.quest import read_chat_payload
from bro.watch_handlers import STATUS_FILENAME

ItemKind = Literal['question', 'notice', 'reply', 'end']
Wake = Literal['open', 'updated', 'reply']
# an ended child's outcome, as its end event carries it, and the text the end item shows
OutcomeReader = Callable[[dict[str, Any]], tuple[str, str]]

_STATE_FILENAME = 'queue.json'
_LOCK_FILENAME = 'queue.lock'


class ProxyError(Exception):
  """A proxy operation outside the queue's rules."""


@dataclass
class SideQuestion:
  """a question the principal asked a child about an item, and what came back:
  a reply, or a counter-question the principal answers in turn."""

  question_id: str
  text: str
  reply: Optional[str] = None
  counter_question_id: Optional[str] = None
  counter_answered: bool = False


@dataclass
class Item:
  id: int
  revision: int
  position: int
  kind: ItemKind
  text: str
  question_id: Optional[str] = None
  side_questions: list[SideQuestion] = field(default_factory=list)
  replaced: list['Item'] = field(default_factory=list)
  original_answered: bool = False

  def pending_original(self) -> Optional[str]:
    return None if self.original_answered else self.question_id

  def questions(self) -> list[tuple[str, Optional[SideQuestion]]]:
    questions: list[tuple[str, Optional[SideQuestion]]] = []
    if (original := self.pending_original()) is not None:
      questions.append((original, None))
    for side in self.side_questions:
      if side.counter_question_id is not None and not side.counter_answered:
        questions.append((side.counter_question_id, side))
    return questions


@dataclass
class Batch:
  id: int
  child: int
  items: list[Item]
  parked: bool = False

  @property
  def position(self) -> int:
    return self.items[0].position

  def move(self, position: int) -> None:
    for item in self.items:
      item.position = position

  def questions(self) -> list[tuple[Item, str, Optional[SideQuestion]]]:
    return [
      (item, question_id, counter)
      for item in self.items
      for question_id, counter in item.questions()
    ]

  def waiting_for_side_reply(self) -> bool:
    return any(side.reply is None for item in self.items for side in item.side_questions)


@dataclass
class Child:
  number: int
  quest_id: str
  label: str
  url: Optional[str] = None
  latest_memo: Optional[str] = None
  # the end event's outcome once the child has ended
  outcome: Optional[str] = None
  # the journal sequence `track` read the child's chat through: the import
  # accounts for every chat event up to it, kept or not
  tracked_through: int = 0


@dataclass
class Queue:
  children: list[Child] = field(default_factory=list)
  batches: list[Batch] = field(default_factory=list)
  next_revision: int = 1
  applied: list[str] = field(default_factory=list)

  def child(self, number: int) -> Child:
    for child in self.children:
      if child.number == number:
        return child
    raise ProxyError(f'no child ({number}) is tracked')

  def child_of_quest(self, quest_id: str) -> Optional[Child]:
    for child in self.children:
      if child.quest_id == quest_id:
        return child
    return None

  def open_batch(self) -> Optional[Batch]:
    return min(
      (batch for batch in self.batches if not batch.parked),
      key=lambda batch: batch.position,
      default=None,
    )

  def batch_for_child(self, child: int) -> Optional[Batch]:
    return next((batch for batch in self.batches if batch.child == child), None)

  def batch_for(self, child: Optional[int], batch_id: Optional[int]) -> Batch:
    if batch_id is not None:
      if child is not None:
        raise ProxyError('select a batch by batch_id or child, not both')
      for batch in self.batches:
        if batch.id == batch_id:
          return batch
      raise ProxyError(f'batch {batch_id} is no longer in the queue')
    if child is not None:
      self.child(child)
      batch = self.batch_for_child(child)
      if batch is None:
        raise ProxyError(f'child ({child}) has no batch in the queue')
      return batch
    batch = self.open_batch()
    if batch is None:
      raise ProxyError('there is no open batch' if self.batches else 'the queue is empty')
    return batch

  def find_item(self, item_id: int, *, replaced: bool = False) -> Optional[tuple[Batch, Item]]:
    for batch in self.batches:
      for item in batch.items:
        for candidate in item.replaced if replaced else (item,):
          if candidate.id == item_id:
            return batch, candidate
    return None

  def track(self, quest_id: str, label: str, url: Optional[str]) -> Child:
    if self.child_of_quest(quest_id) is not None:
      raise ProxyError(f'quest {quest_id} is already tracked')
    child = Child(len(self.children) + 1, quest_id, label, url)
    self.children.append(child)
    return child

  def _revision(self) -> int:
    revision = self.next_revision
    self.next_revision += 1
    return revision

  def _new_item(self, kind: ItemKind, text: str, **fields: Any) -> Item:
    revision = self._revision()
    return Item(revision, revision, revision, kind, text, **fields)

  def _enqueue(self, child: Child, kind: ItemKind, text: str, **fields: Any) -> None:
    item = self._new_item(kind, text, **fields)
    batch = self.batch_for_child(child.number)
    if batch is None:
      self.batches.append(Batch(item.id, child.number, [item]))
    else:
      batch.items.append(item)

  def settle(
    self, batch: Batch, through: Optional[int], *, answered: Optional[Item] = None
  ) -> list[Item]:
    removed, kept = [], []
    for item in batch.items:
      shown = through is None or item.revision <= through
      answered_without_side_exchanges = item is answered and not item.side_questions
      if (shown or answered_without_side_exchanges) and not item.questions():
        removed.append(item)
      else:
        kept.append(item)
    batch.items = kept
    if not batch.items:
      self.batches.remove(batch)
    elif batch.parked and not batch.waiting_for_side_reply():
      batch.parked = False
    return removed

  def defer(self, child: int) -> None:
    self.batch_for(child, None).move(self._revision())

  def apply(
    self,
    event: dict[str, Any],
    *,
    import_only: bool = False,
    outcome_of: Optional[OutcomeReader] = None,
  ) -> Optional[Wake]:
    mission = event['mission']
    child = self.child_of_quest(mission)
    if child is None:
      raise ProxyError(f'mission {mission} is not a tracked child')
    key = f'{mission}:{event["seq"]}'
    if not caught(event):
      raise ProxyError(f'event {key} is no chat or end of a child')
    if key in self.applied or (not import_only and event['seq'] <= child.tracked_through):
      return None
    self.applied.append(key)
    before = self.open_batch()
    joined_reply = False
    if event['transition'] == 'ended':
      if outcome_of is None:
        raise ProxyError('an end event needs the quest outcome reader')
      child.outcome, text = outcome_of(event)
      self._apply_end(child, text)
    else:
      joined_reply = self._apply_message(child, event)
    if import_only:
      return None
    if joined_reply:
      return 'reply'
    after = self.open_batch()
    if after is not before:
      return 'open'
    if after is not None and after.child == child.number and event.get('role') != 'memo':
      return 'updated'
    return None

  def _apply_message(self, child: Child, event: dict[str, Any]) -> bool:
    role = event.get('role')
    text, _ = read_chat_payload(event.get('head'))
    if role == 'memo':
      child.latest_memo = text
      return False
    if role == 'notice':
      self._enqueue(child, 'notice', text)
      return False
    if role not in ('question', 'reply'):
      raise ProxyError(f'a chat event carried an unknown role {role!r}')

    question_id = event.get('id') if role == 'question' else None
    if role == 'question' and not isinstance(question_id, str):
      raise ProxyError('a question event carried no id')
    reply_to = event.get('reply_to')
    batch = self.batch_for_child(child.number)
    if batch is not None and reply_to is not None:
      for item in batch.items:
        for side in item.side_questions:
          if side.question_id != reply_to:
            continue
          side.reply = text
          if question_id is not None:
            side.counter_question_id = question_id
          item.revision = self._revision()
          batch.parked = False
          batch.move(-item.revision)
          return True
    self._enqueue(child, role, text, question_id=question_id)
    return False

  def _apply_end(self, child: Child, text: str) -> None:
    batch = self.batch_for_child(child.number)
    if batch is None:
      self._enqueue(child, 'end', text)
      return
    # An end that strands a side question must wake the proxy relaying it.
    end = self._new_item('end', text, replaced=batch.items)
    end.position = -end.revision if batch.waiting_for_side_reply() else batch.position
    batch.items = [end]
    batch.parked = False

  def batch_view(self, batch: Batch) -> dict[str, Any]:
    child = self.child(batch.child)
    view: dict[str, Any] = {
      'batch_id': batch.id,
      'child': child.number,
      'label': child.label,
      'parked': batch.parked,
      'through': max(item.revision for item in batch.items),
      'items': [item_view(item) for item in batch.items],
      'questions': [
        {'number': number, 'item_id': item.id, 'question_id': question_id}
        for number, (item, question_id, _) in enumerate(batch.questions(), start=1)
      ],
    }
    if child.url is not None:
      view['url'] = child.url
    return view

  def status_view(self) -> dict[str, Any]:
    batch = self.open_batch()
    return {
      'open': None if batch is None else self.batch_view(batch),
      'queue_size': len(self.batches),
    }


def item_view(item: Item) -> dict[str, Any]:
  view: dict[str, Any] = {'item_id': item.id, 'kind': item.kind, 'text': item.text}
  if item.question_id is not None:
    view['question_id'] = item.question_id
  if item.side_questions:
    view['side_questions'] = [_side_view(side) for side in item.side_questions]
  if item.replaced:
    view['replaced'] = [{'kind': prior.kind, 'text': prior.text} for prior in item.replaced]
  return view


def caught(event: dict[str, Any]) -> bool:
  """whether the queue takes the event when its mission is a tracked child: the
  child's chat or its end."""
  transition = event.get('transition')
  return (transition == 'message' and event.get('from') == 'worker') or transition == 'ended'


def _side_view(side: SideQuestion) -> dict[str, Any]:
  view: dict[str, Any] = {'question_id': side.question_id, 'question': side.text}
  if side.reply is not None:
    view['reply'] = side.reply
  if side.counter_question_id is not None:
    view['counter_question_id'] = side.counter_question_id
    view['answered'] = side.counter_answered
  return view


def _decoded_item(raw: dict[str, Any]) -> Item:
  return Item(
    **{
      **raw,
      'side_questions': [SideQuestion(**side) for side in raw['side_questions']],
      'replaced': [_decoded_item(item) for item in raw['replaced']],
    }
  )


def _decoded(raw: dict[str, Any]) -> Queue:
  return Queue(
    children=[Child(**child) for child in raw['children']],
    batches=[
      Batch(**{**batch, 'items': [_decoded_item(item) for item in batch['items']]})
      for batch in raw['batches']
    ],
    next_revision=raw['next_revision'],
    applied=raw['applied'],
  )


class QueueFile:
  """the queue's file in the handler's state directory, read and replaced under its lock."""

  def __init__(self, directory: Path):
    self.directory = directory

  @property
  def status_file(self) -> Path:
    return self.directory / STATUS_FILENAME

  @property
  def lock_file(self) -> Path:
    return self.directory / _LOCK_FILENAME

  def _read(self) -> Queue:
    path = self.directory / _STATE_FILENAME
    try:
      text = path.read_text()
    except FileNotFoundError:
      return Queue()
    try:
      return _decoded(json.loads(text))
    except (KeyError, TypeError, ValueError) as error:
      raise ProxyError(f'{path} carries a malformed queue: {error}') from None

  def _write(self, queue: Queue) -> None:
    for name, text in (
      (_STATE_FILENAME, json.dumps(dataclasses.asdict(queue), ensure_ascii=False)),
      (STATUS_FILENAME, '' if not queue.batches else f'proxy: {len(queue.batches)} queued'),
    ):
      path = self.directory / name
      staging = path.with_name(f'{path.name}.{os.getpid()}.tmp')
      staging.write_text(text)
      os.replace(staging, path)

  @contextlib.contextmanager
  def changing(self) -> Generator[Queue]:
    """the queue for one change under the lock, written back when the block completes."""
    self.directory.mkdir(parents=True, exist_ok=True)
    with self.lock_file.open('a') as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      queue = self._read()
      yield queue
      self._write(queue)

  def read(self) -> Queue:
    self.directory.mkdir(parents=True, exist_ok=True)
    with self.lock_file.open('a') as lock:
      fcntl.flock(lock, fcntl.LOCK_SH)
      return self._read()
