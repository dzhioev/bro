"""The broker journal: mission records, ordered events, and permanent lineage."""

import asyncio
import json
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from bro.base import log
from bro.base.time_util import Moment, utc_now
from bro.broker.brotocol import (
  EMPTY_TALK,
  MAX_IDENTIFIER_BYTES,
  End,
  Message,
  Tag,
  Talk,
  encoded_text_bytes,
)
from bro.broker.runtime import Peer

MAX_RECORDS = 256
MAX_RESULT_BYTES = 2 << 20
MAX_EVENTS = 4096
MAX_EVENT_BATCH = 256
MAX_WAIT_SECONDS = 600.0
MAX_JOURNAL_TEXT_BYTES = MAX_IDENTIFIER_BYTES
ARGS_STRING_HEAD = 160
ARGS_HEAD_BYTES = 2048
MAX_MESSAGE_BYTES = 16 << 10
MAX_PENDING_QUESTIONS = 16
MAX_RECORD_MESSAGES = 32
CHAT_TRANSITIONS = frozenset({'message', 'refused', 'listening'})
WORKER_TRANSITIONS = CHAT_TRANSITIONS | {'override', 'share'}


@dataclass
class Record:
  mission_id: str
  kind: str
  type: Optional[str]
  parent: Optional[str]
  owner: Optional[Peer]
  args: dict[str, Any]
  talk: Talk
  worker: Optional[Peer] = None
  listening: bool = False
  pending: list[dict[str, Any]] = field(default_factory=list)
  messages: list[dict[str, Any]] = field(default_factory=list)
  messages_truncated: bool = False
  overrides: list[dict[str, Any]] = field(default_factory=list)
  shares: list[dict[str, Any]] = field(default_factory=list)
  chat_seq: int = 0
  state: str = 'accepted'
  accepted_at: Optional[Moment] = None
  started_at: Optional[Moment] = None
  ended_at: Optional[Moment] = None
  outcome: Optional[str] = None
  reason: Optional[str] = None
  reason_truncated: bool = False
  trail_id: Optional[str] = None
  trail_id_truncated: bool = False
  result: Optional[dict[str, Any]] = None
  result_evicted: bool = False
  settled: bool = False
  order: int = field(default=0, repr=False)

  @property
  def terminal(self) -> bool:
    return self.state in ('ended', 'denied')

  def view(self, *, include_result: bool = False, include_messages: bool = False) -> dict[str, Any]:
    view: dict[str, Any] = {
      'id': self.mission_id,
      'kind': self.kind,
      'parent': self.parent,
      'args': self.args,
      'state': self.state,
      'talk': sorted(self.talk),
      'listening': self.listening,
      'chat_seq': self.chat_seq,
    }
    if self.type is not None:
      view['type'] = self.type
    if include_messages:
      view['messages'] = self.conversation()
      view['overrides'] = list(self.overrides)
      view['shares'] = list(self.shares)
      if self.messages_truncated:
        view['messages_truncated'] = True
    else:
      view['pending'] = list(self.pending)
    for name in ('accepted_at', 'started_at', 'ended_at'):
      value = getattr(self, name)
      if value is not None:
        view[name] = value.isoformat()
    for name in ('outcome', 'reason', 'trail_id'):
      value = getattr(self, name)
      if value is not None:
        view[name] = value
    for name in ('reason_truncated', 'trail_id_truncated'):
      if getattr(self, name):
        view[name] = True
    if include_result and self.result is not None:
      view['result'] = self.result
    if include_result and self.result_evicted:
      view['result_evicted'] = True
    if self.settled:
      view['settled'] = True
    return view

  def conversation(self) -> list[dict[str, Any]]:
    """the chat tail with every open question folded in by sequence and marked `pending`,
    so one older than the tail still appears."""
    entries = {entry['seq']: entry for entry in self.messages}
    entries.update((entry['seq'], {**entry, 'pending': True}) for entry in self.pending)
    return [entries[sequence] for sequence in sorted(entries)]


@dataclass(frozen=True)
class Event:
  seq: int
  at: Moment
  mission: str
  kind: str
  type: Optional[str]
  parent: Optional[str]
  args: dict[str, Any]
  transition: str
  payload: dict[str, Any]

  def view(self) -> dict[str, Any]:
    view = {
      'seq': self.seq,
      'at': self.at.isoformat(),
      'mission': self.mission,
      'kind': self.kind,
      'parent': self.parent,
      'args': self.args,
      'transition': self.transition,
      **self.payload,
    }
    if self.type is not None:
      view['type'] = self.type
    return view


