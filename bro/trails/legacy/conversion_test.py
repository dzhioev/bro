import fcntl
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from shutil import copytree

import pytest

from bro.base.args import CLIError
from bro.llm import wires
from bro.trails import admin, projectors, transition_file
from bro.trails.directory import open_directory
from bro.trails.legacy import backends, conversion, conversion_rows, rows
from bro.trails.local import LocalStore
from bro.trails.model import canonical_json_bytes, tools_sha256

_AT = '2026-11-28T08:00:00.000000Z'
_TAKEN = '2026-11-30T08:00:00.000000Z'
_TOOLS = [{'type': 'function', 'name': 'bro__summon', 'description': 'start a worker'}]
_TOOL_DIGEST = tools_sha256(_TOOLS)
_PROMPT = {'kind': 'system_prompt', 'body': 'Welcome', 'turn_index': 0}
_LINE_PROMPT = (
  '{ "body" : "Tür 🐈 \\"turn_index\\":4", "turn_index" : 0 , '
  f'"kind":"system_prompt", "at":"{_AT}" }}'
)
_CLAUDE_TITLE = '{ "type" : "ai-title", "aiTitle" : "From the transcript", "version":"2.1.9" }'


def _call() -> dict:
  return {
    'kind': 'llm_call',
    'tools_sha256': _TOOL_DIGEST,
    'turn_index': 0,
    'call_index': 1,
    'body': {
      'request': {'model': 'fixture-model', 'temperature': 1.0},
      'response': {
        'model': 'fixture-model',
        'status': 'completed',
        'usage': {
          'input_tokens': 7,
          'output_tokens': 3,
          'input_tokens_details': {'cached_tokens': 1},
          'output_tokens_details': {'reasoning_tokens': 2},
        },
        'output': [
          {
            'type': 'reasoning',
            'summary': [
              {'type': 'summary_text', 'text': 'first'},
              {'type': 'summary_text', 'text': 'second'},
            ],
          },
          {
            'type': 'function_call',
            'name': 'bro__summon',
            'call_id': 'summon-this',
            'arguments': '{}',
          },
        ],
      },
    },
  }


def _line(step: dict) -> dict:
  return {'run_log': 1, 'body': json.dumps({**step, 'at': _AT}, ensure_ascii=False)}


class Snapshot:
  def __init__(self, path: Path):
    self.path = path
    self.ids: set[str] = set()
    tools = path / 'trails' / 'tools'
    tools.mkdir(parents=True)
    (tools / f'{_TOOL_DIGEST}.json').write_bytes(canonical_json_bytes(_TOOLS))
    (path / 'snapshot.json').write_bytes(canonical_json_bytes({'taken_at': _TAKEN}))

  def trail(self, trail_id: str, payloads: list, *, harness: str = 'bro', **overrides) -> None:
    native = overrides.pop('native', {})
    header = {
      'id': trail_id,
      'harness': harness,
      'started_at': _AT,
      'last_alive_at': _AT,
      'surface': 'call',
      'interactive': True,
      'format': 1,
      **overrides,
    }
    trail_format = backends.get_format(harness)
    state = rows.AggregateState({'native': native}, trail_format)
    stored = rows.build_rows(
      trail_id=trail_id,
      offset=0,
      payloads=payloads,
      trail_format=trail_format,
      default_timestamp=_AT,
      state=state,
      seen_billing_keys=set(),
    )
    self.ids.add(trail_id)
    directory = self.path / 'trails' / trail_id
    directory.mkdir()
    document = {**rows.state_fields(state, len(stored)), **header}
    self.write_header(trail_id, document)
    self.write_rows(trail_id, stored)
    (self.path / 'inventory.json').write_bytes(canonical_json_bytes(sorted(self.ids)))

  def read_header(self, trail_id: str) -> dict:
    return json.loads((self.path / 'trails' / trail_id / 'header.json').read_bytes())

  def write_header(self, trail_id: str, header: dict) -> None:
    (self.path / 'trails' / trail_id / 'header.json').write_bytes(canonical_json_bytes(header))

  def read_rows(self, trail_id: str) -> list[dict]:
    return [
      json.loads(line)
      for line in (self.path / 'trails' / trail_id / 'steps.jsonl').read_bytes().split(b'\n')
      if line
    ]

  def write_rows(self, trail_id: str, stored: list[dict]) -> None:
    (self.path / 'trails' / trail_id / 'steps.jsonl').write_bytes(
      b''.join(canonical_json_bytes(row) + b'\n' for row in stored)
    )

  def run(self, output: Path) -> tuple[int | None, dict]:
    status = admin.main(['trails', 'convert', str(self.path), '-o', str(output)])
    return status, json.loads((output / 'report.json').read_bytes())


