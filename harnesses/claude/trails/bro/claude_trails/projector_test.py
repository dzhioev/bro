import json

import pytest

from bro.claude_trails.format import CLAUDE_FORMAT
from bro.claude_trails.projector import CLAUDE_PROJECTOR
from bro.trails.model import Declared, Record, canonical_json_bytes
from bro.trails.projector_test_helper import assert_legacy_parity
from bro.trails.projectors import ProjectorRegistry, empty_fold

# Claude Code transcript captured against a local Messages stub, with session metadata omitted.
_CAPTURED = r"""
{"type":"queue-operation","timestamp":"2026-11-30T16:17:45.780Z","operation":"enqueue"}
{"type":"queue-operation","timestamp":"2026-11-30T16:17:45.783Z","operation":"dequeue"}
{"type":"user","timestamp":"2026-11-30T16:17:45.855Z","version":"2.1.322","isSidechain":false,"message":{"role":"user","content":"Fixture prompt."}}
{"type":"attachment","timestamp":"2026-11-30T16:17:45.854Z","version":"2.1.322","isSidechain":false,"attachment":{"type":"total_tokens_reminder","text":"<total_tokens>15000000 tokens left</total_tokens>"}}
{"type":"assistant","timestamp":"2026-11-30T16:17:45.954Z","version":"2.1.322","isSidechain":false,"message":{"id":"msg_fixture","type":"message","role":"assistant","model":"claude-sonnet-4-6","content":[{"type":"text","text":"Fixture reply."}],"stop_reason":"end_turn","stop_sequence":null,"usage":{"input_tokens":11,"cache_creation_input_tokens":0,"cache_read_input_tokens":2,"output_tokens":3,"output_tokens_details":{"thinking_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"stop_details":null}}
{"type":"last-prompt","lastPrompt":"Fixture prompt."}
""".strip().splitlines()

_VARIANTS = r"""
{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"toolu_example","content":"first"},{"type":"tool_result","tool_use_id":"toolu_other","content":"second","is_error":true}]}}
{"type":"user","message":{"content":"[Request interrupted by user]"},"interruptedMessageId":"interrupted","isMeta":true}
{"type":"user","message":{"content":"Worker done."},"origin":{"kind":"task-notification"}}
{"type":"assistant","isApiErrorMessage":true,"message":{"model":"<synthetic>","content":[{"type":"text","text":"API error"}]}}
{"type":"assistant","message":{"model":"<synthetic>","usage":{"input_tokens":1},"content":[{"type":"text","text":"No reply"}]}}
{"type":"assistant","message":{"model":"claude-sonnet-4-6","content":[{"type":"text","text":"No usage"}]}}
{"type":"attachment","attachment":{"type":"queued_command","prompt":"One more question","origin":{"kind":"human"}}}
{"type":"attachment","attachment":{"type":"queued_command","prompt":"A task completed","commandMode":"task-notification"}}
{"type":"attachment","attachment":{"type":"queued_command","prompt":"Another task completed","origin":{"kind":"task-notification"}}}
{"type":"ai-title","aiTitle":""}
{"type":"ai-title","aiTitle":"First subject"}
{"type":"ai-title","aiTitle":"Second subject"}
{"type":"system","subtype":"compact_boundary"}
{"type":"mode","mode":"default"}
""".strip().splitlines()


def test_installed_claude_projector_reads_version_one():
  registry = ProjectorRegistry()
  record: Record = {'format': 'claude', 'id': 'fixture', 'version': 1}
  assert registry.get(record) is CLAUDE_PROJECTOR
  assert registry.get({**record, 'version': 2}) is None


def test_claude_fold_and_messages_match_legacy_for_transcript_line_types():
  assert_legacy_parity(
    CLAUDE_PROJECTOR,
    CLAUDE_FORMAT,
    [*_CAPTURED, *_VARIANTS],
    time_field='timestamp',
  )


@pytest.mark.parametrize(
  'record',
  [
    'not json',
    '42',
    '[]',
    '{}',
    '{"type":{},"timestamp":"today"}',
    '{"type":"user","message":[]}',
    '{"type":"assistant","message":"reply"}',
    '{"type":"attachment","attachment":{}}',
    '{"type":"mode","timestamp":true}',
    '{"type":"ai-title","aiTitle":[]}',
  ],
)
def test_unreadable_claude_record_does_not_enter_the_fold(record):
  index = empty_fold()
  folded, entry = CLAUDE_PROJECTOR.fold(index, 0, record)
  assert folded == index == empty_fold()
  assert entry == {'ts': None, 'kind': None}
  assert CLAUDE_PROJECTOR.messages(0, record) == [
    {'type': 'harness_event', 'source': {'step': 0, 'index': 0}, 'ts': None, 'raw': record}
  ]


