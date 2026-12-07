"""Convert a legacy snapshot into a record-scheme store and migration report."""

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any

from bro.trails import directory, projectors, transfer, transition_file
from bro.trails.legacy import backends, formats, pointers, rows, snapshot as legacy_snapshot
from bro.trails.legacy.conversion_rows import RowShape, convert_row
from bro.trails.legacy.model import UNREPORTED_END_INFERENCE
from bro.trails.lineage import parents_first
from bro.trails.local import LocalStore
from bro.trails.model import (
  SCHEMA,
  CallPointer,
  InvalidRequest,
  Record,
  StoredHeader,
  StoredRow,
  TrailPointer,
  is_sha256,
  is_trail_id,
  make_end,
  record_sha256,
  timestamp,
  tools_sha256,
  validate_exported_header,
)
from bro.trails.transition_file import PendingPointer, TransitionFile

_RUN_FIELDS = frozenset({'version', 'interactive', 'surface', 'bro', 'hold', 'location', 'git'})
_HEADER_FIELDS = _RUN_FIELDS | {
  'id',
  'harness',
  'native',
  'started_at',
  'last_alive_at',
  'extent',
  'end',
  'summoned_by',
  'forked_from',
  'legacy_launch_context',
  'start_sha256',
  'subject',
  'format',
  'turn_count',
  'last_billed_message_id',
  'usage',
  'models',
  'body_storage',
}
_NATIVE_FIELDS = frozenset(
  {
    'llm',
    'ride_command',
    'cw_command',
    'harness_version',
    'segment',
    'legacy_summoner',
    'usage',
    'step_counts_by_kind',
    'lineage_head',
  }
)
_VERSION_MARKS = ('1', '2', 'legacy-session-log', 1, 2)
_RECORD_VERSIONS = {'bro': 2, 'claude': 1}
_REFUSALS = (ValueError, FileNotFoundError, RecursionError)


@dataclass
class Report:
  inventory_count: int = 0
  converted_count: int = 0
  blocking: dict[str, list[dict]] = field(
    default_factory=lambda: {
      key: []
      for key in (
        'inventory',
        'every_trail_converted',
        'byte_equality',
        'legacy_digest',
        'index_equality',
        'message_equality',
        'edges',
      )
    }
  )
  notes: dict[str, list[dict]] = field(
    default_factory=lambda: {
      key: []
      for key in (
        'fills',
        'summon_pointers',
        'dropped_subjects',
        'dropped_version_marks',
        'token_differences',
        'unverified_legacy_digests',
        'lost_ends',
        'no_initial_system_prompt',
        'older_recorders',
      )
    }
  )

  @property
  def ok(self) -> bool:
    return self.converted_count == self.inventory_count and not any(self.blocking.values())

  def document(self) -> dict:
    return {
      'ok': self.ok,
      'inventory_count': self.inventory_count,
      'converted_count': self.converted_count,
      'blocking': self.blocking,
      'notes': self.notes,
    }

  def extend(self, other: 'Report') -> None:
    for category, findings in other.blocking.items():
      self.blocking[category].extend(findings)
    for category, findings in other.notes.items():
      self.notes[category].extend(findings)

  def fill(self, trail_id: str, rule: str, **fields: Any) -> None:
    self.notes['fills'].append({'trail_id': trail_id, 'rule': rule, **fields})

  def refuse(self, trail_id: str, error: Exception, *, step: int | None = None) -> None:
    issue: dict[str, Any] = {'trail_id': trail_id, 'reason': _reason(error)}
    if step is not None:
      issue['step'] = step
    self.blocking['every_trail_converted'].append(issue)


@dataclass(frozen=True)
class Source:
  harness: str
  extent: int
  segment: str | None
  host: str | None
  workspace: str | None
  fork: tuple[str, int] | None


@dataclass
class ConvertedTrail:
  tools: dict[str, None] = field(default_factory=dict)
  release: tuple[int, str] | None = None