def _files(root: Path) -> dict[Path, bytes]:
  return {file.relative_to(root): file.read_bytes() for file in root.rglob('*') if file.is_file()}


def test_conversion_preserves_records_and_produces_a_repeatable_store(tmp_path, monkeypatch):
  def refuse_credentials():
    pytest.fail('conversion contacted the credential store')

  monkeypatch.setattr(admin, 'default_store', refuse_credentials)
  snapshot = Snapshot(tmp_path / 'snapshot')
  line_call = _line({**_call(), 'wire': 'responses', 'stopped': 'truncated'})
  start_digest = '1' * 64
  snapshot.trail(
    'worker-source',
    [{'run_log': 1, 'body': _LINE_PROMPT}, line_call],
    bro='dev',
    hold='guided',
    version='0.3.1',
    start_sha256=start_digest,
    git={'branch': 'master'},
    location={'host': 'host-A', 'workspace': 'A'},
    native={'llm': {'type': 'openai'}, 'ride_command': 'ride along dev'},
    end={'at': _AT, 'reason': 'error'},
    subject='Not a record title',
    models=['unused'],
    usage={'unused': 1},
    body_storage='mixed',
  )
  snapshot.trail(
    'a-worker',
    [
      _PROMPT,
      {**_call(), 'tokens_in': 99, 'tokens_out': 3, 'tokens_cached': 1, 'tokens_reasoning': 2},
    ],
    summoned_by={'trail_id': 'worker-source', 'step_id': 1, 'index': 2},
    forked_from={'trail_id': 'worker-source', 'step_id': 1},
    location={'host': 'host-A', 'workspace': 'A'},
    version='2',
    end={'at': _AT, 'reason': 'lost'},
  )
  [initial, untagged] = snapshot.read_rows('a-worker')
  untagged['body']['request']['temperature'] = 1
  snapshot.write_rows('a-worker', [initial, untagged])
  snapshot.trail(
    'claude-source',
    [_CLAUDE_TITLE, '{ "type":"user", "message":{"content":"Ask"} }'],
    harness='claude',
    started_at='2026-11-28T07:59:59.321Z',
    last_alive_at='2026-11-28T08:00:01.123456+00:00',
    native={
      'segment': 'transcript',
      'cw_command': 'cw run',
      'harness_version': 'unknown',
      'legacy_summoner': {'session': 'old-session'},
    },
    legacy_launch_context=[
      {'kind': 'system_prompt', 'subtype': 'ride_injected', 'title': 'Context', 'content': 'launch'}
    ],
    end={'at': _AT, 'inference': 'unreported'},
    version='legacy-session-log',
  )
  # The legacy fold normally derives the release; a backfilled header can lack it.
  header = snapshot.read_header('claude-source')
  header['native']['harness_version'] = 'unknown'
  snapshot.write_header('claude-source', header)
  snapshot.trail(
    'claude-other',
    [],
    harness='claude',
    native={'segment': 'new-transcript'},
    last_alive_at='2026-11-28T08:00:00+00:00',
    end={'at': '2026-11-28T08:00:02+00:00', 'reason': 'ok'},
    forked_from={'trail_id': 'claude-source', 'step_id': 1},
  )
  snapshot.trail(
    'claude-resume',
    [],
    harness='claude',
    native={'segment': 'transcript'},
    forked_from={'trail_id': 'claude-source', 'step_id': 0},
  )
  snapshot.trail(
    'native-other',
    [{'kind': 'user_input', 'body': 'Asked first'}, _PROMPT],
    forked_from={'trail_id': 'worker-source', 'step_id': 0},
    version='1',
    location={'host': 'host-B', 'workspace': 'B'},
  )
  snapshot.trail(
    'native-explicit',
    [_line({**_PROMPT, 'session_at': 2})],
    forked_from={'trail_id': 'native-other', 'step_id': 1, 'kind': 'branch'},
    last_alive_at='2026-11-01T08:00:00.000000Z',
    end={'at': _AT, 'reason': 'ok'},
  )

  output = tmp_path / 'output'
  status, report = snapshot.run(output)
  assert status == 0, report
  assert report['ok'] and report['converted_count'] == len(snapshot.ids)
  notes = report['notes']
  assert notes['unverified_legacy_digests'] == [{'trail_id': 'a-worker', 'step': 1}]
  assert notes['token_differences'] == [
    {'trail_id': 'a-worker', 'step': 1, 'fields': ['tokens_in']}
  ]
  assert notes['dropped_subjects'] == [
    {'trail_id': 'worker-source', 'subject': 'Not a record title'}
  ]
  assert {entry['version'] for entry in notes['dropped_version_marks']} == {
    '1',
    '2',
    'legacy-session-log',
  }
  assert notes['lost_ends'] == [{'trail_id': 'a-worker'}]
  assert {'trail_id': 'native-other'} in notes['no_initial_system_prompt']
  older = {
    entry['trail_id']: (entry['host'], entry['workspace']) for entry in notes['older_recorders']
  }
  assert older['native-other'] == ('host-B', 'B')
  assert 'worker-source' not in older and 'native-explicit' not in older
  assert {'trail_id': 'claude-source', 'rule': 'harness_version', 'step': 0} in notes['fills']
  assert {'trail_id': 'a-worker', 'rule': 'wire_responses', 'step': 1} in notes['fills']
  assert {'trail_id': 'worker-source', 'rule': 'end_detail'} in notes['fills']
  assert {'trail_id': 'worker-source', 'rule': 'native_record_id'} in notes['fills']
  assert {'trail_id': 'worker-source', 'rule': 'session_at', 'step': 0} in notes['fills']

  assert {
    (entry['trail_id'], entry['field'], entry['before'], entry['after'])
    for entry in notes['fills']
    if entry['rule'] == 'legacy_header_time'
  } == {
    ('claude-source', 'started_at', '2026-11-28T07:59:59.321Z', '2026-11-28T07:59:59.321000Z'),
    (
      'claude-source',
      'last_alive_at',
      '2026-11-28T08:00:01.123456+00:00',
      '2026-11-28T08:00:01.123456Z',
    ),
    ('claude-other', 'last_alive_at', '2026-11-28T08:00:00+00:00', _AT),
    ('claude-other', 'end.at', '2026-11-28T08:00:02+00:00', '2026-11-28T08:00:02.000000Z'),
  }

  again = tmp_path / 'again'
  copy = copytree(snapshot.path, tmp_path / 'copied-snapshot')
  (copy / 'inventory.json').touch()
  assert admin.main(['trails', 'convert', '--jobs', '3', str(copy), '-o', str(again)]) == 0
  assert _files(output) == _files(again)
  raw = (output / 'transition.json').read_bytes()
  assert transition_file.decode(raw) == {'starts': {'worker-source': start_digest}, 'pointers': {}}
  with LocalStore(output / 'store') as store:
    assert {entry['trail_id'] for entry in store.check() if entry['ok']} == snapshot.ids
    with store.export_snapshot('worker-source') as (header, records):
      prompt, call = records
      length = len(json.loads(_LINE_PROMPT)['body'])
      assert prompt['record'] == _LINE_PROMPT.replace(' : 0 ,', f' : 0,"session_at":{length} ,')
      assert call['record'] == line_call['body']
      assert header['end'] == {'at': _AT, 'reason': 'error', 'detail': 'no detail recorded'}
      assert header['tools'] == [_TOOL_DIGEST]
      assert store.get_tool(_TOOL_DIGEST) == _TOOLS
      assert header['run'].get('launch') == 'ride along dev'
      assert header['run'].get('hold') == 'guided'
    with store.export_snapshot('a-worker') as (header, records):
      prompt, call = records
      assert header.get('summoned_by') == {
        'trail_id': 'worker-source',
        'step': 1,
        'call_id': 'summon-this',
      }
      assert 'forked_from' in header and header['forked_from']['kind'] == 'resume'
      assert header['end'] is None
      assert json.loads(prompt['record'])['session_at'] == len(_PROMPT['body'])
      expected_call = _call()
      expected_call['body']['request']['temperature'] = 1
      assert call['record'].encode() == canonical_json_bytes(
        {**expected_call, 'wire': 'responses', 'at': _AT}
      )
    with store.export_snapshot('claude-source') as (header, records):
      assert next(records)['record'] == _CLAUDE_TITLE
      assert header['end'] is None
      assert header['record'] == {'format': 'claude', 'version': 1, 'id': 'transcript'}
      assert header['run'].get('harness_version') == '2.1.9'
      assert header['run'].get('launch') == 'cw run'
      assert header['run'].get('summoner_session') == 'old-session'
      assert 'launch_context' in header['run']
      assert header['run']['launch_context'][0]['content'] == 'launch'
      assert {'version', 'bro', 'hold', 'recipe'}.isdisjoint(header['run'])
    for trail_id, kind in [
      ('native-other', 'trail'),
      ('native-explicit', 'branch'),
      ('claude-resume', 'resume'),
      ('claude-other', 'branch'),
    ]:
      with store.export_snapshot(trail_id) as (header, _):
        assert 'forked_from' in header and header['forked_from']['kind'] == kind


