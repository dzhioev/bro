"""Record projection, index folding, and the installed projector registry."""

import importlib.metadata
import json
import math
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property, wraps
from typing import Any, Literal, NoReturn, NotRequired, TypedDict, cast, get_args

from bro.llm import wires
from bro.llm.records import Call, DecodedCall, Message as TextPart, Reasoning, Unknown
from bro.trails.model import (
  CreditedCall,
  Declared,
  Fold,
  FoldIndex,
  Record,
  RowEntry,
  Stamp,
  StoredRow,
  canonical_json_bytes,
  is_record_format,
)

ENTRY_POINT_GROUP = 'bro.trail_projectors'

MessageType = Literal[
  'system_prompt',
  'user_input',
  'notification',
  'llm_call',
  'reasoning',
  'assistant',
  'tool_call',
  'tool_result',
  'error',
  'harness_event',
]
MESSAGE_TYPES = frozenset(get_args(MessageType))
IndexState = Literal['absent', 'current', 'behind', 'older', 'newer']


class Source(TypedDict):
  """Response parts keep their wire position; one wire item can emit several messages."""

  step: int
  index: int


class Message(TypedDict):
  type: MessageType
  ts: str | None
  source: Source
  content: NotRequired[Any]
  raw: NotRequired[Any]
  event: NotRequired[str]
  model: NotRequired[str]
  response_id: NotRequired[str]
  missing_wire: NotRequired[str]
  service_tier: NotRequired[str]
  stop: NotRequired[str]
  terminal: NotRequired[bool]
  tool_name: NotRequired[str | None]
  call_id: NotRequired[str | None]
  arguments: NotRequired[Any]
  is_error: NotRequired[bool]
  isMeta: NotRequired[bool]
  isSidechain: NotRequired[bool]
  interrupted: NotRequired[bool]


@dataclass(frozen=True)
class StoredTools:
  """A tool list the store holds under its digest."""

  sha256: str


@dataclass(frozen=True)
class Projector:
  format: str
  fold_revision: int
  messages_revision: int
  versions: frozenset[int]
  fold: Callable[[Fold, int, str], tuple[Fold, RowEntry]]
  messages: Callable[[int, str], list[Message]]
  message_types: frozenset[MessageType]
  owner: Callable[[Declared], str | None]
  system_prompt: Callable[[Iterable[str]], str | None]
  tools: Callable[[Iterable[str]], list | StoredTools | None]

  def __post_init__(self) -> None:
    if not is_record_format(self.format):
      raise ValueError(f'invalid projector format {self.format!r}')
    for revision in (self.fold_revision, self.messages_revision):
      if type(revision) is not int or revision <= 0:
        raise ValueError('projector revisions must be positive integers')
    if not self.versions or any(
      type(version) is not int or version < 0 for version in self.versions
    ):
      raise ValueError('projector versions must be non-negative integers')
    if self.message_types - MESSAGE_TYPES:
      raise ValueError('projector declares unknown message types')

  @property
  def by(self) -> str:
    return f'{self.format}@{self.fold_revision}'


class ProjectorRegistry:
  def __init__(self) -> None:
    self._projectors: dict[str, Projector] = {}

  @cached_property
  def _entries(self) -> dict[str, importlib.metadata.EntryPoint]:
    entries: dict[str, importlib.metadata.EntryPoint] = {}
    for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
      if not is_record_format(entry.name):
        raise ValueError(f'invalid projector entry point {entry.name!r}')
      if entry.name in entries:
        raise ValueError(f'duplicate trail projector {entry.name!r}')
      entries[entry.name] = entry
    return entries

  def _load(self, name: str) -> Projector:
    if name not in self._projectors:
      entry = self._entries[name]
      distribution = entry.dist.name if entry.dist is not None else entry.module
      try:
        projector = entry.load()
      except (ImportError, TypeError) as error:
        error_type = ImportError if isinstance(error, ImportError) else TypeError
        raise error_type(
          f'cannot load trail projector {name!r} from {distribution!r}; '
          f'expected the projector contract with fold_revision and messages_revision: {error}'
        ) from error
      if not isinstance(projector, Projector) or projector.format != name:
        raise TypeError(
          f'trail projector {name!r} from {distribution!r} must load a Projector of the same format'
        )
      self._projectors[name] = projector
    return self._projectors[name]

  def require(self, name: str) -> Projector:
    if name not in self._entries:
      raise ValueError(f'no installed trail projector named {name!r}')
    return self._load(name)

  def projectors(self) -> Iterator[Projector]:
    return (self._load(name) for name in self._entries)

  def get(self, record: Record) -> Projector | None:
    name = record['format']
    if name not in self._entries:
      return None
    projector = self._load(name)
    return projector if record['version'] in projector.versions else None


registry = ProjectorRegistry()


def empty_fold() -> Fold:
  return {'usage': {}, 'kinds': {}, 'turns': 0}


def stamp_index(projector: Projector, fold: Fold, through: int) -> FoldIndex:
  return {**fold, 'by': projector.by, 'through': through}


def fold_summary(index: FoldIndex) -> Fold:
  return cast(Fold, {name: value for name, value in index.items() if name in Fold.__annotations__})