class RefusedRow(InvalidRequest):
  def __init__(self, step: int, reason: str):
    super().__init__(reason)
    self.step = step


def _reason(error: Exception) -> str:
  if isinstance(error, FileNotFoundError) and error.filename is not None:
    return f'missing snapshot file: {Path(error.filename).name}'
  return str(error)


def _object(value: object, name: str, *, allowed: frozenset[str] | None = None) -> dict:
  if not isinstance(value, dict):
    raise InvalidRequest(f'{name} must be an object')
  if allowed is not None and (extra := value.keys() - allowed):
    raise InvalidRequest(f'unknown {name} fields: {sorted(extra)}')
  return value


def _required(value: dict, fields: set[str], name: str) -> None:
  if missing := fields - value.keys():
    raise InvalidRequest(f'missing {name} fields: {sorted(missing)}')


def _read_header(path: Path, trail_id: str) -> dict:
  header = _object(
    json.loads((path / trail_id / 'header.json').read_bytes()), 'header', allowed=_HEADER_FIELDS
  )
  _required(
    header,
    {'id', 'started_at', 'last_alive_at', 'harness', 'interactive', 'surface', 'extent'},
    'header',
  )
  if header['id'] != trail_id:
    raise InvalidRequest('header id does not match inventory')
  harness, extent = header['harness'], header['extent']
  if harness not in ('bro', 'claude'):
    raise InvalidRequest(f'unsupported harness {harness!r}')
  if type(extent) is not int or extent < 0:
    raise InvalidRequest('invalid header extent')
  native = _object(header.get('native', {}), 'native header', allowed=_NATIVE_FIELDS)
  if 'location' in header:
    location = _object(header['location'], 'location')
    for name in ('host', 'workspace'):
      if name in location and not isinstance(location[name], str):
        raise InvalidRequest(f'location {name} must be text')
  if 'start_sha256' in header and not is_sha256(header['start_sha256']):
    raise InvalidRequest('invalid start_sha256')
  if 'legacy_summoner' in native:
    summoner = _object(native['legacy_summoner'], 'legacy_summoner', allowed=frozenset({'session'}))
    if not isinstance(summoner.get('session'), str) or not summoner['session']:
      raise InvalidRequest('legacy_summoner requires a non-empty session')
  return formats.upgrade_header(header)


def _edge(header: dict) -> dict | None:
  if 'forked_from' not in header:
    return None
  edge = _object(
    header['forked_from'], 'forked_from', allowed=frozenset({'trail_id', 'step_id', 'kind'})
  )
  _required(edge, {'trail_id', 'step_id'}, 'forked_from')
  if not is_trail_id(edge['trail_id']) or type(edge['step_id']) is not int or edge['step_id'] < 0:
    raise InvalidRequest('invalid forked_from trail id or step')
  return edge


def _summoned_by(header: dict) -> tuple[dict, PendingPointer | None] | None:
  if 'summoned_by' not in header:
    return None
  pointer = _object(
    header['summoned_by'], 'summoned_by', allowed=frozenset({'trail_id', 'step_id', 'index'})
  )
  if not is_trail_id(pointer.get('trail_id')):
    raise InvalidRequest('invalid summoned_by trail id')
  return pointer, pointers.pending_pointer(pointer)


def _read_sources(
  trails: Path, ids: list[str], report: Report
) -> tuple[dict[str, Source], dict[str, dict[int, set[int]]]]:
  sources: dict[str, Source] = {}
  targets: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
  for trail_id in ids:
    try:
      header = _read_header(trails, trail_id)
      edge = _edge(header)
      summon = _summoned_by(header)
    except _REFUSALS as error:
      report.refuse(trail_id, error)
      continue
    location = header.get('location', {})
    sources[trail_id] = Source(
      header['harness'],
      header['extent'],
      header.get('native', {}).get('segment'),
      location.get('host'),
      location.get('workspace'),
      (edge['trail_id'], edge['step_id']) if edge is not None else None,
    )
    if summon is not None:
      pointer, pending = summon
      if pending is not None:
        targets[pointer['trail_id']][pending['step']].add(pending['index'])
  return sources, targets