@pytest.mark.parametrize(
  'header',
  [
    {'started_at': '2026-11-28T08:00:00.12Z'},
    {'started_at': '2026-02-30T08:00:00.123Z'},
    {'started_at': '2026-11-28T08:00:00+00:00'},
    {'last_alive_at': '2026-11-28T08:00:00.123Z'},
    {'last_alive_at': '2026-11-28T09:00:00.123456+01:00'},
    {'last_alive_at': '2026-11-28T08:00:00.123+00:00'},
    {'end': {'at': '2026-11-28T08:00:00Z', 'reason': 'ok'}},
    {'end': {'at': '2026-11-28T08:00:00.123Z', 'reason': 'ok'}},
  ],
)
def test_conversion_refuses_unrecognised_header_times(tmp_path, header):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('source', [_CLAUDE_TITLE], harness='claude', native={'segment': 'log'}, **header)

  status, report = snapshot.run(tmp_path / 'output')

  assert status == 1 and report['converted_count'] == 0
  [refusal] = report['blocking']['every_trail_converted']
  assert refusal['trail_id'] == 'source' and 'timestamp' in refusal['reason']
  assert not any(entry['rule'] == 'legacy_header_time' for entry in report['notes']['fills'])


def test_parallel_conversion_reports_refusals_without_stopping_other_trails(tmp_path):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('a-empty', [_PROMPT])
  snapshot.write_rows('a-empty', [])
  snapshot.trail('b-mixed', [_line(_PROMPT), {'kind': 'user_input', 'body': 'hello'}])
  snapshot.trail('c-ok', [_PROMPT])
  serial, parallel = tmp_path / 'serial', tmp_path / 'parallel'
  status, report = snapshot.run(serial)
  assert status == 1 and report['converted_count'] == 1
  assert [
    (entry['trail_id'], entry['step']) for entry in report['blocking']['every_trail_converted']
  ] == [('a-empty', 0), ('b-mixed', 1)]

  assert (
    admin.main(['trails', 'convert', '--jobs', '2', str(snapshot.path), '-o', str(parallel)]) == 1
  )
  assert _files(parallel) == _files(serial)


