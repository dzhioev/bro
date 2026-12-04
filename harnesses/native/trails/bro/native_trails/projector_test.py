import json

import pytest

from bro.native_trails.projector import BRO_PROJECTOR
from bro.trails.model import Declared, Record, canonical_json_bytes
from bro.trails.projectors import ProjectorRegistry, empty_fold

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


def test_native_projects_a_run_log_and_counts_its_truncated_call():
  index = empty_fold()
  events = []
  for step, record in enumerate(_RUN_LOG):
    index, entry = BRO_PROJECTOR.fold(index, step, record)
    events.extend(BRO_PROJECTOR.messages(step, record, entry))

  assert [item['type'] for item in events] == [
    'system_prompt',
    'user_input',
    'notification',
    'llm_call',
    'reasoning',
    'tool_call',
    'assistant',
    'tool_result',
    'error',
  ]
  _, _, _, call, reasoning, tool, assistant, result, _ = events
  assert call['stop'] == 'truncated'
  assert call['service_tier'] == 'priority'
  assert index['turns'] == 1
  assert index['kinds']['llm_call'] == 1
  assert index['usage'] == {
    'fixture-model': {
      'input_tokens': 12,
      'output_tokens': 4,
      'input_tokens_details': {'cached_tokens': 5},
    }
  }
  assert reasoning['content'] == 'Inspect the file.'
  assert tool['arguments'] == {'path': 'readme.md'}
  assert tool['call_id'] == result['call_id'] == 'call_1'
  assert assistant['content'] == 'I found the file.'
  assert result['content'] == 'File contents.'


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
  assert BRO_PROJECTOR.messages(0, record, entry) == [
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
  assert BRO_PROJECTOR.messages(0, unknown, entry) == [
    {'type': 'harness_event', 'source': {'step': 0, 'index': 0}, 'ts': entry['ts'], 'raw': unknown}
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
  [event] = BRO_PROJECTOR.messages(0, record, entry)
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
  _, entry = BRO_PROJECTOR.fold(empty_fold(), 0, record)
  assert [
    (event['source']['index'], event.get('content'))
    for event in BRO_PROJECTOR.messages(0, record, entry)
    if event['type'] == 'reasoning'
  ] == [(1, 'First'), (1, 'Second')]


def test_native_usage_overflow_does_not_poison_the_index():
  record = _call_record([], requests=1e308)
  before, _ = BRO_PROJECTOR.fold(empty_fold(), 0, record)
  after, entry = BRO_PROJECTOR.fold(before, 1, record)
  assert after == before
  assert entry == {'kind': None, 'ts': None}
  canonical_json_bytes(after)