def _read_rows(path: Path, trail_id: str, extent: int) -> Iterator[dict]:
  count = 0
  with (path / trail_id / 'steps.jsonl').open('rb') as stream:
    for step, line in enumerate(stream):
      try:
        if step >= extent:
          raise InvalidRequest('row exceeds the header extent')
        if not line.endswith(b'\n'):
          raise InvalidRequest('row is missing its line terminator')
        row = _object(json.loads(line), 'row')
        if (
          row.get('trail_id') != trail_id
          or type(row.get('step_id')) is not int
          or row['step_id'] != step
        ):
          raise InvalidRequest('row trail id or ordinal does not match its position')
      except _REFUSALS as error:
        raise RefusedRow(step, _reason(error)) from error
      yield row
      count += 1
  if count != extent:
    raise RefusedRow(count, f'header counts {extent} rows, found {count}')


def _record(harness: str, record_id: str) -> Record:
  return {'format': harness, 'version': _RECORD_VERSIONS[harness], 'id': record_id}


def _projector(harness: str) -> projectors.Projector:
  projector = projectors.registry.require(harness)
  if _RECORD_VERSIONS[harness] in projector.versions:
    return projector
  raise InvalidRequest(
    f'no installed projector for {harness} record version {_RECORD_VERSIONS[harness]}'
  )


def _summon_calls(
  trails: Path, sources: dict[str, Source], targets: dict[str, dict[int, set[int]]]
) -> dict[tuple[str, int, int], str]:
  calls: dict[tuple[str, int, int], str] = {}
  for trail_id, positions in targets.items():
    source = sources.get(trail_id)
    if source is None or not (steps := {step for step in positions if step < source.extent}):
      continue
    last = max(steps)
    try:
      projector = _projector(source.harness)
      for row in _read_rows(trails, trail_id, source.extent):
        step = row['step_id']
        if step in steps:
          record = convert_row(row, source.harness).record
          for index in positions[step]:
            if call_id := pointers.summon_call(projector, record, {'step': step, 'index': index}):
              calls[trail_id, step, index] = call_id
        if step == last:
          break
    except _REFUSALS:
      # The conversion pass reports the input refusal at its owning trail.
      continue
  return calls


def _convert_pointer(
  trail_id: str,
  summon: tuple[dict, PendingPointer | None],
  inventory: set[str],
  sources: dict[str, Source],
  calls: dict[tuple[str, int, int], str],
  transition: TransitionFile,
  report: Report,
) -> TrailPointer | CallPointer:
  pointer, pending = summon
  parent = pointer['trail_id']
  source = sources.get(parent)
  if pending is None:
    case = 'step_without_index' if 'step_id' in pointer else 'trail_only'
  elif parent not in inventory:
    case = 'summoner_not_in_snapshot'
  elif source is None:
    case = 'summoner_refused'
  elif pending['step'] >= source.extent:
    case = 'summoner_row_missing'
    transition['pointers'][trail_id] = pending
  elif call_id := calls.get((parent, pending['step'], pending['index'])):
    return {'trail_id': parent, 'step': pending['step'], 'call_id': call_id}
  else:
    case = 'no_tool_call_at_index'
  position = {'step': pointer['step_id']} if 'step_id' in pointer else {}
  if pending is not None:
    position['index'] = pending['index']
  report.notes['summon_pointers'].append(
    {'trail_id': trail_id, 'summoner': parent, 'case': case, **position}
  )
  return {'trail_id': parent}


