"""The proxy queue's state: the tracked children, the unresolved items in queue
order, and the journal events already applied, in one JSON file both the handler
and the tools change under one lock."""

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
Wake = Literal['open', 'reply']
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
  # the journal sequence the counter-question arrived at
  counter_seq: Optional[int] = None
  counter_answered: bool = False


@dataclass
class Item:
  id: int
  child: int
  kind: ItemKind
  text: str
  # the child's question a question item replies to
  question_id: Optional[str] = None
  side_questions: list[SideQuestion] = field(default_factory=list)
  # an end item's record of the unresolved items it replaced
  replaced: list['Item'] = field(default_factory=list)
  parked: bool = False
  original_answered: bool = False

  def open_counter_question(self) -> Optional[SideQuestion]:
    """the latest-arrived counter-question still waiting for an answer, which
    `answer` replies to before the item itself."""
    waiting = [
      side
      for side in self.side_questions
      if side.counter_question_id is not None and not side.counter_answered
    ]
    return max(waiting, key=lambda side: side.counter_seq or 0, default=None)

  def counter_for(self, question_id: Optional[str], *, bound: bool) -> Optional[SideQuestion]:
    if not bound:
      return self.open_counter_question()
    if question_id is None or question_id == self.question_id:
      if self.original_answered:
        raise ProxyError(f'item {self.id} has already been answered')
      return None
    for side in self.side_questions:
      if side.counter_question_id == question_id and not side.counter_answered:
        return side
    raise ProxyError(f'item {self.id} has no unanswered counter-question {question_id}')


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
  # the unresolved items, in queue order: the first unparked item is open
  items: list[Item] = field(default_factory=list)
  next_item_id: int = 1
  # `<mission>:<journal sequence>` of every event already applied
  applied: list[str] = field(default_factory=list)

  # --- reads -------------------------------------------------------------------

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

  def open_item(self) -> Optional[Item]:
    return next((item for item in self.items if not item.parked), None)

  def item_for(self, child: Optional[int], *, item_id: Optional[int] = None) -> Item:
    if item_id is not None:
      if child is not None:
        raise ProxyError('select an item by item_id or child, not both')
      item = self.item_by_id(item_id)
      if item is None:
        raise ProxyError(f'item {item_id} is no longer in the queue')
      return item
    if child is None:
      item = self.open_item()
      if item is None:
        raise ProxyError('there is no open item' if self.items else 'the queue is empty')
      return item
    self.child(child)
    for item in self.items:
      if item.child == child:
        return item
    raise ProxyError(f'child ({child}) has no item in the queue')

  def item_by_id(self, item_id: int) -> Optional[Item]:
    for item in self.items:
      if item.id == item_id:
        return item
    return None

  def replaced_item_by_id(self, item_id: int) -> Optional[Item]:
    return next(
      (replaced for item in self.items for replaced in item.replaced if replaced.id == item_id),
      None,
    )

  def _side_question(self, child: Child, question_id: str) -> Optional[tuple[Item, SideQuestion]]:
    for item in self.items:
      if item.child != child.number:
        continue
      for side in item.side_questions:
        if side.question_id == question_id:
          return item, side
    return None

  # --- changes -----------------------------------------------------------------

  def track(self, quest_id: str, label: str, url: Optional[str]) -> Child:
    if self.child_of_quest(quest_id) is not None:
      raise ProxyError(f'quest {quest_id} is already tracked')
    child = Child(len(self.children) + 1, quest_id, label, url)
    self.children.append(child)
    return child

  def _enqueue(self, child: Child, kind: ItemKind, text: str, **fields: Any) -> Item:
    item = Item(self.next_item_id, child.number, kind, text, **fields)
    self.next_item_id += 1
    self.items.append(item)
    return item

  def resolve(self, item_id: int) -> None:
    self.items = [item for item in self.items if item.id != item_id]

  def defer(self, child: int) -> None:
    """move all of a child's unresolved items behind every other queued item (R5)."""
    self.child(child)
    deferred = [item for item in self.items if item.child == child]
    if len(deferred) == 0:
      raise ProxyError(f'child ({child}) has no item in the queue')
    self.items = [item for item in self.items if item.child != child] + deferred

  def apply(
    self,
    event: dict[str, Any],
    *,
    import_only: bool = False,
    outcome_of: Optional[OutcomeReader] = None,
  ) -> Optional[Wake]:
    """Apply one journal event of a tracked child (R1), once (R6), and return the
    wake it causes: `reply` when a side question's reply joins and opens its
    item, `open` when another item becomes open."""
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
    before = self.open_item()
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
    if self.open_item() is not before:
      return 'open'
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
    asked = None if reply_to is None else self._side_question(child, reply_to)
    if asked is None:
      self._enqueue(child, role, text, question_id=question_id)
      return False

    item, side = asked
    side.reply = text
    if question_id is not None:
      side.counter_question_id = question_id
      side.counter_seq = event['seq']
    item.parked = False
    self.items.remove(item)
    self.items.insert(0, item)
    return True

  def _apply_end(self, child: Child, text: str) -> None:
    positions = [index for index, item in enumerate(self.items) if item.child == child.number]
    replaced = [self.items[index] for index in positions]
    end = Item(
      self.next_item_id,
      child.number,
      'end',
      text,
      replaced=replaced,
    )
    self.next_item_id += 1
    self.items = [item for item in self.items if item.child != child.number]
    # Surface an end that strands an outstanding side question even with another item open.
    if any(side.reply is None for item in replaced for side in item.side_questions):
      position = 0
    else:
      position = positions[0] if positions else len(self.items)
    self.items.insert(position, end)

  def record_side_question(self, item_id: int, question_id: str, text: str) -> None:
    item = self.item_for(None, item_id=item_id)
    item.side_questions.append(SideQuestion(question_id, text))
    item.parked = True

  # --- views -------------------------------------------------------------------

  def item_view(self, item: Item) -> dict[str, Any]:
    child = self.child(item.child)
    view: dict[str, Any] = {
      'item_id': item.id,
      'child': child.number,
      'label': child.label,
      'kind': item.kind,
      'text': item.text,
    }
    if child.url is not None:
      view['url'] = child.url
    if item.parked:
      view['parked'] = True
    target = item.open_counter_question()
    answer_question_id = item.question_id if target is None else target.counter_question_id
    if answer_question_id is not None:
      view['answer_question_id'] = answer_question_id
    if len(item.side_questions) > 0:
      view['side_questions'] = [
        _side_view(side, receives_the_answer=side is target) for side in item.side_questions
      ]
    if len(item.replaced) > 0:
      view['replaced'] = [{'kind': prior.kind, 'text': prior.text} for prior in item.replaced]
    return view

  def status_view(self) -> dict[str, Any]:
    item = self.open_item()
    return {
      'open': None if item is None else self.item_view(item),
      'queue_size': len(self.items),
    }


def caught(event: dict[str, Any]) -> bool:
  """whether the queue takes the event when its mission is a tracked child: the
  child's chat or its end."""
  transition = event.get('transition')
  return (transition == 'message' and event.get('from') == 'worker') or transition == 'ended'


def _side_view(side: SideQuestion, *, receives_the_answer: bool) -> dict[str, Any]:
  view: dict[str, Any] = {'question_id': side.question_id, 'question': side.text}
  if side.reply is not None:
    view['reply'] = side.reply
  if side.counter_question_id is not None:
    view['counter_question_id'] = side.counter_question_id
    view['answered'] = side.counter_answered
  if receives_the_answer:
    view['receives_the_answer'] = True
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
    items=[_decoded_item(item) for item in raw['items']],
    next_item_id=raw['next_item_id'],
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
      (STATUS_FILENAME, '' if len(queue.items) == 0 else f'proxy: {len(queue.items)} queued'),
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