def _assistant(message_id=None, *, model='recorded-model', content=None, api_error=False):
  response = {
    'model': model,
    'usage': {'input_tokens': 11, 'cache': {'hit': 7}},
    'content': content if content is not None else [{'type': 'text', 'text': 'Reply.'}],
  }
  if message_id is not None:
    response['id'] = message_id
  return json.dumps({'type': 'assistant', 'message': response, 'isApiErrorMessage': api_error})


def test_claude_bills_only_against_last_billed_id_even_across_other_lines():
  initial = _assistant('first', content=[{'type': 'thinking', 'thinking': 'Consider options.'}])
  later_part = _assistant(
    'first', content=[{'type': 'tool_use', 'id': 'toolu_example', 'name': 'read', 'input': {}}]
  )
  records = [
    initial,
    '{"type":"mode","mode":"default"}',
    later_part,
    _assistant('ignored', model='<synthetic>'),
    _assistant('ignored', api_error=True),
    _assistant(),
    _assistant('first'),
    _assistant('second'),
    _assistant('first'),
  ]
  index = empty_fold()
  seen = []
  for step, record in enumerate(records):
    previous = index
    before = json.dumps(previous)
    index, entry = CLAUDE_PROJECTOR.fold(previous, step, record)
    assert json.dumps(previous) == before
    messages = CLAUDE_PROJECTOR.messages(step, record)
    seen.append(('call' in entry, [event['type'] for event in messages]))
  assert seen == [
    (True, ['llm_call', 'reasoning']),
    (False, ['harness_event']),
    (False, ['llm_call', 'tool_call']),
    (False, ['harness_event']),
    (False, ['error']),
    (True, ['llm_call', 'assistant']),
    (False, ['llm_call', 'assistant']),
    (True, ['llm_call', 'assistant']),
    (True, ['llm_call', 'assistant']),
  ]
  assert index['usage'] == {'recorded-model': {'input_tokens': 44, 'cache': {'hit': 28}}}
  assert index.get('state') == {'last_billed': 'first'}


def test_each_response_record_projects_a_call_but_only_the_first_is_credited():
  records = [
    _assistant('same-response', content=[{'type': 'thinking', 'thinking': 'Think.'}]),
    _assistant('same-response'),
  ]
  fold = empty_fold()
  credits = []
  for step, record in enumerate(records):
    calls = [
      event for event in CLAUDE_PROJECTOR.messages(step, record) if event['type'] == 'llm_call'
    ]
    [call] = calls
    assert call.get('response_id') == 'same-response'
    assert call['source']['step'] == step
    assert 'usage' not in call
    fold, entry = CLAUDE_PROJECTOR.fold(fold, step, record)
    if 'call' in entry:
      credits.append((step, entry['call']))
  assert credits == [
    (0, {'model': 'recorded-model', 'usage': json.loads(records[0])['message']['usage']})
  ]


def test_claude_owner_is_the_declared_workspace_not_the_persona():
  declaration: Declared = {
    'record': {'format': 'claude', 'version': 1, 'id': 'fixture'},
    'run': {'harness': 'claude', 'surface': 'ride', 'interactive': True, 'bro': 'dev'},
  }
  assert CLAUDE_PROJECTOR.owner(declaration) is None
  assert (
    CLAUDE_PROJECTOR.owner(
      {**declaration, 'run': {**declaration['run'], 'location': {'workspace': 'fixture'}}}
    )
    == 'fixture'
  )


def test_utf8_record_with_an_escaped_lone_surrogate_remains_raw():
  record = r'{"type":"ai-title","aiTitle":"\udfff"}'
  index = empty_fold()
  folded, entry = CLAUDE_PROJECTOR.fold(index, 0, record)
  assert folded == index
  assert entry == {'ts': None, 'kind': None}
  [event] = CLAUDE_PROJECTOR.messages(0, record)
  assert event['type'] == 'harness_event'
  assert event.get('raw') == record
  canonical_json_bytes((folded, entry, event))


def _shape(shape_hash: str, shape: dict) -> str:
  return json.dumps({'type': 'api-request-shape', 'shapeHash': shape_hash, 'shape': shape})


def _request(shape_hash: str) -> str:
  return json.dumps({'type': 'api-request', 'shapeHash': shape_hash, 'keep': 0, 'tail': []})


_BOUNDARY = '__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__'


def _snapshot(version: str | None, segments: list, **fields) -> str:
  envelope = {} if version is None else {'version': version}
  attachment = {'type': 'prompt_snapshot', 'systemPrompt': segments, **fields}
  return json.dumps({'type': 'attachment', **envelope, 'attachment': attachment})


