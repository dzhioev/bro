import json

import pytest

from bro.native_trails.format import BRO_FORMAT, STEP_LINE_FORMAT
from bro.native_trails.projector import BRO_PROJECTOR
from bro.trails.model import Declared, Record, canonical_json_bytes
from bro.trails.projector_test_helper import assert_legacy_parity
from bro.trails.projectors import ProjectorRegistry, StoredTools, empty_fold

# Format-2 step lines emitted by the run log writer with fixture inputs.
_RUN_LOG = r"""
{"body":"Fixture system prompt.","turn_index":0,"session_at":8,"kind":"system_prompt","at":"2026-11-20T10:00:00.000000Z"}
{"turn_index":1,"body":"Fixture prompt.","kind":"user_input","at":"2026-11-20T10:00:00.000000Z"}
{"turn_index":1,"call_index":1,"job_ids":["job-1"],"body":"A worker finished.","kind":"notification","at":"2026-11-20T10:00:00.000000Z"}
{"turn_index":1,"call_index":1,"wire":"responses","stopped":"truncated","tools_sha256":"4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945","body":{"request":{"model":"fixture-model"},"response":{"model":"fixture-model","status":"incomplete","service_tier":"priority","incomplete_details":{"reason":"max_output_tokens"},"usage":{"input_tokens":12,"output_tokens":4,"input_tokens_details":{"cached_tokens":5}},"output":[{"type":"reasoning","summary":[{"type":"summary_text","text":"Inspect the file."}]},{"type":"function_call","name":"read","call_id":"call_1","arguments":"{\"path\":\"readme.md\"}"},{"type":"message","content":[{"type":"output_text","text":"I found the file."}]}]}},"kind":"llm_call","at":"2026-11-20T10:00:00.000000Z"}
{"turn_index":1,"call_index":1,"tool_name":"read","call_id":"call_1","is_error":false,"body":"File contents.","kind":"tool_result","at":"2026-11-20T10:00:00.000000Z"}
{"body":{"message":"fixture error","traceback":""},"kind":"error","at":"2026-11-20T10:00:00.000000Z"}
""".strip().splitlines()


def test_installed_native_projector_reads_only_version_two():
  registry = ProjectorRegistry()
  record: Record = {'format': 'bro', 'id': 'fixture', 'version': 2}
  assert registry.get({**record, 'version': 1}) is None
  assert registry.get(record) is BRO_PROJECTOR


def test_native_fold_and_messages_match_legacy_for_every_step_kind():
  payloads = [{'run_log': STEP_LINE_FORMAT, 'body': line} for line in _RUN_LOG]
  assert_legacy_parity(BRO_PROJECTOR, BRO_FORMAT, payloads, time_field='at')


@pytest.mark.parametrize(
  'record',
  [
    'not json',
    'null',
    '[]',
    '{}',
    '{"kind":[],"body":"hello","at":"today"}',
    '{"kind":"user_input","body":[],"at":"today"}',
    '{"kind":"notification","body":"notice"}',
    '{"kind":"error","at":"today"}',
    '{"kind":"llm_call","body":{"response":{}},"at":"today"}',
    '{"kind":"llm_call","wire":[],"body":{"response":{}},"at":"today"}',
    '{"kind":"llm_call","wire":"responses","body":{"response":[]},"at":"today"}',
    '[' * 2000 + '0' + ']' * 2000,
  ],
)
def test_unreadable_native_record_does_not_enter_the_fold(record):
  index = empty_fold()
  folded, entry = BRO_PROJECTOR.fold(index, 0, record)
  assert folded == index == empty_fold()
  assert entry == {'kind': None, 'ts': None}
  assert BRO_PROJECTOR.messages(0, record) == [
    {'type': 'harness_event', 'source': {'step': 0, 'index': 0}, 'ts': None, 'raw': record}
  ]


def test_uninstalled_wire_does_not_affect_the_fold():
  line = next(json.loads(line) for line in _RUN_LOG if json.loads(line)['kind'] == 'llm_call')
  known = json.dumps(line)
  line['wire'] = 'absent-wire'
  unknown = json.dumps(line)
  before = empty_fold()
  fold, entry = BRO_PROJECTOR.fold(before, 0, unknown)
  assert (fold, entry) == BRO_PROJECTOR.fold(before, 0, known)
  assert fold['usage']['fixture-model']['input_tokens_details'] == {'cached_tokens': 5}
  assert BRO_PROJECTOR.messages(0, unknown) == [
    {
      'type': 'harness_event',
      'source': {'step': 0, 'index': 0},
      'ts': entry['ts'],
      'raw': unknown,
      'missing_wire': 'absent-wire',
    }
  ]