def test_conversion_refuses_nonpositive_jobs_before_creating_output(tmp_path):
  output = tmp_path / 'output'
  with pytest.raises(CLIError, match='jobs must be positive'):
    admin.main(['trails', 'convert', '--jobs', '0', str(tmp_path / 'snapshot'), '-o', str(output)])
  assert not output.exists()


def test_only_a_missing_summoner_row_goes_to_the_transition_file(tmp_path):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('parent', [_PROMPT, _call()])
  pointers = {
    'defer': {'trail_id': 'parent', 'step_id': 2, 'index': 2},
    'missing': {'trail_id': 'not-in-snapshot', 'step_id': 2, 'index': 2},
    'wrong-part': {'trail_id': 'parent', 'step_id': 1, 'index': 1},
    'ordinal-not-part': {'trail_id': 'parent', 'step_id': 1, 'index': 3},
    'no-step': {'trail_id': 'parent'},
    'no-index': {'trail_id': 'parent', 'step_id': 2},
  }
  for trail_id, pointer in pointers.items():
    snapshot.trail(trail_id, [_PROMPT], summoned_by=pointer)
  output = tmp_path / 'output'

  status, report = snapshot.run(output)

  assert status == 0, report
  assert {entry['trail_id']: entry['case'] for entry in report['notes']['summon_pointers']} == {
    'defer': 'summoner_row_missing',
    'missing': 'summoner_not_in_snapshot',
    'wrong-part': 'no_tool_call_at_index',
    'ordinal-not-part': 'no_tool_call_at_index',
    'no-step': 'trail_only',
    'no-index': 'step_without_index',
  }
  assert transition_file.decode((output / 'transition.json').read_bytes()) == {
    'starts': {},
    'pointers': {'defer': {'step': 2, 'index': 2}},
  }
  with LocalStore(output / 'store') as store:
    for trail_id, pointer in pointers.items():
      assert store.get_trail(trail_id).get('summoned_by') == {'trail_id': pointer['trail_id']}