@dataclass(frozen=True)
class Lineage:
  parent: Optional[str]
  kind: str


Subscriber = Callable[[Event, Record], None]


class Journal:
  def __init__(self, *, before_accept: Callable[[str], None] | None = None):
    self._before_accept = before_accept
    self.records: OrderedDict[str, Record] = OrderedDict()
    self.lineage: dict[str, Lineage] = {}
    self._events: deque[Event] = deque(maxlen=MAX_EVENTS)
    self._visible_heads: dict[str, int] = {}
    self._subscribers: list[Subscriber] = []
    self._seq = 0
    self._order = 0
    self._result_bytes = 0
    self._changed = asyncio.Event()

  @property
  def head(self) -> int:
    return self._seq

  @property
  def first_event_seq(self) -> Optional[int]:
    return self._events[0].seq if len(self._events) > 0 else None

  def subscribe(self, subscriber: Subscriber) -> None:
    self._subscribers.append(subscriber)

  def knows(self, mission_id: str) -> bool:
    return mission_id in self.lineage

  def open(
    self,
    mission_id: str,
    kind: str,
    parent: Optional[str],
    owner: Optional[Peer],
    args: dict[str, Any],
    *,
    type: str,
    talk: Talk = EMPTY_TALK,
  ) -> Record:
    if mission_id in self.lineage:
      raise ValueError(f'mission id {mission_id!r} already exists')
    record_args = bounded_args(args)
    if self._before_accept is not None:
      self._before_accept(mission_id)
    now = utc_now()
    record = Record(
      mission_id=mission_id,
      kind=kind,
      type=type,
      parent=parent,
      owner=owner,
      args=record_args,
      talk=talk,
      accepted_at=now,
      order=self._next_order(),
    )
    self.records[mission_id] = record
    self.lineage[mission_id] = Lineage(parent, kind)
    self._append(record, 'accepted', {}, at=now)
    self._retain()
    return record

  def deny(
    self,
    mission_id: str,
    kind: str,
    parent: Optional[str],
    owner: Peer,
    args: dict[str, Any],
    reason: str,
    *,
    type: Optional[str] = None,
  ) -> Record:
    if mission_id in self.lineage:
      raise ValueError(f'mission id {mission_id!r} already exists')
    now = utc_now()
    result = {'outcome': 'denied', 'error': reason}
    bounded_reason, reason_truncated = _bounded_journal_text(reason)
    record = Record(
      mission_id=mission_id,
      kind=kind,
      type=type,
      parent=parent,
      owner=owner,
      args=bounded_args(args),
      talk=EMPTY_TALK,
      state='denied',
      ended_at=now,
      outcome='denied',
      reason=bounded_reason,
      reason_truncated=reason_truncated,
      result=result,
      settled=True,
      order=self._next_order(),
    )
    self._result_bytes += _payload_bytes(result)
    self.records[mission_id] = record
    self.lineage[mission_id] = Lineage(parent, kind)
    event_payload: dict[str, Any] = {'reason': bounded_reason}
    if reason_truncated:
      event_payload['reason_truncated'] = True
    self._append(record, 'denied', event_payload, at=now)
    self._retain()
    return record

  def end_opening(
    self,
    message: Message,
    parent: str,
    owner: Peer,
    type: str,
    result: dict[str, Any],
  ) -> None:
    mission_id = message.request_id
    if self.knows(mission_id):
      raise ValueError(f'mission id {mission_id!r} already exists')
    record = Record(
      mission_id=mission_id,
      kind=message.kind,
      type=type,
      parent=parent,
      owner=owner,
      args=bounded_args(message.args),
      talk=EMPTY_TALK,
    )
    self.records[mission_id] = record
    self.lineage[mission_id] = Lineage(parent, message.kind)
    self.end(record, result)
    self.settle(record)

  def bind(self, record: Record, worker: Peer) -> None:
    self._require_current(record)
    if record.worker is not None:
      raise RuntimeError(f'mission {record.mission_id} already has a worker')
    record.worker = worker

  def started(self, record: Record) -> bool:
    self._require_live(record)
    if record.started_at is not None:
      return False
    record.started_at = utc_now()
    record.state = 'started'
    self._append(record, 'started', {}, at=record.started_at)
    return True

  def trail(self, record: Record, trail_id: str) -> bool:
    self._require_live(record)
    if record.trail_id is not None:
      return False
    record.trail_id, record.trail_id_truncated = _bounded_journal_text(trail_id)
    event_payload: dict[str, Any] = {'trail_id': record.trail_id}
    if record.trail_id_truncated:
      event_payload['trail_id_truncated'] = True
    self._append(record, 'trail', event_payload)
    return True

  def override(self, record: Record, payload: dict[str, Any]) -> None:
    self._require_current(record)
    event = self._append(record, 'override', payload)
    record.overrides.append(event.view())
    del record.overrides[:-MAX_RECORD_MESSAGES]

  def share(self, record: Record, ref: str, sharer: Literal['owner', 'operator']) -> None:
    self._require_live(record)
    event = self._append(record, 'share', {'ref': ref, 'by': sharer})
    record.shares.append(event.view())
    del record.shares[:-MAX_RECORD_MESSAGES]

  def listening(self, record: Record) -> bool:
    self._require_live(record)
    if record.listening:
      return False
    record.listening = True
    self._append(record, 'listening', {})
    return True

  def message(self, record: Record, sender: End, message: Message) -> int:
    """journal a routed chat message and return the sequence it is journaled at."""
    return self._record_chat(record, sender, message, transition='message')

  def refused(self, record: Record, sender: End, message: Message, reason: str) -> None:
    bounded_reason, reason_truncated = _bounded_journal_text(reason)
    details: dict[str, Any] = {'reason': bounded_reason}
    if reason_truncated:
      details['reason_truncated'] = True
    self._record_chat(record, sender, message, transition='refused', details=details)

  def _record_chat(
    self,
    record: Record,
    sender: End,
    message: Message,
    *,
    transition: str,
    details: Optional[dict[str, Any]] = None,
  ) -> int:
    self._require_live(record)
    if message.type != Tag.MESSAGE:
      raise TypeError(f'chat transition needs a message envelope, got {message.type!r}')
    payload: dict[str, Any] = {
      'from': sender,
      'role': message.role,
      'head': _chat_head(message.payload, transition),
      **(details or {}),
    }
    if message.id is not None:
      payload['id'] = message.id
    if message.reply_to is not None:
      payload['reply_to'] = message.reply_to
    at = utc_now()
    sequence = self._seq + 1
    entry = {'seq': sequence, 'at': at.isoformat(), 'transition': transition, **payload}
    record.chat_seq = sequence
    record.messages.append(entry)
    if len(record.messages) > MAX_RECORD_MESSAGES:
      del record.messages[:-MAX_RECORD_MESSAGES]
      record.messages_truncated = True
    if transition == 'message':
      if message.reply_to is not None:
        record.pending = [
          pending
          for pending in record.pending
          if not (pending.get('from') != sender and pending.get('id') == message.reply_to)
        ]
      if message.id is not None:
        record.pending.append(entry)
        del record.pending[:-MAX_PENDING_QUESTIONS]
    self._append(record, transition, payload, at=at)
    return sequence

  def end(
    self,
    record: Record,
    result: dict[str, Any],
    *,
    outcome: Optional[str] = None,
    reason: Optional[str] = None,
  ) -> None:
    self._require_live(record)
    detail = result.get('detail')
    result_reason = detail.get('reason') if isinstance(detail, dict) else None
    full_reason = reason if reason is not None else result_reason
    if full_reason is not None and not isinstance(full_reason, str):
      raise TypeError('result reason must be a string')
    record.state = 'ended'
    record.pending.clear()
    record.ended_at = utc_now()
    record.order = self._next_order()
    record.result = result
    record.outcome = outcome if outcome is not None else str(result.get('outcome'))
    if full_reason is not None:
      record.reason, record.reason_truncated = _bounded_journal_text(full_reason)
    self._result_bytes += _payload_bytes(result)
    event_payload: dict[str, Any] = {'outcome': record.outcome}
    if record.reason is not None:
      event_payload['reason'] = record.reason
    if record.reason_truncated:
      event_payload['reason_truncated'] = True
    self._append(record, 'ended', event_payload, at=record.ended_at)
    self._retain()

  def settle(self, record: Record) -> None:
    if not record.terminal:
      raise ValueError(f'cannot settle live mission {record.mission_id!r}')
    if record.settled:
      return
    record.settled = True
    changed = self._changed
    self._changed = asyncio.Event()
    changed.set()

  def evicted_view(self, mission_id: str) -> Optional[dict[str, Any]]:
    lineage = self.lineage.get(mission_id)
    if lineage is None:
      return None
    return {
      'id': mission_id,
      'kind': lineage.kind,
      'parent': lineage.parent,
      'state': 'evicted',
    }

  def ancestry(self, mission_id: str) -> tuple[str, ...]:
    """The mission's ancestors, nearest parent first."""
    ancestors = []
    lineage = self.lineage.get(mission_id)
    if lineage is None:
      raise ValueError(f'unknown mission id {mission_id!r}')
    parent = lineage.parent
    while parent is not None:
      ancestors.append(parent)
      lineage = self.lineage.get(parent)
      if lineage is None:
        raise RuntimeError(f'mission {mission_id!r} has unknown ancestor {parent!r}')
      parent = lineage.parent
    return tuple(ancestors)

  def visible(self, caller: Peer, record: Record, workers: dict[Peer, str]) -> bool:
    caller_quest = workers.get(caller)
    return caller_quest is not None and record.parent == caller_quest

  def visible_by_id(self, caller: Peer, record: Record, workers: dict[Peer, str]) -> bool:
    return self.visible(caller, record, workers) or record.worker == caller

  def visible_records(self, caller: Peer, workers: dict[Peer, str]) -> list[Record]:
    records = [record for record in self.records.values() if self.visible(caller, record, workers)]
    records.sort(key=listing_position)
    return records

  def views(self, caller: Peer, workers: dict[Peer, str]) -> list[dict[str, Any]]:
    return [record.view() for record in self.visible_records(caller, workers)]

  def events_after(
    self, after: int, caller: Peer, workers: dict[Peer, str]
  ) -> tuple[int, list[dict[str, Any]]]:
    first = self.first_event_seq
    if after > 0 and first is not None and after < first - 1:
      raise ValueError(f'events gap: retained from seq {first}; re-baseline with query')
    visible = []
    for event in self._events:
      if event.seq <= after:
        continue
      record = self.records.get(event.mission)
      if record is None:
        lineage = self.lineage[event.mission]
        probe = Record(event.mission, lineage.kind, None, lineage.parent, None, {}, EMPTY_TALK)
      else:
        probe = record
      if self.visible(caller, probe, workers) or (
        probe.worker == caller and event.transition in WORKER_TRANSITIONS
      ):
        visible.append(event.view())
      if len(visible) == MAX_EVENT_BATCH:
        break
    return self.head, visible

  def visible_head(self, caller: Peer, workers: dict[Peer, str]) -> int:
    """the newest event visible to `caller`, whether or not the event ring still
    retains it; 0 when there is none."""
    caller_quest = workers.get(caller)
    return self._visible_heads.get(caller_quest, 0) if caller_quest is not None else 0

  def change_event(self) -> asyncio.Event:
    return self._changed

  def _append(
    self,
    record: Record,
    transition: str,
    payload: dict[str, Any],
    *,
    at: Optional[Moment] = None,
  ) -> Event:
    self._seq += 1
    event = Event(
      self._seq,
      at if at is not None else utc_now(),
      record.mission_id,
      record.kind,
      record.type,
      record.parent,
      record.args,
      transition,
      payload,
    )
    self._events.append(event)
    if record.parent is not None:
      self._visible_heads[record.parent] = event.seq
    if transition in WORKER_TRANSITIONS:
      self._visible_heads[record.mission_id] = event.seq
    changed = self._changed
    self._changed = asyncio.Event()
    changed.set()
    for subscriber in self._subscribers:
      try:
        subscriber(event, record)
      except Exception as error:
        log.warning('broker journal subscriber failed: %r', error)
    return event

  def _retain(self) -> None:
    while self._result_bytes > MAX_RESULT_BYTES:
      record = min(
        (
          candidate
          for candidate in self.records.values()
          if candidate.terminal and candidate.result is not None
        ),
        key=lambda candidate: candidate.order,
        default=None,
      )
      if record is None:
        break
      payload = record.result
      assert payload is not None
      self._result_bytes -= _payload_bytes(payload)
      record.result = None
      record.result_evicted = True
    while len(self.records) > MAX_RECORDS:
      record = min(
        (candidate for candidate in self.records.values() if candidate.terminal),
        key=lambda candidate: candidate.order,
        default=None,
      )
      if record is None:
        break
      self.records.pop(record.mission_id)
      if record.result is not None:
        self._result_bytes -= _payload_bytes(record.result)

  def _next_order(self) -> int:
    self._order += 1
    return self._order

  def _require_current(self, record: Record) -> None:
    if self.records.get(record.mission_id) is not record:
      raise RuntimeError(f'mission {record.mission_id} is not retained')

  def _require_live(self, record: Record) -> None:
    self._require_current(record)
    if record.terminal:
      raise RuntimeError(f'mission {record.mission_id} is already terminal')


