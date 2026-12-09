"""a bounded trail history written as one Claude Code transcript."""

import uuid

from bro.claude.claude_config import workspace_projects_dir
from bro.claude.transcripts import (
  RECORD_FORMAT,
  RECORD_VERSION,
  parse_line,
  record_uuid,
  written_at,
)
from bro.trails.history import History
from bro.trails.record.recording_map import Span, TrailEntry
from bro.trails.record.restoring import RestoredRecord
from ride.workspace.model import Workspace


def _transcript(history: History) -> tuple[tuple[str, ...], tuple[TrailEntry, ...]]:
  """the lines of every trail of the chain through its bound, root first, and
  one restored entry per trail; raises `ValueError` naming what no transcript
  the session's readers take can hold."""
  if not history:
    raise ValueError('history holds no trail')
  lines: list[str] = []
  entries: list[TrailEntry] = []
  carries_uuid = False
  for trail in history:
    header = trail.header
    source = f'trail {header["id"]}'
    record = header['record']
    version = record['version']
    if record['format'] != RECORD_FORMAT or type(version) is not int or version != RECORD_VERSION:
      raise ValueError(f'{source}: cannot restore record {record["format"]!r} version {version}')
    edge = header.get('forked_from')
    parent = entries[-1] if entries else None
    map_edge = None
    if edge is not None:
      if parent is None or edge['trail_id'] != parent.id:
        raise ValueError(f'{source}: missing parent trail {edge["trail_id"]}')
      if edge['step'] != parent.closed_extent() - 1:
        raise ValueError(
          f'{source}: parent trail {parent.id} is not bounded at step {edge["step"]}'
        )
      map_edge = {'trail_id': edge['trail_id'], 'step_id': edge['step'], 'kind': edge['kind']}
    elif parent is not None:
      raise ValueError(f'{source}: missing forked_from edge')

    start = len(lines)
    for index, row in enumerate(trail.rows):
      where = f'{source}: step {row.step}'
      if row.step != index:
        raise ValueError(f'{where}: expected step {index}')
      if '\n' in row.record:
        raise ValueError(f'{where}: record holds a line feed')
      line = parse_line(row.record)
      if line is None:
        raise ValueError(f'{where}: record is not a JSON object')
      if record_uuid(line) is not None:
        carries_uuid = True
        try:
          written_at(line)
        except ValueError as error:
          raise ValueError(f'{where}: {error}') from error
      lines.append(row.record)
    entries.append(
      TrailEntry(
        header['id'], (Span(start, len(lines)),), restored=True, ended=True, forked_from=map_edge
      )
    )
  if not carries_uuid:
    raise ValueError(
      f'the history of trail {history[-1].header["id"]} holds no line carrying a uuid'
    )
  return tuple(lines), tuple(entries)


def history_refusal(history: History) -> str | None:
  try:
    _transcript(history)
  except ValueError as error:
    return str(error)
  return None


def restored_records(workspace: Workspace, history: History) -> tuple[RestoredRecord, ...]:
  """the transcript under a new session id in the projects dir of the
  workspace's start directory, as a path relative to the workspace's records."""
  lines, entries = _transcript(history)
  directory = workspace_projects_dir(workspace).relative_to(workspace.path)
  return (RestoredRecord(directory / f'{uuid.uuid4()}.jsonl', lines, entries),)