@pytest.mark.parametrize(
  ('group', 'edit'),
  [
    (
      'every_trail_converted',
      lambda snapshot: snapshot.write_header(
        'source', {**snapshot.read_header('source'), 'unknown': 1}
      ),
    ),
    (
      'every_trail_converted',
      lambda snapshot: snapshot.write_rows(
        'source', [{**snapshot.read_rows('source')[0], 'unknown': 1}]
      ),
    ),
    ('every_trail_converted', lambda snapshot: snapshot.write_rows('source', [])),
    (
      'legacy_digest',
      lambda snapshot: snapshot.write_rows(
        'source', [{**snapshot.read_rows('source')[0], 'payload_sha256': '0' * 64}]
      ),
    ),
    (
      'index_equality',
      lambda snapshot: snapshot.write_header(
        'source', {**snapshot.read_header('source'), 'turn_count': 1}
      ),
    ),
    (
      'index_equality',
      lambda snapshot: snapshot.write_rows(
        'source', [{**snapshot.read_rows('source')[0], 'usage': {}}]
      ),
    ),
    (
      'edges',
      lambda snapshot: snapshot.write_header(
        'source',
        {**snapshot.read_header('source'), 'forked_from': {'trail_id': 'missing', 'step_id': 2}},
      ),
    ),
  ],
)
def test_blocking_findings_are_reported_and_exit_one(
  tmp_path, group: str, edit: Callable[[Snapshot], None]
):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('source', [_line(_PROMPT)])
  edit(snapshot)
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 1 and not report['ok']
  assert report['blocking'][group][0]['trail_id'] == 'source'
  if group == 'every_trail_converted':
    assert report['converted_count'] == 0


def test_conversion_detects_a_change_to_bytes_and_messages_independently(tmp_path, monkeypatch):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('source', [_line(_PROMPT)])
  insert = conversion_rows._insert_session_at
  monkeypatch.setattr(
    conversion_rows, '_insert_session_at', lambda line, body: insert(line, body) + ' '
  )
  projector = projectors.registry.require('bro')

  def changed_messages(step, record, entry):
    return [
      {**message, 'content': 'different'} for message in projector.messages(step, record, entry)
    ]

  monkeypatch.setattr(
    projectors.registry, 'require', lambda _: replace(projector, messages=changed_messages)
  )
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 1
  assert report['blocking']['byte_equality'] == [{'trail_id': 'source', 'step': 0}]
  assert report['blocking']['message_equality'] == [{'trail_id': 'source', 'step': 0}]


