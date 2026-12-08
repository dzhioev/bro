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
from typing import TYPE_CHECKING, Any, Literal, Optional

from bro import watch_handlers
from bro.inbox import HANDLER_NAME, armed
from bro.quest import read_chat_payload

if TYPE_CHECKING:
  from bro.watches import Store

ItemKind = Literal['question', 'notice', 'reply', 'result', 'answered']
# an ended child's outcome, as its end event carries it, and the text its result shows
OutcomeReader = Callable[[dict[str, Any]], tuple[str, str]]

_STATE_FILENAME = 'queue.json'
_LOCK_FILENAME = 'queue.lock'


class InboxError(Exception):
  """An inbox operation outside the queue's rules."""


@dataclass
class SideQuestion:
  """a question the session asked a child about an item for its principal, and
  what came back: a reply, or a counter-question the principal answers in turn."""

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
  # what the session answered on its principal's behalf, on an `answered` item
  answer: Optional[str] = None
  note: Optional[str] = None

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
  # the newest revision of the batch its principal has been shown
  shown_through: int = 0

  @property
  def position(self) -> int:
    return self.items[0].position

  @property
  def through(self) -> int:
    return max(item.revision for item in self.items)

  def unseen(self) -> bool:
    return self.through > self.shown_through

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
  target: str
  label: Optional[str] = None
  url: Optional[str] = None
  latest_memo: Optional[str] = None
  # the end event's outcome once the child has ended
  outcome: Optional[str] = None

  @property
  def name(self) -> str:
    return self.target if self.label is None else self.label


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
    raise InboxError(f'no child ({number}) is tracked')

  def child_of_quest(self, quest_id: str) -> Optional[Child]:
    for child in self.children:
      if child.quest_id == quest_id:
        return child
    return None

  def first_ready(self, *, unseen: bool = False) -> Optional[Batch]:
    """the first batch in queue order that is not parked, and has an unseen item when `unseen`."""
    return min(
      (batch for batch in self.batches if not batch.parked and (not unseen or batch.unseen())),
      key=lambda batch: batch.position,
      default=None,
    )

  def batch_for_child(self, child: int) -> Optional[Batch]:
    return next((batch for batch in self.batches if batch.child == child), None)

  def batch_for(self, child: Optional[int], batch_id: Optional[int]) -> Batch:
    if batch_id is not None:
      if child is not None:
        raise InboxError('select a batch by batch_id or child, not both')
      for batch in self.batches:
        if batch.id == batch_id:
          return batch
      raise InboxError(f'batch {batch_id} is no longer in the inbox')
    if child is not None:
      self.child(child)
      batch = self.batch_for_child(child)
      if batch is None:
        raise InboxError(f'child ({child}) has no batch in the inbox')
      return batch
    raise InboxError('select a batch by child or batch_id')

  def find_item(self, item_id: int, *, replaced: bool = False) -> Optional[tuple[Batch, Item]]:
    for batch in self.batches:
      for item in batch.items:
        for candidate in item.replaced if replaced else (item,):
          if candidate.id == item_id:
            return batch, candidate
    return None

  def item(self, item_id: int) -> tuple[Batch, Item]:
    found = self.find_item(item_id)
    if found is None:
      raise InboxError(f'item {item_id} is not in the inbox')
    return found

  def track(self, quest_id: str, target: str, label: Optional[str], url: Optional[str]) -> Child:
    if self.child_of_quest(quest_id) is not None:
      raise InboxError(f'quest {quest_id} is already tracked')
    child = Child(len(self.children) + 1, quest_id, target, label, url)
    self.children.append(child)
    return child

  def _revision(self) -> int:
    revision = self.next_revision
    self.next_revision += 1
    return revision

  def revise(self, item: Item) -> None:
    """give a changed item a new revision, so its principal has not seen it yet."""
    item.revision = self._revision()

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

  def _tidy(self, batch: Batch) -> None:
    if not batch.items:
      self.batches.remove(batch)
    elif batch.parked and not batch.waiting_for_side_reply():
      batch.parked = False

  def settle(self, batch: Batch, through: int, *, answered: Optional[Item] = None) -> list[Item]:
    """clear the batch's reports up to revision `through`, and `answered`, the
    question just answered, when it carries no side exchange."""
    removed, kept = [], []
    for item in batch.items:
      shown = item.revision <= through
      answered_without_side_exchanges = item is answered and not item.side_questions
      if (shown or answered_without_side_exchanges) and not item.questions():
        removed.append(item)
      else:
        kept.append(item)
    batch.items = kept
    self._tidy(batch)
    return removed

  def dismiss(self, item_id: int) -> Item:
    batch, item = self.item(item_id)
    if item.questions():
      raise InboxError(f'item {item_id} waits on an answer: answer it or cancel the child')
    batch.items.remove(item)
    self._tidy(batch)
    return item

  def answer_on_behalf(self, item: Item, answer: str) -> None:
    item.kind = 'answered'
    item.original_answered = True
    item.answer = answer
    self.revise(item)

  def note(self, item_id: int, text: str) -> Item:
    _, item = self.item(item_id)
    item.note = text
    self.revise(item)
    return item

  def show(self, batch: Batch) -> None:
    batch.shown_through = batch.through

  def defer(self, child: int) -> None:
    self.batch_for(child, None).move(self._revision())

  def apply(
    self, event: dict[str, Any], *, outcome_of: Optional[OutcomeReader] = None
  ) -> Optional[Child]:
    """apply one event of a tracked child; the child, or None for an event
    already applied."""
    mission = event['mission']
    child = self.child_of_quest(mission)
    if child is None:
      raise InboxError(f'mission {mission} is not a tracked child')
    key = f'{mission}:{event["seq"]}'
    if not caught(event):
      raise InboxError(f'event {key} is no chat, end or reply to a child')
    if key in self.applied:
      return None
    self.applied.append(key)
    if event['transition'] == 'ended':
      if outcome_of is None:
        raise InboxError('an end event needs the quest outcome reader')
      child.outcome, text = outcome_of(event)
      self._apply_result(child, text)
    elif event['from'] == 'owner':
      self._apply_own_reply(child, event)
    else:
      self._apply_message(child, event)
    return child

  def _apply_message(self, child: Child, event: dict[str, Any]) -> None:
    role = event.get('role')
    text, _ = read_chat_payload(event.get('head'))
    if role == 'memo':
      child.latest_memo = text
      return
    if role == 'notice':
      self._enqueue(child, 'notice', text)
      return
    if role not in ('question', 'reply'):
      raise InboxError(f'a chat event carried an unknown role {role!r}')

    question_id = event.get('id') if role == 'question' else None
    if role == 'question' and not isinstance(question_id, str):
      raise InboxError('a question event carried no id')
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
          self.revise(item)
          batch.parked = False
          batch.move(-item.revision)
          return
    self._enqueue(child, role, text, question_id=question_id)

  def _apply_own_reply(self, child: Child, event: dict[str, Any]) -> None:
    reply_to = event.get('reply_to')
    if not isinstance(reply_to, str):
      raise InboxError('a reply event carried no reply_to')
    batch = self.batch_for_child(child.number)
    if batch is None:
      return
    for item in batch.items:
      if item.pending_original() == reply_to:
        item.original_answered = True
      else:
        counter = next(
          (
            side
            for side in item.side_questions
            if side.counter_question_id == reply_to and not side.counter_answered
          ),
          None,
        )
        if counter is None:
          continue
        counter.counter_answered = True
      if item.side_questions:
        self.revise(item)
      else:
        batch.items.remove(item)
        self._tidy(batch)
      return

  def _apply_result(self, child: Child, text: str) -> None:
    batch = self.batch_for_child(child.number)
    if batch is None:
      self._enqueue(child, 'result', text)
      return
    # a result that strands a side question must reach the principal who asked it
    result = self._new_item('result', text, replaced=batch.items)
    result.position = -result.revision if batch.waiting_for_side_reply() else batch.position
    batch.items = [result]
    batch.parked = False

  def batch_view(self, batch: Batch) -> dict[str, Any]:
    child = self.child(batch.child)
    view: dict[str, Any] = {
      'batch_id': batch.id,
      'child': child.number,
      'label': child.name,
      'parked': batch.parked,
      'shown_through': batch.shown_through,
      'through': batch.through,
      'items': [
        {**item_view(item), 'unseen': item.revision > batch.shown_through} for item in batch.items
      ],
      'questions': [
        {'number': number, 'item_id': item.id, 'question_id': question_id}
        for number, (item, question_id, _) in enumerate(batch.questions(), start=1)
      ],
    }
    if child.url is not None:
      view['url'] = child.url
    if child.outcome is not None:
      view['outcome'] = child.outcome
    return view