def _edge_kind(source: Source, parent: Source | None) -> tuple[str, str]:
  if source.harness == 'claude':
    if (
      parent is not None
      and parent.harness == 'claude'
      and source.segment is not None
      and source.segment == parent.segment
    ):
      return 'resume', 'claude_same_transcript'
    return 'branch', 'claude_other_transcript'
  if (
    parent is not None
    and source.host
    and source.workspace
    and (source.host, source.workspace) == (parent.host, parent.workspace)
  ):
    return 'resume', 'native_same_workspace'
  return 'trail', 'native_other_workspace'


def _header_time(value: str, name: str, trail_id: str, report: Report) -> str:
  fraction_and_zone = r'\.[0-9]{3}Z' if name == 'started_at' else r'(?:\.[0-9]{6})?\+00:00'
  if not isinstance(value, str) or not re.fullmatch(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}' + fraction_and_zone, value
  ):
    return value
  try:
    normalised = timestamp(datetime.fromisoformat(value))
  except ValueError as error:
    raise InvalidRequest(f'invalid {name} timestamp') from error
  report.fill(trail_id, 'legacy_header_time', field=name, before=value, after=normalised)
  return normalised


def _ending(header: dict, report: Report) -> dict | None:
  value = header.get('end')
  if value is None:
    return None
  end = _object(value, 'end', allowed=frozenset({'at', 'reason', 'detail', 'inference'}))
  _required(end, {'at'}, 'end')
  if end.keys() == {'at', 'inference'} and end['inference'] == UNREPORTED_END_INFERENCE:
    return None
  if 'inference' in end or 'reason' not in end:
    raise InvalidRequest('invalid end reason or inference')
  reason, detail = end['reason'], end.get('detail')
  if reason == 'lost':
    report.notes['lost_ends'].append({'trail_id': header['id']})
    return None
  if reason in ('raised', 'error') and detail in (None, ''):
    detail = 'no detail recorded'
    report.fill(header['id'], 'end_detail')
  at = _header_time(end['at'], 'end.at', header['id'], report)
  return dict(make_end(at, reason, detail))


def _converted_header(
  header: dict,
  source: Source,
  sources: dict[str, Source],
  converted: ConvertedTrail,
  pointer: TrailPointer | CallPointer | None,
  report: Report,
) -> StoredHeader:
  trail_id, harness = header['id'], source.harness
  native = header.get('native', {})
  run = {'harness': harness, **{key: header[key] for key in _RUN_FIELDS if key in header}}
  if type(run.get('version')) in (int, str) and run['version'] in _VERSION_MARKS:
    report.notes['dropped_version_marks'].append(
      {'trail_id': trail_id, 'version': run.pop('version')}
    )
  if 'llm' in native:
    run['recipe'] = native['llm']
  if 'ride_command' in native or 'cw_command' in native:
    run['launch'] = native.get('ride_command', native.get('cw_command'))
  if 'legacy_launch_context' in header:
    run['launch_context'] = header['legacy_launch_context']
  if 'legacy_summoner' in native:
    run['summoner_session'] = native['legacy_summoner']['session']
  if 'harness_version' in native:
    if native['harness_version'] != 'unknown':
      run['harness_version'] = native['harness_version']
    elif converted.release is not None:
      step, run['harness_version'] = converted.release
      report.fill(trail_id, 'harness_version', step=step)
  record_id = source.segment
  if harness == 'bro' and 'segment' not in native:
    record_id = trail_id
    report.fill(trail_id, 'native_record_id')
  if not isinstance(record_id, str) or not record_id:
    raise InvalidRequest('record segment must be non-empty text')
  document: dict[str, Any] = {
    'id': trail_id,
    'schema': SCHEMA,
    'record': _record(harness, record_id),
    'run': run,
    'started_at': _header_time(header['started_at'], 'started_at', trail_id, report),
    'last_alive_at': _header_time(header['last_alive_at'], 'last_alive_at', trail_id, report),
    'end': _ending(header, report),
    'extent': source.extent,
    'tools': list(converted.tools),
  }
  if (edge := _edge(header)) is not None:
    parent = sources.get(edge['trail_id'])
    step = edge['step_id']
    if 'kind' in edge:
      kind = edge['kind']
    else:
      kind, rule = _edge_kind(source, parent)
      report.fill(trail_id, rule, kind=kind)
    document['forked_from'] = {'trail_id': edge['trail_id'], 'step': step, 'kind': kind}
  if pointer is not None:
    document['summoned_by'] = pointer
  return validate_exported_header(document)