def listing_position(record: Record) -> tuple[bool, int, str]:
  return record.terminal, -record.order, record.mission_id


def bounded_args(
  args: dict[str, Any],
  *,
  string_head: int = ARGS_STRING_HEAD,
  byte_budget: int = ARGS_HEAD_BYTES,
) -> dict[str, Any]:
  minimum_budget = _payload_bytes({'head': '', 'truncated': True})
  if string_head < 0 or byte_budget < minimum_budget:
    raise ValueError(
      f'bounded args need a non-negative string head and at least {minimum_budget} bytes'
    )
  value = _bounded_value(args, string_head)
  if not isinstance(value, dict):
    raise TypeError('bounded args must be a dict')
  if _payload_bytes(value) <= byte_budget:
    return value
  encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
  scalars = {key: inner for key, inner in value.items() if not isinstance(inner, (dict, list))}
  # a kept entry costs its own encoding plus the comma that joins it
  cost = {key: _payload_bytes({key: inner}) - 1 for key, inner in scalars.items()}
  position = {key: index for index, key in enumerate(scalars)}
  total = _payload_bytes({'head': '', 'truncated': True}) + sum(cost.values())
  for key in sorted(scalars, key=lambda key: (cost[key], position[key]), reverse=True):
    if total <= byte_budget:
      break
    total -= cost[key]
    del scalars[key]
  head = encoded[:byte_budget]
  bounded = {**scalars, 'head': head, 'truncated': True}
  while _payload_bytes(bounded) > byte_budget:
    overflow = _payload_bytes(bounded) - byte_budget
    head = head[: max(0, len(head) - overflow)]
    bounded['head'] = head
  return bounded


