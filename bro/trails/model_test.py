import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from bro.base.lulid import lulid
from bro.trails import model


@pytest.fixture
def start():
  return {
    'id': lulid(),
    'record': {'format': 'future-harness', 'version': 0, 'id': 'record-file'},
    'run': {
      'harness': 'future-harness',
      'interactive': False,
      'surface': 'call',
      'version': '1.0',
      'bro': 'example',
      'hold': 'future-hold',
      'recipe': {'configuration': [None]},
      'extension': {'new': True},
      'launch': '',
    },
  }


@pytest.fixture
def stored(start):
  return {
    **start,
    'id': 'older-id',
    'schema': 1,
    'extent': 0,
    'tools': [],
    'end': None,
    'started_at': '2026-11-20T10:00:00.000000Z',
    'last_alive_at': '2026-11-20T10:45:00.000000Z',
  }


@pytest.mark.parametrize(
  'pointer',
  [{'trail_id': 'elsewhere'}, {'trail_id': 'elsewhere', 'step': 0, 'call_id': 'call-key'}],
)
def test_start_preserves_declarations_without_requiring_a_known_harness_or_parent(start, pointer):
  start['forked_from'] = {'trail_id': 'older-id', 'step': 10, 'kind': 'resume'}
  start['summoned_by'] = pointer
  request = model.validate_start(start)
  assert request == start
  assert model.declared_members(request) == {
    key: value for key, value in start.items() if key != 'id'
  }


@pytest.mark.parametrize(
  ('field', 'bad'),
  [
    ('id', 'older-id'),
    ('index', None),
    ('record', None),
    ('record', {'format': 'Capital', 'version': 0, 'id': 'r'}),
    ('record', {'format': 'harness', 'version': True, 'id': 'r'}),
    ('record', {'format': 'harness', 'version': 0, 'id': ''}),
    ('record', {'format': 'harness', 'version': 0, 'id': 'r', 'extra': 1}),
    ('forked_from', None),
    ('forked_from', {'trail_id': 'bad/path', 'step': 0, 'kind': 'resume'}),
    ('forked_from', {'trail_id': 't', 'step': 0}),
    ('forked_from', {'trail_id': 't', 'step': False, 'kind': 'resume'}),
    ('forked_from', {'trail_id': 't', 'step': 0, 'kind': 'other'}),
    ('summoned_by', {'trail_id': 't', 'step': 1}),
    ('summoned_by', {'trail_id': 't', 'call_id': 'call'}),
    ('summoned_by', {'trail_id': 't', 'step': 1, 'call_id': ''}),
    ('summoned_by', {'trail_id': 't', 'step': -1, 'call_id': 'call'}),
  ],
)
def test_start_refuses_invalid_envelopes(start, field, bad):
  with pytest.raises(model.InvalidRequest):
    model.validate_start({**start, field: bad})


@pytest.mark.parametrize(
  'field', ['harness', 'interactive', 'surface', 'version', 'bro', 'hold', 'recipe']
)
def test_start_requires_all_seven_run_members(start, field):
  del start['run'][field]
  with pytest.raises(model.InvalidRequest, match=rf'run missing fields: .*{field}'):
    model.validate_start(start)


@pytest.mark.parametrize(
  ('field', 'bad'),
  [
    ('interactive', 1),
    ('harness_version', ''),
    ('launch', None),
    ('location', []),
    ('git', 'main'),
    ('recipe', []),
    ('launch_context', []),
    ('summoner_session', {}),
    ('extension', {1: 'value'}),
  ],
)
def test_start_refuses_wrong_run_shapes(start, field, bad):
  start['run'][field] = bad
  with pytest.raises(model.InvalidRequest):
    model.validate_start(start)


def test_import_accepts_earlier_run_facts_without_inventing_any(stored):
  stored['run'] = {
    'harness': 'claude',
    'interactive': True,
    'surface': 'ride',
    'summoner_session': 'earlier-session',
    'launch_context': [
      {'kind': 'system', 'subtype': 'prompt', 'title': 'Prompt', 'content': 'hello'}
    ],
  }
  assert model.validate_exported_header(stored) == stored
  del stored['run']['interactive']
  with pytest.raises(model.InvalidRequest, match='interactive'):
    model.validate_exported_header(stored)


def test_import_refuses_a_served_or_unfinished_header(stored):
  now = datetime(2026, 11, 20, 11, 45, tzinfo=UTC)
  served = model.serve_header(model.validate_stored_header(stored), None, now=now)
  assert model.validate_header(served) == served
  with pytest.raises(model.InvalidRequest, match='index'):
    model.validate_exported_header(served)
  with pytest.raises(model.InvalidRequest, match='end'):
    model.validate_exported_header({**stored, 'end': served['end']})
  with pytest.raises(model.InvalidRequest, match='import mark'):
    model.validate_exported_header({**stored, 'importing': {'end': None, 'extent': 2, 'tools': []}})