def _comparable_messages(messages: list[dict], *, ts: str | None) -> list[dict]:
  messages = [message for message in messages if message['type'] != 'llm_call']
  for message in messages:
    source = message['source']
    source['step'] = source.pop('step_id')
    if ts is None:
      message['ts'] = None
    if message['type'] == 'harness_event':
      message.pop('raw', None)
  return messages


def _convert_rows(
  trails: Path, header: dict, source: Source, converted: ConvertedTrail, report: Report
) -> Iterator[StoredRow]:
  trail_id = header['id']
  trail_format = backends.get_format(source.harness)
  projector = _projector(source.harness)
  legacy_fold = rows.AggregateState.replaying(header, trail_format)
  seen_billing_keys: set[str] = set()
  fold = projectors.empty_fold()
  shape: RowShape | None = None
  first_kind = None
  for row in _read_rows(trails, trail_id, source.extent):
    step = row['step_id']
    try:
      result = convert_row(row, source.harness)
      if shape is not None and shape != result.shape:
        raise InvalidRequest('trail mixes legacy row shapes')
      shape = result.shape
      if converted.release is None and result.release is not None:
        converted.release = step, result.release
      if result.tool_digest is not None:
        converted.tools[result.tool_digest] = None
      digest = record_sha256(result.record)
      parsed = trail_format.parse(row)
      classification = trail_format.classify(parsed)
      contribution = legacy_fold.apply(
        parsed,
        classification,
        seen_billing_keys,
        step_id=step,
        digest=rows.row_digest(row),
      )
      fold, entry = projector.fold(fold, step, result.record)
      legacy_messages = _comparable_messages(
        rows.project_messages(trail_format, [row]), ts=parsed.timestamp
      )
      messages = [
        dict(message)
        for message in projector.messages(step, result.record)
        if message['type'] != 'llm_call'
      ]
      for message in messages:
        if message['type'] == 'harness_event':
          message.pop('raw', None)
    except _REFUSALS as error:
      raise RefusedRow(step, _reason(error)) from error
    finding = {'trail_id': trail_id, 'step': step}
    if step == 0:
      first_kind = entry['kind']
    if result.filled_wire:
      report.fill(trail_id, 'wire_responses', step=step)
    if result.filled_session_at:
      report.fill(trail_id, 'session_at', step=step)
    if result.token_differences:
      report.notes['token_differences'].append({**finding, 'fields': result.token_differences})
    if not result.byte_matches:
      report.blocking['byte_equality'].append(finding)
    if not result.legacy_digest_matches:
      if result.shape == 'spread':
        report.notes['unverified_legacy_digests'].append(finding)
      else:
        report.blocking['legacy_digest'].append(finding)
    differences = []
    if not (entry['kind'] == row['kind'] == parsed.kind):
      differences.append('kind')
    call = entry.get('call')
    credited_usage = None if call is None else call['usage']
    if source.harness == 'bro' and classification.usage is None and credited_usage == {}:
      credited_usage = None
    if not (credited_usage == row.get('usage') == contribution) or (
      contribution is not None and (call is None or call['model'] != classification.usage_model)
    ):
      differences.append('usage')
    if differences:
      report.blocking['index_equality'].append({**finding, 'fields': differences})
    if messages != legacy_messages:
      report.blocking['message_equality'].append(finding)
    yield {'trail_id': trail_id, 'step': step, 'sha256': digest, 'record': result.record}

  native = header.get('native', {})
  stored = {
    'usage': native.get('usage', {}),
    'kinds': native.get('step_counts_by_kind', {}),
    'turns': header.get('turn_count', 0),
  }
  replayed = {
    'usage': legacy_fold.usage,
    'kinds': legacy_fold.counts,
    'turns': legacy_fold.turn_count,
  }
  differences = [key for key in stored if not (stored[key] == fold[key] == replayed[key])]
  if differences:
    report.blocking['index_equality'].append({'trail_id': trail_id, 'fields': differences})
  if 'subject' in header and header['subject'] != fold.get('subject'):
    report.notes['dropped_subjects'].append({'trail_id': trail_id, 'subject': header['subject']})
  if source.harness == 'bro' and first_kind != 'system_prompt':
    report.notes['no_initial_system_prompt'].append({'trail_id': trail_id})


