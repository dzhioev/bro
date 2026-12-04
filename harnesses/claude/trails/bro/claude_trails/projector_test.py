import json

import pytest

from bro.claude_trails.projector import CLAUDE_PROJECTOR
from bro.trails.model import Declared, Record, canonical_json_bytes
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


def test_claude_projects_transcript_roles_and_usage():
  index = empty_fold()
  events = []
  for step, record in enumerate([*_CAPTURED, *_VARIANTS]):
    index, entry = CLAUDE_PROJECTOR.fold(index, step, record)
    events.extend(CLAUDE_PROJECTOR.messages(step, record, entry))

  assert index.get('subject') == 'First subject'
  assert index['turns'] == 2
  assert index['kinds']['assistant'] == 4
  assert set(index['usage']) == {'claude-sonnet-4-6'}
  assert index['usage']['claude-sonnet-4-6']['input_tokens'] == 11
  assert [item['content'] for item in events if item['type'] == 'assistant'] == ['Fixture reply.']
  assert [item['content'] for item in events if item['type'] == 'user_input'] == [
    'Fixture prompt.',
    '[Request interrupted by user]',
    'One more question',
  ]
  assert [item['content'] for item in events if item.get('event') == 'task-notification'] == [
    'Worker done.',
    'A task completed',
    'Another task completed',
  ]
  assert [
    (item['call_id'], item['is_error']) for item in events if item['type'] == 'tool_result'
  ] == [
    ('toolu_example', False),
    ('toolu_other', True),
  ]
  assert [item['content'] for item in events if item['type'] == 'error'] == [
    [{'type': 'text', 'text': 'API error'}],
  ]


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
  assert CLAUDE_PROJECTOR.messages(0, record, entry) == [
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
    messages = CLAUDE_PROJECTOR.messages(step, record, entry)
    seen.append(('usage' in entry, [event['type'] for event in messages]))
  assert seen == [
    (True, ['llm_call', 'reasoning']),
    (False, ['harness_event']),
    (False, ['tool_call']),
    (False, ['harness_event']),
    (False, ['error']),
    (True, ['llm_call', 'assistant']),
    (False, ['assistant']),
    (True, ['llm_call', 'assistant']),
    (True, ['llm_call', 'assistant']),
  ]
  assert index['usage'] == {'recorded-model': {'input_tokens': 44, 'cache': {'hit': 28}}}
  assert index.get('state') == {'last_billed': 'first'}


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
  [event] = CLAUDE_PROJECTOR.messages(0, record, entry)
  assert event['type'] == 'harness_event'
  assert event.get('raw') == record
  canonical_json_bytes((folded, entry, event))