def index_state(index: Stamp | None, extent: int, projector: Projector | None) -> IndexState:
  if index is None:
    return 'absent'
  if projector is None:
    return 'newer'
  format_name, _, revision = index['by'].partition('@')
  if format_name != projector.format:
    raise ValueError('index projector format does not match record format')
  if int(revision) > projector.fold_revision:
    return 'newer'
  if int(revision) < projector.fold_revision:
    return 'older'
  return 'current' if index['through'] == extent else 'behind'


def fold_rows(
  projector: Projector,
  rows: Iterable[StoredRow],
  *,
  emit_entry: Callable[[int, RowEntry], None],
) -> FoldIndex:
  fold = empty_fold()
  through = 0
  for row in rows:
    if row['step'] != through:
      raise ValueError(f'expected row at step {through}, got {row["step"]}')
    fold, entry = projector.fold(fold, through, row['record'])
    emit_entry(through, entry)
    through += 1
  return stamp_index(projector, fold, through)


def _not_json(value: str) -> NoReturn:
  raise ValueError(f'invalid json number {value}')


def _finite_float(value: str) -> float:
  number = float(value)
  if not math.isfinite(number):
    _not_json(value)
  return number


def parse_record(record: str) -> dict[str, Any] | None:
  try:
    value = json.loads(record, parse_constant=_not_json, parse_float=_finite_float)
    if '\\u' in record:
      canonical_json_bytes(value)
  except (ValueError, RecursionError):
    return None
  return value if isinstance(value, dict) else None


def count_kind(fold: Fold, kind: str, *, turn: bool = False) -> Fold:
  kinds = fold['kinds']
  return {**fold, 'kinds': {**kinds, kind: kinds.get(kind, 0) + 1}, 'turns': fold['turns'] + turn}


def call_from_response(response: dict) -> CreditedCall:
  model = response.get('model')
  usage = response.get('usage')
  call: CreditedCall = {
    'model': model if isinstance(model, str) and model else 'unknown',
    'usage': usage if isinstance(usage, dict) else {},
  }
  tier = response.get('service_tier')
  if isinstance(tier, str):
    call['service_tier'] = tier
  return call


def add_usage(fold: Fold, model: str, usage: dict) -> Fold | None:
  totals = fold['usage']
  try:
    updated = _add_numeric_leaves(totals.get(model, {}), usage)
    canonical_json_bytes({'usage': {model: updated}})
  except (ValueError, RecursionError, OverflowError):
    return None
  return {**fold, 'usage': {**totals, model: updated}}


def _add_numeric_leaves(left: dict, right: dict) -> dict:
  result = dict(left)
  for key, value in right.items():
    previous = left.get(key)
    if isinstance(value, dict):
      result[key] = _add_numeric_leaves(previous if isinstance(previous, dict) else {}, value)
    elif type(value) in (int, float):
      result[key] = previous + value if type(previous) in (int, float) else value
  return result


def message(
  step: int, timestamp: str | None, type: MessageType, index: int = 0, **fields: Any
) -> Message:
  return cast(
    Message, {'type': type, 'ts': timestamp, 'source': {'step': step, 'index': index}, **fields}
  )


def raw_message(
  step: int, record: str, timestamp: str | None = None, **fields: Any
) -> list[Message]:
  return [message(step, timestamp, 'harness_event', raw=record, **fields)]


def _decoded_part_messages(step: int, timestamp: str | None, decoded: DecodedCall) -> list[Message]:
  messages: list[Message] = []
  for part in decoded.parts:
    if isinstance(part, Reasoning):
      messages.append(message(step, timestamp, 'reasoning', part.index, content=part.text))
    elif isinstance(part, TextPart):
      messages.append(
        message(
          step,
          timestamp,
          'assistant',
          part.index,
          content=part.text,
          terminal=decoded.terminal and not part.commentary,
        )
      )
    elif isinstance(part, Call):
      messages.append(
        message(
          step,
          timestamp,
          'tool_call',
          part.index,
          tool_name=part.name,
          call_id=part.call_id,
          arguments=part.arguments,
        )
      )
    elif isinstance(part, Unknown):
      messages.append(message(step, timestamp, 'harness_event', part.index, raw=part.raw))
  return messages


def response_messages(
  step: int,
  record: str,
  timestamp: str | None,
  wire: str,
  response: dict,
  *,
  stopped: str | None = None,
) -> list[Message]:
  try:
    decoder = wires.registry.get(wire)
  except wires.WireUnavailable:
    return raw_message(step, record, timestamp, missing_wire=wire)
  try:
    decoded = decoder.decode(response)
  except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
    return raw_message(step, record, timestamp)
  fields: dict[str, Any] = {'model': decoded.model}
  response_id = response.get('id')
  if isinstance(response_id, str):
    fields['response_id'] = response_id
  service_tier = response.get('service_tier')
  if isinstance(service_tier, str):
    fields['service_tier'] = service_tier
  stop = decoded.stop if stopped is None else stopped
  if stop != 'completed':
    fields['stop'] = stop
  return [
    message(step, timestamp, 'llm_call', **fields),
    *_decoded_part_messages(step, timestamp, decoded),
  ]


def serializable_messages(
  project: Callable[[int, str], list[Message]],
) -> Callable[[int, str], list[Message]]:
  @wraps(project)
  def checked(step: int, record: str) -> list[Message]:
    events = project(step, record)
    try:
      canonical_json_bytes(events)
    except (ValueError, RecursionError):
      return raw_message(step, record, events[0]['ts'])
    return events

  return checked