def _inventory(snapshot: Path) -> list[str]:
  ids = json.loads((snapshot / 'inventory.json').read_bytes())
  if not isinstance(ids, list) or not all(
    is_trail_id(trail_id) and trail_id != 'tools' for trail_id in ids
  ):
    raise InvalidRequest('snapshot inventory must be an array of legacy trail ids')
  if ids != sorted(set(ids)):
    raise InvalidRequest('snapshot inventory must be sorted with no duplicate ids')
  return ids


def _check_edges(sources: dict[str, Source], converted_ids: set[str], report: Report) -> None:
  parents: dict[str, str] = {}
  for trail_id, source in sources.items():
    if source.fork is None:
      continue
    parent, step = source.fork
    if parent not in converted_ids or step >= sources[parent].extent:
      report.blocking['edges'].append({'trail_id': trail_id, 'parent': parent, 'step': step})
    else:
      parents[trail_id] = parent
  try:
    for _ in parents_first(parents, parents.get):
      pass
  except InvalidRequest as error:
    report.blocking['edges'].append({'reason': str(error)})


@dataclass(frozen=True)
class ConversionInputs:
  trails: Path
  output: Path
  inventory: set[str]
  sources: dict[str, Source]
  calls: dict[tuple[str, int, int], str]
  older_recorder_cutoff: str


@dataclass
class TrailResult:
  report: Report
  converted: bool = False
  start_sha256: str | None = None
  pending: PendingPointer | None = None


def _get_tool(trails: Path, digest: str) -> list:
  tools = json.loads((trails / 'tools' / f'{digest}.json').read_bytes())
  if not isinstance(tools, list):
    raise InvalidRequest(f'tool blob {digest} must be a list')
  return tools


def _convert_trail(inputs: ConversionInputs, trail_id: str) -> TrailResult:
  source = inputs.sources[trail_id]
  report = Report()
  transition = TransitionFile(starts={}, pointers={})
  try:
    header = _read_header(inputs.trails, trail_id)
    converted = ConvertedTrail()
    with TemporaryFile(dir=inputs.output) as spool:
      length = directory.write_rows(
        spool, _convert_rows(inputs.trails, header, source, converted, report)
      )
      summon = _summoned_by(header)
      pointer = (
        None
        if summon is None
        else _convert_pointer(
          trail_id, summon, inputs.inventory, inputs.sources, inputs.calls, transition, report
        )
      )
      stored = _converted_header(header, source, inputs.sources, converted, pointer, report)
      # Load and validate all tools before begin_import publishes the header.
      tools = {digest: _get_tool(inputs.trails, digest) for digest in stored['tools']}
      for digest, tool_list in tools.items():
        if tools_sha256(tool_list) != digest:
          raise InvalidRequest(f'tool list does not match digest {digest}')
      spool.seek(0)
      # Rebuilding an index per import chunk is quadratic and exports do not carry one.
      with LocalStore(
        inputs.output / 'store', allow_external_parents=True, projector_for=lambda _: None
      ) as store:
        transfer.import_trail(store, stored, directory.read_rows(spool, length), tools.__getitem__)
  except RefusedRow as error:
    report.refuse(trail_id, error, step=error.step)
    return TrailResult(report)
  except _REFUSALS as error:
    report.refuse(trail_id, error)
    return TrailResult(report)

  if 'start_sha256' not in header and stored['last_alive_at'] >= inputs.older_recorder_cutoff:
    report.notes['older_recorders'].append(
      {'trail_id': trail_id, 'host': source.host, 'workspace': source.workspace}
    )
  return TrailResult(report, True, header.get('start_sha256'), transition['pointers'].get(trail_id))


