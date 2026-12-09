import json
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from bro.anthropic.declaration import Recipe
from bro.claude.claude_config import encode_project_path
from bro.claude.harness import CLAUDE
from bro.claude.restored_lines import RestoredLines
from bro.claude.restoring_test_helper import history_trail
from bro.monitor import workspace_session_dir
from bro.trails.history import History, HistoryRow, HistoryTrail
from bro.trails.record.recording_map import RecordingMap
from bro.trails.record.restoring import restore_records
from bro.workspace.paths import CONTAINER_TREE
from ride.workspace.metadata import Isolation, WorkspaceMetadata
from ride.workspace.model import BoxedWorkspace, UnboxedWorkspace, Workspace

_STARTED = '2026-12-01T10:00:00.000Z'


def _line(uuid: str | None = None, **fields) -> str:
  record = {'type': 'user', 'timestamp': _STARTED, **fields}
  if uuid is not None:
    record['uuid'] = uuid
  return json.dumps(record)


def _with_row(trail: HistoryTrail, step: int, record: str) -> HistoryTrail:
  rows = list(trail.rows)
  rows[step] = HistoryRow(step, record)
  return replace(trail, rows=tuple(rows))


@pytest.fixture
def exchange() -> HistoryTrail:
  return history_trail(
    'original',
    _line(type='last-prompt'),
    _line('u1'),
    _line('u2', type='assistant'),
  )


def test_a_history_of_recorded_transcript_lines_is_accepted(exchange):
  assert CLAUDE.history_refusal((exchange,)) is None
  assert CLAUDE.history_refusal((exchange,), Recipe(model='claude-haiku-5-5')) is None


@pytest.mark.parametrize('format_name,version', [('bro', 1), ('claude', 2)])
def test_a_trail_of_another_record_format_is_refused(exchange, format_name, version):
  exchange.header['record'].update(format=format_name, version=version)
  assert CLAUDE.history_refusal((exchange,)) == (
    f'trail original: cannot restore record {format_name!r} version {version}'
  )


@pytest.mark.parametrize(
  'record,reason',
  [
    (_line('u1') + '\n', 'record holds a line feed'),
    (_line('u1') + '\n' + _line('u9'), 'record holds a line feed'),
    ('["u1"]', 'record is not a JSON object'),
    ('{"uuid": "u1", "cost": NaN}', 'record is not a JSON object'),
    ('{"uuid": "u1"', 'record is not a JSON object'),
  ],
)
def test_a_record_that_is_no_single_line_holding_an_object_is_refused(exchange, record, reason):
  history = (_with_row(exchange, 1, record),)
  assert CLAUDE.history_refusal(history) == f'trail original: step 1: {reason}'


@pytest.mark.parametrize(
  'timestamp,reason',
  [
    (None, 'record u1 carries no timestamp'),
    (1764583200, 'record u1 carries no timestamp'),
    ('yesterday', "record u1 has a timestamp 'yesterday' that is no ISO 8601 time"),
    ('2026-12-01T10:00:00', "record u1 has a timestamp '2026-12-01T10:00:00' that names no offset"),
  ],
)
def test_a_line_carrying_a_uuid_needs_a_timestamp_naming_its_offset(exchange, timestamp, reason):
  record = {'type': 'user', 'uuid': 'u1'}
  if timestamp is not None:
    record['timestamp'] = timestamp
  history = (_with_row(exchange, 1, json.dumps(record)),)
  assert CLAUDE.history_refusal(history) == f'trail original: step 1: {reason}'


def test_a_one_line_object_the_projector_leaves_raw_is_accepted(exchange):
  title = r'{"type":"ai-title","aiTitle":"\udfff"}'
  assert CLAUDE.history_refusal((_with_row(exchange, 0, title),)) is None


def test_a_timestamp_with_a_numeric_offset_is_accepted(exchange):
  record = _line('u1', timestamp='2026-12-01T11:00:00+01:00')
  assert CLAUDE.history_refusal((_with_row(exchange, 1, record),)) is None


