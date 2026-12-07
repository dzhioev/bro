"""Adapt trails-server read responses into semantic display records."""

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from bro.trails import reading
from bro.trails.derivations import Derivation, stamp_state
from bro.trails.display.core import DisplayDataError
from bro.trails.display.records import (
  AssistantText,
  DisplayRecord,
  Error,
  HarnessEvent,
  InterimAssistantText,
  LineageNode,
  LLMCall,
  NativeStep,
  Notice,
  Origin,
  Reasoning,
  RecordedSource,
  SegmentBoundary,
  SystemPrompt,
  ToolCall,
  ToolResult,
  TrailListRow,
  TrailMetadata,
  UserInput,
)
from bro.trails.lineage import ForkCycle, fork_ancestors
from bro.trails.model import (
  BuildStamp,
  CallPointer,
  Header,
  NoProjector,
  Row,
  TrailNotFound,
  TrailPointer,
)
from bro.trails.projectors import MESSAGE_TYPES, Projector, registry
from bro.trails.store import TrailsStore


def _require_string(value: Any, name: str, *, nonempty: bool = False) -> str:
  if not isinstance(value, str) or nonempty and len(value) == 0:
    qualifier = 'a non-empty string' if nonempty else 'a string'
    raise ValueError(f'{name} must be {qualifier}')
  return value


def _require_integer(value: Any, name: str) -> int:
  if not isinstance(value, int) or isinstance(value, bool) or value < 0:
    raise ValueError(f'{name} must be a non-negative integer')
  return value


def _text_content(value: Any, name: str) -> str:
  if isinstance(value, str):
    return value
  if not isinstance(value, list):
    raise ValueError(f'{name} must be a string or content-block list')
  parts: list[str] = []
  for block in value:
    if not isinstance(block, dict):
      raise ValueError(f'{name} content blocks must be objects')
    if block.get('type') != 'text':
      continue
    parts.append(_require_string(block.get('text'), f'{name} text block'))
  return '\n'.join(parts)


def _error_content(value: Any, name: str) -> Any:
  if isinstance(value, (str, list)):
    return _text_content(value, name)
  return value


@contextmanager
def _trail_provenance(trail_id: str) -> Iterator[None]:
  """Malformed recorded data leaves as a display error naming the trail it came from."""
  try:
    yield
  except DisplayDataError:
    raise
  except (KeyError, TypeError, ValueError) as exception:
    raise DisplayDataError(f'malformed recorded trail {trail_id}: {exception}') from exception


def _format_timestamp(timestamp: Any) -> str:
  if timestamp is None:
    return '-'
  return _require_string(timestamp, 'timestamp', nonempty=True).replace('T', ' ')[:19]


def _format_duration(seconds: float) -> str:
  whole_seconds = int(seconds)
  if whole_seconds < 60:
    return f'{whole_seconds}s'
  if whole_seconds < 3600:
    return f'{whole_seconds // 60}m {whole_seconds % 60}s'
  hours, remainder = divmod(whole_seconds, 3600)
  return f'{hours}h {remainder // 60}m'


def _format_end(header: Header) -> str:
  end = header['end']
  if end is None:
    return 'live'
  reason = end['inference'] if 'inference' in end else end['reason']
  duration = datetime.fromisoformat(end['at']) - datetime.fromisoformat(header['started_at'])
  return f'{_format_timestamp(end["at"])} ({reason}, {_format_duration(duration.total_seconds())})'


def _format_summon(pointer: TrailPointer | CallPointer) -> str:
  if 'call_id' in pointer:
    return f'{pointer["trail_id"]} @ step {pointer["step"]}: call {pointer["call_id"]}'
  return pointer['trail_id']


def _record_format(header: Header) -> str:
  record = header['record']
  return f'{record["format"]} v{record["version"]}'


def _index_status(header: Header, projector: Projector | None) -> str | None:
  index = header['index']
  if index is None:
    return 'absent'
  if index['through'] != header['extent'] or (
    projector is not None and index['by'] != projector.by
  ):
    return f'behind ({index["by"]} through {index["through"]}/{header["extent"]})'
  return None