def item_view(item: Item) -> dict[str, Any]:
  view: dict[str, Any] = {'item_id': item.id, 'kind': item.kind, 'text': item.text}
  if item.question_id is not None:
    view['question_id'] = item.question_id
  if item.kind == 'question' and item.original_answered:
    view['answered'] = True
  if item.answer is not None:
    view['answer'] = item.answer
  if item.side_questions:
    view['side_questions'] = [_side_view(side) for side in item.side_questions]
  if item.replaced:
    view['replaced'] = [item_view(prior) for prior in item.replaced]
  if item.note is not None:
    view['note'] = item.note
  return view


def caught(event: dict[str, Any]) -> bool:
  """whether the inbox takes the event when its mission is a tracked child: the
  child's chat, its end, or the session's reply to it."""
  transition = event.get('transition')
  if transition == 'ended':
    return True
  if transition != 'message':
    return False
  return event.get('from') == 'worker' or (
    event.get('from') == 'owner' and event.get('role') == 'reply'
  )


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

  @classmethod
  def of(cls, store: 'Store') -> 'QueueFile':
    """the queue file of the session watch whose store is `store`."""
    return cls(watch_handlers.state_directory(store, HANDLER_NAME))

  @property
  def status_file(self) -> Path:
    return self.directory / watch_handlers.STATUS_FILENAME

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
      raise InboxError(f'{path} carries a malformed queue: {error}') from None

  def _write(self, queue: Queue) -> None:
    for name, text in (
      (_STATE_FILENAME, json.dumps(dataclasses.asdict(queue), ensure_ascii=False)),
      (watch_handlers.STATUS_FILENAME, f'>{len(queue.batches)}' if queue.batches else ''),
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


def launch_tracked(
  store: Optional['Store'],
  launch: Callable[[], str],
  *,
  target: str,
  label: Optional[str],
  url: Optional[str],
) -> str:
  """launch a child through `launch`, which returns its quest id, and track it
  where the inbox is armed in the session watch's `store`, None for a process
  that keeps no session watch. The queue stays locked from before the launch
  until the child is tracked, so the handler, which waits on that lock, applies
  no event of the child before it."""
  if label is not None and (len(label.strip()) == 0 or not watch_handlers.single_line(label)):
    raise InboxError('a label is one non-empty line')
  if store is None or not armed(store):
    if label is not None or url is not None:
      raise InboxError('label and url name a child in the inbox, which this session has not armed')
    return launch()
  with QueueFile.of(store).changing() as queue:
    quest_id = launch()
    queue.track(quest_id, target, label, url)
  return quest_id