def test_in_force_reads_follow_the_latest_request_to_its_shape():
  system = [
    {'type': 'text', 'text': 'You are Claude Code.'},
    {'type': 'text', 'text': '\nPersona.'},
  ]
  first_tools, later_tools = [{'name': 'Read'}], [{'name': 'Read'}, {'name': 'TaskStop'}]
  records = [
    _shape('first', {'system': system, 'tools': first_tools}),
    _request('first'),
    json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'Load TaskStop.'}}),
    _shape('later', {'system': system, 'tools': later_tools}),
    _request('later'),
    _request('first'),
  ]

  def through(step: int) -> list[str]:
    return list(reversed(records[: step + 1]))

  assert CLAUDE_PROJECTOR.system_prompt(through(0)) is None
  assert CLAUDE_PROJECTOR.tools(through(0)) is None
  assert CLAUDE_PROJECTOR.system_prompt(through(2)) == 'You are Claude Code.\nPersona.'
  assert CLAUDE_PROJECTOR.tools(through(2)) == first_tools
  assert CLAUDE_PROJECTOR.tools(through(4)) == later_tools
  assert CLAUDE_PROJECTOR.tools(through(5)) == first_tools


def test_in_force_reads_take_a_shape_without_system_or_tools_as_empty():
  records = [_request('bare'), _shape('bare', {})]
  assert CLAUDE_PROJECTOR.system_prompt(records) == ''
  assert CLAUDE_PROJECTOR.tools(records) == []


@pytest.mark.parametrize(
  ('records', 'error'),
  [
    ([_request('missing'), _shape('other', {})], 'no earlier record holds request shape missing'),
    ([json.dumps({'type': 'api-request'})], 'names no shape hash'),
    (
      [_request('image'), _shape('image', {'system': [{'type': 'image'}]})],
      'system must be text',
    ),
    ([_snapshot(None, ['No release named.'])], 'names no release'),
    ([_snapshot('2.1.296oops', ['Trailing text.'])], 'names no release'),
  ],
)
def test_in_force_reads_refuse_a_request_whose_shape_cannot_be_read(records, error):
  with pytest.raises(ValueError, match=error):
    CLAUDE_PROJECTOR.system_prompt(iter(records))


def test_a_request_shape_and_a_sole_snapshot_project_the_same_system_prompt():
  shape = {
    'system': [
      {'type': 'text', 'text': 'You are Claude Code.'},
      {'type': 'text', 'text': '\nCached persona.'},
      {'type': 'text', 'text': 'Dynamic one.\n\nDynamic two.'},
    ]
  }
  snapshot = _snapshot(
    '2.1.280',
    ['\nCached persona.', _BOUNDARY, 'Dynamic one.', 'Dynamic two.'],
    cliPrefix='You are Claude Code.',
  )
  [from_shape] = CLAUDE_PROJECTOR.messages(1, _shape('fixture', shape))
  [from_snapshot] = CLAUDE_PROJECTOR.messages(2, snapshot)
  assert from_shape['type'] == from_snapshot['type'] == 'system_prompt'
  assert from_snapshot.get('content') == from_shape.get('content')
  assert from_shape.get('content') == ''.join(block['text'] for block in shape['system'])


@pytest.mark.parametrize(
  'record',
  [
    _snapshot('2.1.322', ['Repeated by the request shape.']),
    _snapshot(None, ['No release named.']),
    _snapshot('2.1.296oops', ['A release with trailing text.']),
    _snapshot('2.1.280', [{'type': 'text'}]),
    json.dumps({'type': 'api-request-shape', 'shapeHash': 'broken', 'shape': {'system': [1]}}),
  ],
  ids=['repeated', 'unversioned', 'malformed-release', 'malformed-snapshot', 'malformed-shape'],
)
def test_a_prompt_record_without_a_readable_sole_prompt_projects_raw(record):
  [event] = CLAUDE_PROJECTOR.messages(0, record)
  assert event['type'] == 'harness_event' and event.get('raw') == record


def test_in_force_reads_take_sole_snapshots_and_skip_repeated_ones():
  tools = [{'name': 'Read', 'description': 'Read a file.', 'schema': {}}]
  older = [
    _snapshot('2.1.296', ['\nPersona.']),
    json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'Go.'}}),
    _snapshot('2.1.296', ['\nPersona.'], cliPrefix='Prefix.', tools=tools),
  ]
  assert CLAUDE_PROJECTOR.system_prompt(list(reversed(older[:1]))) == '\nPersona.'
  assert CLAUDE_PROJECTOR.tools(list(reversed(older[:2]))) is None
  assert CLAUDE_PROJECTOR.system_prompt(list(reversed(older))) == 'Prefix.\nPersona.'
  assert CLAUDE_PROJECTOR.tools(list(reversed(older))) == tools

  newer = [
    _snapshot('2.1.322', ['Snapshot text.'], tools=tools),
    _shape('current', {'system': 'Shape text.', 'tools': []}),
    _request('current'),
  ]
  assert CLAUDE_PROJECTOR.system_prompt(list(reversed(newer[:1]))) is None
  assert CLAUDE_PROJECTOR.tools(list(reversed(newer[:1]))) is None
  assert CLAUDE_PROJECTOR.system_prompt(list(reversed(newer))) == 'Shape text.'
  assert CLAUDE_PROJECTOR.tools(list(reversed(newer))) == []