def _stamp_status(
  header: Header, projector: Projector | None, derivation: Derivation, stamp: BuildStamp | None
) -> str:
  extent = header['extent']
  state = stamp_state(derivation, stamp, header['id'], extent, projector)
  if stamp is None:
    return state
  status = f'{state} ({stamp["by"]} through {stamp["through"]}/{extent})'
  if (failure := stamp.get('failed')) is not None:
    status += f'; failed at step {failure["step"]}: {failure["error"]}'
  return status


def _model(header: Header) -> str | None:
  model = header['run'].get('recipe', {}).get('model')
  return model if isinstance(model, str) else None


class MessageAdapter:
  """Projected messages as display records, without a storage dependency."""

  def __init__(self):
    self._source_occurrences: dict[tuple[str, int, int], int] = {}

  def message_records(
    self, trail_id: str, messages: Iterable[Mapping[str, Any]]
  ) -> list[DisplayRecord]:
    records: list[DisplayRecord] = []
    for message in messages:
      records.append(self._message_record(trail_id, message))
    return records

  def _message_record(self, trail_id: str, message: Mapping[str, Any]) -> DisplayRecord:
    source = self._message_source(trail_id, message)
    try:
      message_type = _require_string(message.get('type'), 'message type', nonempty=True)
      if message_type not in MESSAGE_TYPES:
        raise ValueError(f'unknown message type {message_type!r}')
      timestamp = message.get('ts')
      if timestamp is not None:
        timestamp = _require_string(timestamp, 'message timestamp', nonempty=True)
      occurrence_key = (trail_id, source.step_id, source.index)
      occurrence = self._source_occurrences.get(occurrence_key, 0)
      self._source_occurrences[occurrence_key] = occurrence + 1
      common = {
        'key': (f'recorded:{trail_id}:message:{source.step_id}:{source.index}:{occurrence}'),
        'origin': Origin.RECORDED,
        'source': source,
        'timestamp': timestamp,
      }
      if message_type == 'system_prompt':
        return SystemPrompt(
          content=_text_content(message.get('content'), 'system prompt'), **common
        )
      if message_type == 'notification':
        content = message.get('content')
        event = message.get('event')
        if event is not None:
          event = _require_string(event, 'notification event', nonempty=True)
        return Notice(
          content=content if isinstance(content, dict) else _text_content(content, 'notification'),
          event=event,
          **common,
        )
      if message_type == 'user_input':
        is_meta = message.get('isMeta', False)
        is_sidechain = message.get('isSidechain', False)
        if not isinstance(is_meta, bool) or not isinstance(is_sidechain, bool):
          raise ValueError('user markers must be booleans')
        return UserInput(
          content=_text_content(message.get('content'), 'user input'),
          is_meta=is_meta,
          is_sidechain=is_sidechain,
          **common,
        )
      if message_type == 'reasoning':
        return Reasoning(content=_text_content(message.get('content'), 'reasoning'), **common)
      if message_type == 'assistant':
        content = _text_content(message.get('content'), 'assistant content')
        terminal = message.get('terminal')
        if terminal is not None and not isinstance(terminal, bool):
          raise ValueError('assistant terminal must be a boolean when present')
        record_type = InterimAssistantText if terminal is False else AssistantText
        return record_type(content=content, **common)
      if message_type == 'llm_call':
        return LLMCall(
          model=_require_string(message.get('model'), 'llm_call model', nonempty=True),
          usage=None,
          **common,
        )
      if message_type == 'tool_call':
        if 'arguments' not in message:
          raise ValueError('tool_call arguments are required')
        return ToolCall(
          call_id=_require_string(message.get('call_id'), 'tool_call call_id', nonempty=True),
          tool_name=_require_string(message.get('tool_name'), 'tool_call tool_name', nonempty=True),
          arguments=message['arguments'],
          **common,
        )
      if message_type == 'tool_result':
        if 'content' not in message:
          raise ValueError('tool_result content is required')
        tool_name = message.get('tool_name')
        if tool_name is not None:
          tool_name = _require_string(tool_name, 'tool_result tool_name', nonempty=True)
        is_error = message.get('is_error', False)
        if not isinstance(is_error, bool):
          raise ValueError('tool_result is_error must be a boolean')
        return ToolResult(
          call_id=_require_string(message.get('call_id'), 'tool_result call_id', nonempty=True),
          tool_name=tool_name,
          result=message['content'],
          is_error=is_error,
          **common,
        )
      if message_type == 'error':
        return Error(content=_error_content(message.get('content'), 'error content'), **common)
      if message_type == 'harness_event':
        if 'raw' not in message:
          raise ValueError('harness_event raw body is required')
        raw = message['raw']
        event = raw.get('type') if isinstance(raw, dict) else None
        return HarnessEvent(
          event=event if isinstance(event, str) else 'harness_event', body=raw, **common
        )
      raise AssertionError(f'unhandled known message type: {message_type}')
    except (KeyError, TypeError, ValueError) as exception:
      raise DisplayDataError(
        f'malformed recorded message at {trail_id}:{source.step_id}:{source.index}: {exception}',
        source=source,
      ) from exception

  @staticmethod
  def _message_source(trail_id: str, message: Mapping[str, Any]) -> RecordedSource:
    if not isinstance(message, Mapping):
      raise DisplayDataError(f'malformed recorded message in trail {trail_id!r}: expected object')
    source = message.get('source')
    if not isinstance(source, dict):
      raise DisplayDataError(
        f'malformed recorded message in trail {trail_id!r}: source must be an object'
      )
    try:
      return RecordedSource(
        trail_id,
        _require_integer(source.get('step'), 'message source step'),
        _require_integer(source.get('index'), 'message source index'),
      )
    except ValueError as exception:
      raise DisplayDataError(
        f'malformed recorded message in trail {trail_id!r}: {exception}'
      ) from exception