def test_a_line_whose_uuid_is_null_carries_none(exchange):
  bookkeeping = json.dumps({'type': 'system', 'uuid': None})
  history = (history_trail('original', _line(type='last-prompt'), bookkeeping),)
  assert CLAUDE.history_refusal(history) == (
    'the history of trail original holds no line carrying a uuid'
  )


def test_a_history_without_a_line_carrying_a_uuid_is_refused():
  root = history_trail('root', _line(type='cost-state'))
  continued = history_trail(
    'continued', _line(type='mode'), edge={'trail_id': 'root', 'step': 0, 'kind': 'resume'}
  )
  assert CLAUDE.history_refusal((root, continued)) == (
    'the history of trail continued holds no line carrying a uuid'
  )


def _chain() -> History:
  """§6.4's chain: a root T1, then T2 branched from T1 at step 2 and T3 resumed
  from T2 at step 1, each read through its bound; T1's id is no lulid."""
  root = 'd60cf60a-1e1a-447d-bece-a903c11c2d97'
  return (
    history_trail(root, _line(type='last-prompt'), _line('a1'), _line('a2')),
    history_trail(
      '01m7k0ad9q-1sfqwckm-7th87b5t',
      _line(type='cost-state'),
      _line('b1'),
      edge={'trail_id': root, 'step': 2, 'kind': 'branch'},
    ),
    history_trail(
      '01m7q3c000-00000000-00000000',
      _line('c1'),
      _line('c2'),
      _line(type='last-prompt'),
      edge={'trail_id': '01m7k0ad9q-1sfqwckm-7th87b5t', 'step': 1, 'kind': 'resume'},
    ),
  )


def _unboxed(tree: Path) -> Workspace:
  return UnboxedWorkspace('restore-probe', WorkspaceMetadata(Isolation.UNBOXED, tree=str(tree)))


def test_a_chain_is_restored_as_one_transcript_with_an_entry_per_trail(tmp_path):
  history = _chain()
  workspace = _unboxed(tmp_path / 'tree')
  [record] = CLAUDE.restored_records(workspace, history)

  projects = Path('claude/projects') / encode_project_path(tmp_path / 'tree')
  assert record.path.parent == projects
  assert record.path.suffix == '.jsonl'
  assert UUID(record.path.stem).version == 4
  assert record.lines == tuple(row.record for trail in history for row in trail.rows)

  records = tmp_path / 'records'
  restore_records(records, (record,))
  assert (records / record.path).read_text().splitlines() == list(record.lines)
  entries = RecordingMap.load(workspace_session_dir(records)).records[record.path.stem]
  root, branched, resumed = (trail.header['id'] for trail in history)
  assert [entry.to_wire() for entry in entries] == [
    {'id': root, 'spans': [[0, 3]], 'restored': True, 'ended': True, 'forked_from': None},
    {
      'id': branched,
      'spans': [[3, 5]],
      'restored': True,
      'ended': True,
      'forked_from': {'trail_id': root, 'step_id': 2, 'kind': 'branch'},
    },
    {
      'id': resumed,
      'spans': [[5, 8]],
      'restored': True,
      'ended': True,
      'forked_from': {'trail_id': branched, 'step_id': 1, 'kind': 'resume'},
    },
  ]
  restored = RestoredLines.read(workspace_session_dir(records))
  assert restored.lines == {record.path.stem: (range(8),)}
  assert restored.uuids(records / projects) == {'a1', 'a2', 'b1', 'c1', 'c2'}


def test_a_boxed_workspace_restores_into_the_containers_projects_dir():
  workspace = BoxedWorkspace('restore-probe', WorkspaceMetadata(Isolation.BOXED))
  [record] = CLAUDE.restored_records(workspace, _chain())
  assert record.path.parent == Path('claude/projects') / encode_project_path(CONTAINER_TREE)


def test_each_restore_names_a_new_session():
  workspace = BoxedWorkspace('restore-probe', WorkspaceMetadata(Isolation.BOXED))
  [first] = CLAUDE.restored_records(workspace, _chain())
  [second] = CLAUDE.restored_records(workspace, _chain())
  assert first.path != second.path