def test_trail_cannot_mix_native_row_shapes(tmp_path):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('mixed', [_line(_PROMPT), {'kind': 'user_input', 'body': 'hello'}])
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 1
  [refusal] = report['blocking']['every_trail_converted']
  assert refusal['trail_id'] == 'mixed' and refusal['step'] == 1
  assert 'mixes' in refusal['reason']


def test_incomplete_snapshot_is_reported_without_converting_any_rows(tmp_path):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('source', [_PROMPT])
  (snapshot.path / 'inventory.json').unlink()
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 1
  assert report['converted_count'] == 0
  assert 'inventory.json' in report['blocking']['inventory'][0]['reason']


def test_snapshot_publication_cannot_interleave_summon_lookup_and_import(tmp_path, monkeypatch):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('parent', [_PROMPT, _call()])
  snapshot.trail('child', [_PROMPT], summoned_by={'trail_id': 'parent', 'step_id': 1, 'index': 2})
  lookup = conversion._summon_calls

  def attempt_publication(*args):
    calls = lookup(*args)
    with open_directory(snapshot.path) as writer:
      with pytest.raises(BlockingIOError):
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return calls

  monkeypatch.setattr(conversion, '_summon_calls', attempt_publication)
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 0, report
  with open_directory(snapshot.path) as writer:
    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize('available', [False, True])
def test_unavailable_or_invalid_wire_refuses_a_row_without_stopping_other_trails(
  tmp_path, monkeypatch, available: bool
):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('a-summoner', [_PROMPT, {**_call(), 'wire': [] if available else 'responses'}])
  snapshot.trail(
    'z-other', [_PROMPT], summoned_by={'trail_id': 'a-summoner', 'step_id': 1, 'index': 2}
  )
  if not available:
    get = wires.registry.get

    def get_without_responses(name: str):
      if name == 'responses':
        raise wires.WireUnavailable('responses decoder is absent')
      return get(name)

    monkeypatch.setattr(wires.registry, 'get', get_without_responses)

  output = tmp_path / 'output'
  status, report = snapshot.run(output)

  assert status == 1
  [refused] = report['blocking']['every_trail_converted']
  assert refused['trail_id'] == 'a-summoner' and refused['step'] == 1
  assert ('wire must be non-empty text' if available else 'responses decoder is absent') in refused[
    'reason'
  ]
  assert report['converted_count'] == 1
  with LocalStore(output / 'store') as store:
    assert [entry['trail_id'] for entry in store.check() if entry['ok']] == ['z-other']


@pytest.mark.parametrize(
  ('payload', 'reason'),
  [
    ({'kind': 'system_prompt', 'body': 'missing turn'}, 'turn_index 0'),
    (_line({**_PROMPT, 'turn_index': False}), 'turn_index 0'),
    (_line({**_PROMPT, 'session_at': 999}), 'session_at'),
  ],
)
def test_invalid_initial_prompt_is_refused(tmp_path, payload, reason):
  snapshot = Snapshot(tmp_path / 'snapshot')
  snapshot.trail('source', [payload])
  status, report = snapshot.run(tmp_path / 'out')
  assert status == 1
  [refused] = report['blocking']['every_trail_converted']
  assert refused['trail_id'] == 'source' and refused['step'] == 0
  assert reason in refused['reason']


def test_token_report_distinguishes_default_zeros_from_mismatches(tmp_path):
  snapshot = Snapshot(tmp_path / 'snapshot')
  first = {**_call(), 'tokens_in': 7, 'tokens_out': 3, 'tokens_reasoning': 0, 'tokens_cached': 0}
  first['body']['response']['usage'] = {
    'input_tokens': 7,
    'output_tokens': 3,
    'output_tokens_details': None,
  }
  second = {**_call(), 'tokens_in': 0, 'tokens_out': 0, 'tokens_reasoning': 0, 'tokens_cached': 1}
  second['body']['response']['usage'] = None
  snapshot.trail('source', [_PROMPT, first, second])
  status, report = snapshot.run(tmp_path / 'output')
  assert status == 0, report
  assert report['notes']['token_differences'] == [
    {'trail_id': 'source', 'step': 2, 'fields': ['tokens_cached']},
  ]
