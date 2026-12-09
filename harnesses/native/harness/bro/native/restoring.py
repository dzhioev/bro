"""Rebuild a bounded trail history as native run logs."""

import json
from dataclasses import dataclass
from pathlib import Path

from bro.llm import wires
from bro.llm.llm import Recipe
from bro.llm.wire import HistoryStep
from bro.monitor import workspace_session_dir
from bro.native.fork import Continuation, step_error, tool_calls
from bro.native.run_log import FORMAT, RUNS, Entry, LogValidator, Snapshot, entry_object, new_path
from bro.trails.history import History, HistoryTrail
from bro.trails.record.recording_map import Span, TrailEntry
from bro.trails.record.restoring import RestoredRecord


@dataclass(frozen=True)
class _RestoredLog:
  snapshot: Snapshot
  trail: TrailEntry

  def record(self) -> RestoredRecord:
    return RestoredRecord(
      self.snapshot.path, tuple(entry.line for entry in self.snapshot.entries), (self.trail,)
    )


def _line(value: dict) -> str:
  return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def _restore_log(trail: HistoryTrail, path: Path, parent: _RestoredLog | None) -> _RestoredLog:
  header = trail.header
  source = f'trail {header["id"]}'
  record = header['record']
  if record['format'] != 'bro' or type(record['version']) is not int or record['version'] != FORMAT:
    raise ValueError(
      f'{source}: cannot restore record {record["format"]!r} version {record["version"]}'
    )

  run = header['run']
  opened = {
    'kind': 'open',
    'format': record['version'],
    'at': header['started_at'],
    'restored': True,
  }
  for field in ('version', 'bro', 'recipe', 'interactive', 'surface', 'hold'):
    if (value := run.get(field)) is None:
      raise ValueError(f'{source}: header has no run.{field}')
    opened[field] = value
  edge = header.get('forked_from')
  map_edge = None
  if edge is not None:
    if parent is None or edge['trail_id'] != parent.trail.id:
      raise ValueError(f'{source}: missing parent trail {edge["trail_id"]}')
    if edge['step'] != parent.trail.closed_extent() - 1:
      raise ValueError(
        f'{source}: parent trail {parent.trail.id} is not bounded at step {edge["step"]}'
      )
    opened['forked_from'] = {'run': parent.snapshot.path.stem, 'step': edge['step']}
    map_edge = {'trail_id': edge['trail_id'], 'step_id': edge['step'], 'kind': edge['kind']}
  elif parent is not None:
    raise ValueError(f'{source}: missing forked_from edge')

  validator = LogValidator()
  try:
    entries = [Entry(opened, _line(opened), validator.accept(opened))]
  except (KeyError, TypeError, ValueError) as error:
    raise ValueError(f'{source}: {error}') from error
  attached = set(header['tools'])
  for index, row in enumerate(trail.rows):
    try:
      if row.step != index:
        raise ValueError(f'expected step {index}')
      if '\n' in row.record:
        raise ValueError('record holds a line feed')
      value = entry_object(row.record)
      if value.get('kind') == 'llm_call':
        digest = value.get('tools_sha256')
        if not isinstance(digest, str) or digest not in attached:
          raise ValueError(f'llm_call names a tool list the trail does not attach: {digest!r}')
        if digest not in validator.tools:
          tools = {
            'kind': 'tools',
            'at': value.get('at'),
            'sha256': digest,
            'tools': trail.tools[digest],
          }
          entries.append(Entry(tools, _line(tools), validator.accept(tools)))
      step = validator.accept(value)
      if step != row.step:
        raise ValueError('record is not a run log step')
      entries.append(Entry(value, row.record, step))
    except (KeyError, TypeError, ValueError) as error:
      raise ValueError(f'{source}: step {row.step}: {error}') from error
  if not trail.rows:
    raise ValueError(f'{source}: missing system_prompt step')
  return _RestoredLog(
    Snapshot(path, entries, label=source),
    TrailEntry(
      header['id'], (Span(0, len(trail.rows)),), restored=True, ended=True, forked_from=map_edge
    ),
  )


def _restored_logs(history: History) -> list[_RestoredLog]:
  if not history:
    raise ValueError('history holds no trail')
  directory = workspace_session_dir(Path()) / RUNS
  logs: list[_RestoredLog] = []
  for trail in history:
    parent = logs[-1] if logs else None
    path = new_path(directory)
    if parent is not None and path.name <= parent.snapshot.path.name:
      raise ValueError(
        f'cannot name restored log for trail {trail.header["id"]} after {parent.snapshot.path.name}'
      )
    logs.append(_restore_log(trail, path, parent))
  return logs


def restored_records(history: History) -> tuple[RestoredRecord, ...]:
  return tuple(log.record() for log in _restored_logs(history))


def _require_paired_calls(continuation: Continuation) -> None:
  pending: dict[str, tuple[Snapshot, HistoryStep]] = {}

  def require_no_pending() -> None:
    if pending:
      call_id, (segment, step) = next(iter(pending.items()))
      raise step_error(segment, step, f'tool call {call_id!r} has no result')

  for segment, step in continuation.replay_steps():
    if step.kind == 'llm_call' and 'stopped' not in step.extras:
      require_no_pending()
      for call_id in tool_calls(segment, step):
        if call_id in pending:
          raise step_error(segment, step, f'duplicate tool call id {call_id!r}')
        pending[call_id] = (segment, step)
    elif step.kind in {'user_input', 'notification'} and pending:
      call_id = next(iter(pending))
      raise step_error(segment, step, f'{step.kind} precedes the result of tool call {call_id!r}')
    elif step.kind == 'tool_result':
      call_id = step.extras.get('call_id')
      if not isinstance(call_id, str) or not call_id:
        raise step_error(segment, step, 'tool_result has no call id')
      if call_id not in pending:
        raise step_error(segment, step, f'tool_result has no open call {call_id!r}')
      del pending[call_id]
  require_no_pending()


def history_refusal(history: History, recipe: Recipe | None) -> str | None:
  try:
    restored = _restored_logs(history)
  except ValueError as error:
    return str(error)
  if recipe is None:
    return None
  logs = {log.snapshot.path: log.snapshot for log in restored}
  newest = restored[-1].snapshot
  try:
    continuation = Continuation.prepare(newest, load=logs.__getitem__)
    prefix = continuation.prefix(recipe, prompt=newest.prompt)
    if not prefix.steps:
      _, bound = continuation.segments[-1]
      raise step_error(newest, newest.steps[bound], 'the history has no step to replay')
    _require_paired_calls(continuation)
    continuation.restore(prefix, wires.open(recipe, None).restore)
  except (ValueError, RuntimeError, TypeError) as error:
    return str(error)
  return None