def oversized_message(payload: dict[str, Any]) -> Optional[str]:
  size = _payload_bytes(payload)
  if size <= MAX_MESSAGE_BYTES:
    return None
  return f'message payload of {size} bytes exceeds the {MAX_MESSAGE_BYTES}-byte bound'


def _chat_head(payload: dict[str, Any], transition: str) -> dict[str, Any]:
  # a refusal can be about the size itself, so its head is bounded rather than kept whole
  if transition == 'refused':
    return bounded_args(payload, string_head=MAX_MESSAGE_BYTES, byte_budget=MAX_MESSAGE_BYTES)
  reason = oversized_message(payload)
  if reason is not None:
    raise ValueError(reason)
  return payload


def _bounded_value(value: Any, string_head: int) -> Any:
  if isinstance(value, str):
    return value[:string_head]
  if isinstance(value, dict):
    if not all(isinstance(key, str) for key in value):
      raise TypeError('bounded object keys must be strings')
    return {key: _bounded_value(inner, string_head) for key, inner in value.items()}
  if isinstance(value, list):
    return [_bounded_value(inner, string_head) for inner in value]
  if value is None or isinstance(value, (bool, int, float)):
    return value
  raise TypeError(f'unsupported request arg value: {type(value).__name__}')


def _bounded_journal_text(value: str) -> tuple[str, bool]:
  if encoded_text_bytes(value) <= MAX_JOURNAL_TEXT_BYTES:
    return value, False
  lower = 0
  upper = len(value)
  while lower < upper:
    middle = (lower + upper + 1) // 2
    if encoded_text_bytes(value[:middle]) <= MAX_JOURNAL_TEXT_BYTES:
      lower = middle
    else:
      upper = middle - 1
  return value[:lower], True


def _payload_bytes(payload: dict[str, Any]) -> int:
  return len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode())
