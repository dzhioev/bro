import json
from typing import cast

import pytest

from bro.base.lulid import is_lulid, lulid
from bro.trails.local import LocalStore
from bro.trails.model import Declared, Edge, validate_start
from bro.trails.record.recording_map import RecordingMap, Span, TrailEntry
from bro.trails.record.spine import MappedStart
from bro.trails.store import TrailCollision, TransientUnavailable


def _request(**fields) -> Declared:
  return cast(
    Declared,
    {
      'record': {'format': 'bro', 'version': 2, 'id': 'run'},
      'run': {
        'harness': 'bro',
        'version': 'test',
        'hold': 'unattended',
        'interactive': False,
        'surface': 'ask',
        'bro': 'dev',
        'recipe': {'type': 'echo', 'model': 'echo'},
      },
      **fields,
    },
  )


def test_map_is_persisted_before_start_and_a_lost_reply_retries_the_same_request(
  tmp_path, monkeypatch
):
  recording_map = RecordingMap.load(tmp_path / 'session')
  request = _request()
  pending = MappedStart.prepare(recording_map, 'run', (Span(0),), request)
  entry = RecordingMap.load(recording_map.path.parent).records['run'][0]
  assert is_lulid(entry.id)
  assert entry.id == pending.request['id']
  assert 'id' not in request
  store = LocalStore(tmp_path / 'store')
  original_start = store.start_trail
  requests = []

  def lose_first_reply(named):
    persisted = RecordingMap.load(recording_map.path.parent).records['run'][0]
    assert persisted.id == named['id']
    requests.append(named)
    response = original_start(named)
    if len(requests) == 1:
      raise TransientUnavailable('reply lost')
    return response

  monkeypatch.setattr(store, 'start_trail', lose_first_reply)
  with store:
    with pytest.raises(TransientUnavailable, match='reply lost'):
      pending.start(store)
    assert 'recipe' in request['run']
    request['run']['recipe']['model'] = 'changed'
    recording = pending.start(store)
    assert requests[0] == requests[1]
    assert recording.trail_id == entry.id
    assert recording.extent == 0
    recording.append(['  continued  '])
    assert pending.start(store).extent == 1
    assert [trail['id'] for trail in store.iter_trails()] == [entry.id]
    assert store.get_row(entry.id, 0)['record'] == '  continued  '


def test_failed_map_write_sends_no_start_and_keeps_the_previous_map(tmp_path, monkeypatch):
  recording_map = RecordingMap.load(tmp_path)

  def fail_save(self):
    raise OSError('map not writable')

  monkeypatch.setattr(RecordingMap, 'save', fail_save)
  with pytest.raises(OSError, match='map not writable'):
    MappedStart.prepare(recording_map, 'run', (Span(0),), _request())
  assert recording_map.records == {}
  assert not recording_map.path.exists()


def test_mapped_start_persists_the_edge_and_propagates_a_collision(tmp_path, monkeypatch):
  with LocalStore(tmp_path / 'store') as store:
    parent = store.start_trail(validate_start({'id': lulid(), **_request()}))
    edge: Edge = {'trail_id': parent['id'], 'step': 0, 'kind': 'resume'}
    monkeypatch.setattr('bro.trails.record.spine.lulid', lambda: parent['id'])
    recording_map = RecordingMap.load(tmp_path / 'session')
    pending = MappedStart.prepare(recording_map, 'run', (Span(1),), _request(forked_from=edge))
    assert recording_map.records['run'][0].forked_from == {
      'trail_id': parent['id'],
      'step_id': 0,
      'kind': 'resume',
    }
    assert pending.request.get('forked_from') == edge
    with pytest.raises(TrailCollision):
      pending.start(store)


@pytest.mark.parametrize(
  'fields',
  [{'id': lulid()}, {'forked_from': None}, {'lineage': {'segment': 'record', 'lines': []}}],
)
def test_mapped_start_rejects_invalid_declarations(tmp_path, fields):
  with pytest.raises(ValueError):
    MappedStart.prepare(RecordingMap.load(tmp_path), 'run', (Span(0),), _request(**fields))


def test_mapped_start_appends_to_a_known_record_after_its_span_is_closed(tmp_path):
  recording_map = RecordingMap.load(tmp_path)
  prior = TrailEntry(lulid(), (Span(0, 3),), ended=True)
  recording_map.set_entries('record', [prior])
  MappedStart.prepare(recording_map, 'record', (Span(3),), _request())
  persisted = json.loads(recording_map.path.read_text())['records']['record']['trails']
  assert len(persisted) == 2
  assert persisted[0] == prior.to_wire()
  assert persisted[1]['spans'] == [[3, None]]


def test_mapped_start_closes_the_last_trails_open_span_in_the_same_write(tmp_path, monkeypatch):
  recording_map = RecordingMap.load(tmp_path)
  prior = TrailEntry(lulid(), (Span(0, 2), Span(5)))
  recording_map.set_entries('record', [prior])
  writes = []
  original_save = RecordingMap.save

  def counted_save(self):
    writes.append([entry.to_wire() for entry in self.records['record']])
    original_save(self)

  monkeypatch.setattr(RecordingMap, 'save', counted_save)
  MappedStart.prepare(recording_map, 'record', (Span(8),), _request(), closing=5)
  assert len(writes) == 1
  persisted = json.loads(recording_map.path.read_text())['records']['record']['trails']
  assert [entry['spans'] for entry in persisted] == [[[0, 2], [5, 8]], [[8, None]]]