class RecordedAdapter(MessageAdapter):
  """Stateful converter for one recorded display session."""

  def __init__(self, client: TrailsStore):
    self.client = client
    self._raw_notices: set[str] = set()
    super().__init__()

  def conversation_records(self, header: Header, *, chain: bool = False) -> Iterator[DisplayRecord]:
    with _trail_provenance(header['id']):
      yield self.trail_metadata(header)
      if not chain or 'forked_from' not in header:
        yield from self.segment_records(header, extent=header['extent'])
        return
      segments: list[tuple[Header, int]] = []
      broken: str | None = None
      try:
        for segment, bound in fork_ancestors(header, self.client.get_trail):
          extent = segment['extent']
          segments.append((segment, extent if bound is None else min(extent, bound + 1)))
          if bound is not None and bound >= extent:
            broken = f'fork step {bound} lies past the {extent} rows trail {segment["id"]} holds'
            break
      except (TrailNotFound, ForkCycle) as error:
        broken = str(error)
      if broken is not None:
        yield Notice(
          key=f'recorded:{header["id"]}:broken-chain',
          origin=Origin.RECORDED,
          content=f'fork chain breaks: {broken}',
        )
      for segment, extent in reversed(segments):
        edge = segment.get('forked_from')
        yield SegmentBoundary(
          key=f'recorded:{segment["id"]}:segment-boundary',
          origin=Origin.RECORDED,
          timestamp=segment['started_at'],
          trail_id=segment['id'],
          edge_kind=None if edge is None else edge['kind'],
        )
        yield from self.segment_records(segment, extent=extent)

  def segment_records(
    self, header: Header, *, extent: int, tail_from: int | None = None
  ) -> Iterator[DisplayRecord]:
    trail_id = header['id']
    with _trail_provenance(trail_id):
      try:
        messages = reading.messages(self.client, header, extent=extent, tail_from=tail_from)
      except NoProjector as error:
        if trail_id not in self._raw_notices:
          yield Notice(
            key=f'recorded:{trail_id}:raw-records',
            origin=Origin.RECORDED,
            content=f'{error}; showing raw records',
          )
        yield from self.native_step_records(header, extent=extent, tail_from=tail_from)
        self._raw_notices.add(trail_id)
      else:
        yield from self.message_records(trail_id, messages)

  def native_step_records(
    self, header: Header, *, extent: int, tail_from: int | None = None
  ) -> Iterator[NativeStep]:
    for row in self.client.collect_rows(header['id'], extent=extent, tail_from=tail_from):
      yield self.native_step(row)

  def trail_metadata(self, header: Header) -> TrailMetadata:
    trail_id, run, index = header['id'], header['run'], header['index']
    projector = registry.get(header['record'])
    fields: list[tuple[str, Any]] = [
      ('trail', trail_id),
      ('record', _record_format(header)),
      ('started', _format_timestamp(header['started_at'])),
      ('ended', _format_end(header)),
    ]
    fields.extend((key, run[key]) for key in ('harness', 'interactive', 'surface'))
    fields.extend((key, run.get(key, 'absent')) for key in ('bro', 'version', 'hold', 'recipe'))
    fields.extend(
      (label, run[key])
      for key, label in (
        ('harness_version', 'harness version'),
        ('launch', 'launch'),
        ('location', 'location'),
        ('git', 'git'),
        ('launch_context', 'launch context'),
        ('summoner_session', 'summoner session'),
      )
      if key in run
    )
    if 'forked_from' in header:
      edge = header['forked_from']
      fields.append(('forked from', f'{edge["trail_id"]} @ step {edge["step"]} ({edge["kind"]})'))
    if 'summoned_by' in header:
      fields.append(('summoned by', _format_summon(header['summoned_by'])))
    fields.append(('index', _stamp_status(header, projector, 'index', index)))
    fields.append(('search', _stamp_status(header, projector, 'search', header['search'])))
    if index is not None:
      if 'subject' in index:
        fields.append(('subject', index['subject']))
      fields.extend((key, index[key]) for key in ('turns', 'usage', 'kinds'))
    return TrailMetadata(
      key=f'recorded:{trail_id}:metadata',
      origin=Origin.RECORDED,
      timestamp=header['started_at'],
      fields=tuple(fields),
    )

  @staticmethod
  def native_step(row: Row) -> NativeStep:
    trail_id, step, entry = row['trail_id'], row['step'], row['index']
    return NativeStep(
      key=f'recorded:{trail_id}:step:{step}',
      origin=Origin.RECORDED,
      source=RecordedSource(trail_id, step),
      timestamp=entry['ts'] if entry is not None else None,
      step_id=step,
      step_kind=entry['kind'] if entry is not None else None,
      record=row['record'],
    )

  def trail_list_row(self, header: Header) -> TrailListRow:
    trail_id, end, index = header['id'], header['end'], header['index']
    status = (
      'live'
      if end is None
      else (end['inference'] if 'inference' in end else f'done:{end["reason"]}')
    )
    fork = header.get('forked_from')
    projector = registry.get(header['record'])
    return TrailListRow(
      key=f'recorded:{trail_id}:list-row',
      origin=Origin.RECORDED,
      timestamp=header['started_at'],
      trail_id=trail_id,
      harness=header['run']['harness'],
      owner=projector.owner(header) if projector is not None else None,
      model=_model(header),
      status=status,
      subject=index.get('subject') if index is not None else None,
      forked_from=f'{fork["trail_id"]} ({fork["kind"]})' if fork is not None else None,
      record_format=_record_format(header),
      index_status=_index_status(header, projector),
    )

  def lineage_records(self, trail_id: str) -> Iterator[LineageNode]:
    root, _ = list(fork_ancestors(self.client.get_trail(trail_id), self.client.get_trail))[-1]
    seen: set[str] = set()

    def collect(
      header: Header, depth: int, is_last: bool, ancestor_last: tuple[bool, ...]
    ) -> Iterator[LineageNode]:
      current_id = header['id']
      if current_id in seen:
        raise DisplayDataError(f'lineage contains trail {current_id} more than once')
      seen.add(current_id)
      fork = header.get('forked_from')
      projector = registry.get(header['record'])
      yield LineageNode(
        key=f'recorded:{current_id}:lineage',
        origin=Origin.RECORDED,
        trail_id=current_id,
        depth=depth,
        is_last=is_last,
        ancestor_last=ancestor_last,
        highlighted=current_id == trail_id,
        model=_model(header),
        owner=projector.owner(header) if projector is not None else None,
        fork_step_id=fork['step'] if fork is not None else None,
        edge_kind=fork['kind'] if fork is not None else None,
        record_format=_record_format(header),
        index_status=_index_status(header, projector),
      )
      children = list(self.client.iter_trails(forked_from=current_id))
      for index, child in enumerate(reversed(children), start=1):
        yield from collect(child, depth + 1, index == len(children), (*ancestor_last, is_last))

    yield from collect(root, 0, True, ())
