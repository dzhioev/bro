import importlib.metadata
from dataclasses import replace

import pytest

from bro.trails.model import Record, RowEntry, Stamp, StoredRow, record_sha256
from bro.trails.projectors import (
  Projector,
  ProjectorRegistry,
  count_kind,
  empty_fold,
  fold_rows,
  index_state,
  raw_message,
  stamp_index,
)

_PROJECTOR = Projector(
  format='example',
  fold_revision=1,
  messages_revision=1,
  versions=frozenset({2}),
  fold=lambda fold, step, record: (count_kind(fold, record), {'ts': None, 'kind': record}),
  messages=raw_message,
  message_types=frozenset({'harness_event'}),
  owner=lambda header: None,
  system_prompt=lambda records: None,
  tools=lambda records: None,
)


def _record(format='example', version=2) -> Record:
  return {'format': format, 'id': 'file', 'version': version}


def test_registry_loads_only_the_selected_projector_and_checks_versions(monkeypatch):
  entries = [
    importlib.metadata.EntryPoint('example', 'example:projector', 'bro.trail_projectors'),
    importlib.metadata.EntryPoint('other', 'other:projector', 'bro.trail_projectors'),
  ]
  loaded = []

  def load(entry):
    loaded.append(entry.name)
    return _PROJECTOR

  def entry_points(*, group):
    assert group == 'bro.trail_projectors'
    return entries

  monkeypatch.setattr(importlib.metadata, 'entry_points', entry_points)
  monkeypatch.setattr(importlib.metadata.EntryPoint, 'load', load)
  registry = ProjectorRegistry()
  assert loaded == []
  assert registry.get(_record('missing')) is None
  assert loaded == []
  assert registry.get(_record(version=3)) is None
  assert registry.get(_record()) is _PROJECTOR
  assert loaded == ['example']
  with pytest.raises(TypeError, match='same format'):
    registry.get(_record('other'))


@pytest.mark.parametrize(
  ('source', 'failure', 'cause'),
  [
    (
      'from bro.trails.projectors import decode_response, llm_messages',
      ImportError,
      'decode_response',
    ),
    (
      'from bro.trails.projectors import Projector\n'
      "projector = Projector(format='example', revision=1, versions=frozenset({1}), "
      'fold=lambda state, step, record: (state, {}), messages=lambda step, record, row: [], '
      'message_types=frozenset(), owner=lambda header: None)',
      TypeError,
      'revision',
    ),
  ],
)
def test_legacy_projector_load_failure_names_its_distribution(
  tmp_path, monkeypatch, source, failure, cause
):
  metadata = tmp_path / 'legacy_projector-1.0.dist-info'
  metadata.mkdir()
  (metadata / 'METADATA').write_text('Name: legacy-projector\nVersion: 1.0\n')
  (metadata / 'entry_points.txt').write_text(
    '[bro.trail_projectors]\nexample = legacy_projector:projector\n'
  )
  (tmp_path / 'legacy_projector.py').write_text(source)
  monkeypatch.syspath_prepend(str(tmp_path))
  [distribution] = importlib.metadata.distributions(path=[str(tmp_path)])
  monkeypatch.setattr(
    importlib.metadata, 'entry_points', lambda **options: distribution.entry_points
  )
  with pytest.raises(
    failure, match='legacy-projector.*fold_revision and messages_revision'
  ) as error:
    ProjectorRegistry().require('example')
  assert isinstance(error.value.__cause__, failure)
  assert cause in str(error.value.__cause__)


def test_duplicate_registration_is_refused_without_importing_either_entry(monkeypatch):
  entries = [
    importlib.metadata.EntryPoint('example', f'{module}:projector', 'bro.trail_projectors')
    for module in ('first', 'second')
  ]
  monkeypatch.setattr(importlib.metadata, 'entry_points', lambda **options: entries)
  with pytest.raises(ValueError, match='duplicate trail projector.*example'):
    ProjectorRegistry().get(_record())


def test_fold_emits_each_entry_before_reading_the_next_row():
  entries: list[tuple[int, RowEntry]] = []

  def rows():
    for step, record in enumerate(('one', 'two', 'one')):
      assert len(entries) == step
      yield StoredRow(trail_id='trail', step=step, sha256=record_sha256(record), record=record)

  index = fold_rows(
    _PROJECTOR, rows(), emit_entry=lambda step, entry: entries.append((step, entry))
  )
  assert [(step, entry['kind']) for step, entry in entries] == [(0, 'one'), (1, 'two'), (2, 'one')]
  assert index == {
    'by': 'example@1',
    'through': 3,
    'kinds': {'one': 2, 'two': 1},
    'turns': 0,
    'usage': {},
  }


def test_fold_refuses_a_gap_before_emitting_its_entry():
  row = StoredRow(trail_id='trail', step=2, sha256=record_sha256('one'), record='one')
  with pytest.raises(ValueError, match='expected row at step 0, got 2'):
    fold_rows(
      _PROJECTOR, [row], emit_entry=lambda step, entry: pytest.fail('emitted a row after a gap')
    )


def test_index_state_depends_on_revision_version_and_extent():
  index = stamp_index(_PROJECTOR, empty_fold(), 0)
  assert index_state(None, 0, _PROJECTOR) == 'absent'
  assert index_state(index, 0, _PROJECTOR) == 'current'
  assert index_state(index, 1, _PROJECTOR) == 'behind'
  assert index_state(index, 0, replace(_PROJECTOR, fold_revision=2)) == 'older'
  assert index_state(index, 0, None) == 'newer'
  newer: Stamp = {'by': replace(_PROJECTOR, fold_revision=10).by, 'through': index['through']}
  assert index_state(newer, 0, _PROJECTOR) == 'newer'
  assert index_state(index, 0, replace(_PROJECTOR, messages_revision=2)) == 'current'