def test_native_owner_uses_the_declared_persona_when_recorded():
  declaration: Declared = {
    'record': {'format': 'bro', 'version': 2, 'id': 'fixture'},
    'run': {'harness': 'bro', 'surface': 'call', 'interactive': True},
  }
  assert BRO_PROJECTOR.owner(declaration) is None
  assert BRO_PROJECTOR.owner({**declaration, 'run': {**declaration['run'], 'bro': 'dev'}}) == 'dev'


def _call_record(output: list[dict], **usage) -> str:
  return json.dumps(
    {
      'kind': 'llm_call',
      'at': '2026-11-20T10:00:00.000000Z',
      'wire': 'responses',
      'body': {'response': {'model': 'fixture-model', 'output': output, 'usage': usage}},
    }
  )


@pytest.mark.parametrize('arguments', ['{"number":1e999}', r'{"text":"\ud800"}'])
def test_unserializable_decoded_arguments_fall_back_to_the_entire_raw_call(arguments):
  record = _call_record(
    [{'type': 'function_call', 'name': 'read', 'call_id': 'call_1', 'arguments': arguments}],
    requests=0.5,
  )
  folded, entry = BRO_PROJECTOR.fold(empty_fold(), 0, record)
  assert folded['usage'] == {'fixture-model': {'requests': 0.5}}
  [event] = BRO_PROJECTOR.messages(0, record)
  assert event['type'] == 'harness_event'
  assert event.get('raw') == record
  canonical_json_bytes((folded, entry, event))


def test_reasoning_summaries_keep_the_wire_position_without_dropping_either():
  record = _call_record(
    [
      {
        'type': 'reasoning',
        'summary': [
          {'type': 'summary_text', 'text': 'First'},
          {'type': 'summary_text', 'text': 'Second'},
        ],
      }
    ]
  )
  assert [
    (event['source']['index'], event.get('content'))
    for event in BRO_PROJECTOR.messages(0, record)
    if event['type'] == 'reasoning'
  ] == [(1, 'First'), (1, 'Second')]


def test_native_usage_overflow_does_not_poison_the_index():
  record = _call_record([], requests=1e308)
  before, _ = BRO_PROJECTOR.fold(empty_fold(), 0, record)
  after, entry = BRO_PROJECTOR.fold(before, 1, record)
  assert after == before
  assert entry == {'kind': None, 'ts': None}
  canonical_json_bytes(after)


def test_native_credits_a_stopped_call_even_without_usage():
  line = json.loads(_call_record([]))
  response = line['body']['response']
  response.pop('usage')
  response['id'] = 'recorded-response'
  line['stopped'] = 'capacity'
  record = json.dumps(line)
  [event] = BRO_PROJECTOR.messages(4, record)
  assert event['type'] == 'llm_call' and event.get('response_id') == response['id']
  assert event.get('stop') == line['stopped']
  assert 'usage' not in event
  fold, entry = BRO_PROJECTOR.fold(empty_fold(), 4, record)
  assert entry.get('call') == {'model': response['model'], 'usage': {}}
  assert fold['usage'] == {}


def _step(kind: str, body: object = 'text', **fields) -> str:
  return json.dumps({'at': '2026-11-20T10:00:00.000000Z', 'kind': kind, 'body': body, **fields})


def test_in_force_reads_stop_at_the_latest_record_naming_their_value():
  parent_tools, child_tools = 'a' * 64, 'b' * 64
  parent = [
    _step('system_prompt', 'Parent prompt.'),
    _step('llm_call', {}, tools_sha256=parent_tools),
  ]
  child = [_step('system_prompt', 'Child prompt.'), _step('user_input')]

  def newest_first(*segments: list[str]):
    for segment in segments:
      yield from reversed(segment)
    raise AssertionError('read past the record that names the value')

  assert BRO_PROJECTOR.system_prompt(newest_first(child)) == 'Child prompt.'
  assert BRO_PROJECTOR.tools(
    newest_first([*child, _step('llm_call', {}, tools_sha256=child_tools)])
  ) == StoredTools(child_tools)
  assert BRO_PROJECTOR.tools(newest_first(child, parent)) == StoredTools(parent_tools)
  assert BRO_PROJECTOR.system_prompt(iter(['not json', _step('user_input')])) is None
  assert BRO_PROJECTOR.tools(iter(child)) is None


@pytest.mark.parametrize(
  ('read', 'record', 'error'),
  [
    (BRO_PROJECTOR.tools, _step('llm_call', {}), 'tool list digest'),
    (BRO_PROJECTOR.system_prompt, _step('system_prompt', ['not', 'text']), 'body must be text'),
  ],
)
def test_in_force_reads_refuse_a_malformed_prompt_or_call(read, record, error):
  with pytest.raises(ValueError, match=error):
    read(iter([record]))