@pytest.mark.parametrize('field', ['started_at', 'last_alive_at', 'end.at'])
def test_import_rejects_non_ascii_timestamp_digits(stored, field):
  time = '２０２６-11-20T10:45:00.000000Z'
  if field == 'end.at':
    stored['end'] = {'at': time, 'reason': 'ok'}
  else:
    stored[field] = time
  with pytest.raises(model.InvalidRequest, match=field):
    model.validate_exported_header(stored)


def test_unreported_end_is_inferred_only_at_the_hour_and_never_stored(stored):
  header = model.validate_stored_header(stored)
  hour_later = datetime(2026, 11, 20, 11, 45, tzinfo=UTC)
  assert model.serve_header(header, None, now=hour_later - timedelta(microseconds=1))['end'] is None
  assert model.serve_header(header, None, now=hour_later)['end'] == {
    'at': header['last_alive_at'],
    'inference': 'unreported',
  }
  assert header['end'] is None
  kept_alive = model.timestamp(hour_later)
  assert (
    model.serve_header({**header, 'last_alive_at': kept_alive}, None, now=hour_later)['end'] is None
  )
  ended = model.make_end(header['last_alive_at'], 'raised', 'no input')
  assert model.serve_header({**header, 'end': ended}, None, now=hour_later)['end'] == ended


@pytest.mark.parametrize(
  ('reason', 'detail', 'message'),
  [
    ('raised', None, 'non-empty text'),
    ('error', '', 'non-empty text'),
    ('ok', '', 'non-empty text'),
    ('ok', False, 'text or null'),
    ('other', 'reason', 'end reason'),
  ],
)
def test_end_refuses_invalid_outcomes(stored, reason, detail, message):
  with pytest.raises(model.InvalidRequest, match=message):
    model.make_end(stored['last_alive_at'], reason, detail)


@pytest.mark.parametrize('validate', [model.validate_header, model.validate_stored_header])
def test_header_refuses_newer_schema_before_interpreting_its_fields(validate):
  with pytest.raises(
    model.InvalidRequest, match=r'unsupported trail schema 2; supported schema: 1'
  ):
    validate({'schema': 2, 'new_member': True})


def test_header_accepts_an_index_from_an_earlier_revision_with_less_coverage(stored):
  stored['extent'] = 2
  index = {
    'by': 'future-harness@1',
    'build': 'b',
    'through': 1,
    'usage': {},
    'kinds': {},
    'turns': 0,
  }
  assert model.validate_header({**stored, 'index': index, 'search': None})['index'] == index


@pytest.mark.parametrize(
  ('override', 'reason'),
  [
    ({'through': 3}, 'stamp through exceeds trail extent'),
    ({'by': 'other@1'}, 'index projector format does not match record format'),
  ],
)
def test_header_refuses_impossible_stamps(stored, override, reason):
  stored['extent'] = 2
  index = {
    'by': 'future-harness@1',
    'build': 'b',
    'through': 1,
    'usage': {},
    'kinds': {},
    'turns': 0,
    **override,
  }
  with pytest.raises(model.InvalidRequest, match=reason):
    model.validate_header({**stored, 'index': index, 'search': None})


def test_digests_cover_utf8_records_canonical_tools_and_ordered_binary_digests():
  record = 'not json\0\n\u2028é'
  first = hashlib.sha256(record.encode()).digest()
  second = hashlib.sha256(b'other record').digest()
  assert model.record_sha256(record) == first.hex()
  assert (
    model.tools_sha256([{'z': 'é', 'a': 1}])
    == hashlib.sha256('[{"a":1,"z":"é"}]'.encode()).hexdigest()
  )
  assert (
    model.trail_sha256(iter([first.hex(), second.hex()]))
    == hashlib.sha256(first + second).hexdigest()
  )
  assert model.trail_sha256(iter([])) == hashlib.sha256(b'').hexdigest()
  with pytest.raises(model.InvalidRequest, match='utf-8'):
    model.record_sha256('\ud800')


def test_row_validation_preserves_opaque_text_and_checks_its_digest():
  text = 'opaque\0\n\u2028'
  stored = {'trail_id': 't', 'step': 0, 'sha256': model.record_sha256(text), 'record': text}
  served = {**stored, 'index': {'ts': None, 'kind': None}}
  assert model.validate_stored_row(stored) == stored
  assert model.validate_row(served) == served
  for invalid in (
    {**stored, 'step': False},
    {**stored, 'record': 'changed'},
    {**stored, 'version': 2},
  ):
    with pytest.raises(model.InvalidRequest):
      model.validate_stored_row(invalid)