_worker_inputs: ConversionInputs


def _init_worker(inputs: ConversionInputs) -> None:
  global _worker_inputs
  _worker_inputs = inputs


def _convert_in_worker(trail_id: str) -> TrailResult:
  return _convert_trail(_worker_inputs, trail_id)


def _convert_locked(
  snapshot: Path, output: Path, report: Report, transition: TransitionFile, *, jobs: int
) -> None:
  try:
    ids = _inventory(snapshot)
    report.inventory_count = len(ids)
    cutoff = timestamp(legacy_snapshot.capture_time(snapshot) - timedelta(days=7))
  except _REFUSALS as error:
    report.blocking['inventory'].append({'reason': _reason(error)})
    return
  trails = snapshot / 'trails'
  sources, targets = _read_sources(trails, ids, report)
  calls = _summon_calls(trails, sources, targets)
  inputs = ConversionInputs(trails, output, set(ids), sources, calls, cutoff)

  converted_ids: set[str] = set()
  with ExitStack() as stack:
    results: Iterator[TrailResult]
    if jobs == 1 or len(sources) < 2:
      results = map(partial(_convert_trail, inputs), sources)
    else:
      executor = stack.enter_context(
        ProcessPoolExecutor(
          max_workers=min(jobs, len(sources)),
          mp_context=get_context('spawn'),
          initializer=_init_worker,
          initargs=(inputs,),
        )
      )
      longest_first = sorted(sources, key=lambda trail_id: -sources[trail_id].extent)
      futures = {
        trail_id: executor.submit(_convert_in_worker, trail_id) for trail_id in longest_first
      }
      results = (futures[trail_id].result() for trail_id in sources)
    for trail_id, result in zip(sources, results, strict=True):
      report.extend(result.report)
      if result.converted:
        converted_ids.add(trail_id)
        if result.start_sha256 is not None:
          transition['starts'][trail_id] = result.start_sha256
        if result.pending is not None:
          transition['pointers'][trail_id] = result.pending

  report.converted_count = len(converted_ids)
  _check_edges(sources, converted_ids, report)


def convert(snapshot: Path, output: Path, *, jobs: int = 1) -> Report:
  if jobs < 1:
    raise InvalidRequest('jobs must be positive')
  if output.resolve().is_relative_to(snapshot.resolve()):
    raise InvalidRequest('conversion destination must be outside the snapshot')
  output.mkdir(mode=0o700, parents=True, exist_ok=True)
  if any(output.iterdir()):
    raise InvalidRequest(f'conversion destination must be empty: {output}')
  report = Report()
  transition = TransitionFile(starts={}, pointers={})
  directory.StoreDirectory(output / 'store', create=True)
  with ExitStack() as stack:
    try:
      stack.enter_context(legacy_snapshot.locked(snapshot, exclusive=False))
    except (FileNotFoundError, NotADirectoryError):
      report.blocking['inventory'].append({'reason': 'snapshot directory does not exist'})
    else:
      _convert_locked(snapshot, output, report, transition, jobs=jobs)
  (output / 'transition.json').write_bytes(transition_file.encode(transition))
  directory.replace_json(output / 'report.json', report.document())
  return report
