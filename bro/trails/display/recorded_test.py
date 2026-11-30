from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from bro.llm.observer import (
  InterimAssistantTextEvent,
  ReasoningEvent,
  ToolCallEvent,
  ToolResultEvent,
  TurnCompletedEvent,
  TurnStartedEvent,
)
from bro.trails.display import (
  AssistantText,
  DisplayDataError,
  DisplaySession,
  HarnessEvent,
  InlineStepBody,
  InterimAssistantText,
  LiveDisplayObserver,
  LiveSource,
  NativeStep,
  Notice,
  Origin,
  RecordedAdapter,
  RecordedSource,
  RendererCapabilities,
  RetainedRenderer,
  SegmentBoundary,
  SpilledStepBody,
  TrailListRow,
  TrailMetadata,
  UserInput,
  preset,
)
from bro.trails.legacy import backends
from bro.trails.legacy.format_test_helper import TEST_FORMAT
from bro.trails.legacy.store import TrailsStore


class FakeClient:
  def __init__(self):
    self.headers: dict[str, dict[str, Any]] = {}
    self.messages: dict[str, list[dict[str, Any]]] = {}
    self.steps: dict[str, list[dict[str, Any]]] = {}
    self.children: dict[str, list[dict[str, Any]]] = {}

  def get_trail(self, trail_id: str) -> dict[str, Any]:
    return self.headers[trail_id]

  def iter_messages(self, trail_id: str, *, after: int | None = None):
    yield from (
      message
      for message in self.messages.get(trail_id, [])
      if after is None or message['source']['step_id'] > after
    )

  def iter_steps(self, trail_id: str, *, after: int | None = None):
    yield from (
      step for step in self.steps.get(trail_id, []) if after is None or step['step_id'] > after
    )

  def collect_messages(
    self, trail_id: str, *, extent: int, types: set[str] | None = None
  ) -> list[dict[str, Any]]:
    return [
      message
      for message in self.iter_messages(trail_id)
      if message['source']['step_id'] < extent and (types is None or message['type'] in types)
    ]

  def iter_trails(self, **filters: Any):
    parent_id = filters.get('forked_from')
    if not isinstance(parent_id, str):
      return
    yield from self.children.get(parent_id, [])


def _client(fake: FakeClient) -> TrailsStore:
  return cast(TrailsStore, fake)


def _header(trail_id: str, **changes: Any) -> dict[str, Any]:
  return {
    'id': trail_id,
    'harness': 'bro',
    'bro': 'dev',
    'version': '1',
    'native': {'llm': {'model': 'gpt-5'}},
    'started_at': '2026-08-15T01:02:03Z',
    'end': None,
    'interactive': False,
    'surface': 'ask',
    'turn_count': 1,
    'usage': {},
    'models': ['gpt-5'],
    **changes,
  }


def _message(
  message_type: str, step_id: int, index: int = 0, timestamp: str | None = None, **fields: Any
) -> dict[str, Any]:
  return {
    'type': message_type,
    'ts': timestamp,
    'source': {'step_id': step_id, 'index': index},
    **fields,
  }


class CaptureRenderer:
  capabilities = RendererCapabilities(True, True, False, False)

  def __init__(self):
    self.operations = []

  def start(self, configuration):
    del configuration

  def apply(self, operation):
    self.operations.append(operation)

  def close(self):
    pass


class CaptureSession:
  def __init__(self):
    self.records = []

  def consume(self, record):
    self.records.append(record)


class TestMessages:
  def test_maps_every_generalized_message_type_without_inventing_timestamps(self):
    adapter = RecordedAdapter(_client(FakeClient()))
    records = adapter.message_records(
      'trail',
      [
        _message('system_prompt', 0, content='system'),
        _message('notification', 1, content='background news'),
        _message(
          'user_input',
          1,
          content=[{'type': 'text', 'text': 'hello'}, {'type': 'image', 'url': 'x'}],
          isMeta=True,
          isSidechain=True,
        ),
        _message('llm_call', 2, model='gpt-5', usage={'input': 1}),
        _message('reasoning', 2, 1, content='think'),
        _message('assistant', 2, 2, content='working', terminal=False),
        _message(
          'tool_call', 2, 3, call_id='call', tool_name='repo__read', arguments={'path': 'x'}
        ),
        _message('tool_result', 3, call_id='call', content={'ok': True}, is_error=True),
        _message('assistant', 4, content='done', terminal=True),
        _message('error', 5, content='failed'),
        _message('harness_event', 6, raw={'type': 'progress', 'value': 2}),
      ],
    )

    assert [type(record).__name__ for record in records] == [
      'SystemPrompt',
      'Notice',
      'UserInput',
      'LLMCall',
      'Reasoning',
      'InterimAssistantText',
      'ToolCall',
      'ToolResult',
      'AssistantText',
      'Error',
      'HarnessEvent',
    ]
    assert all(record.timestamp is None for record in records)
    notice = records[1]
    assert isinstance(notice, Notice)
    assert notice.content == 'background news'
    user = records[2]
    assert isinstance(user, UserInput)
    assert user.content == 'hello'
    assert user.is_meta and user.is_sidechain
    harness_event = records[-1]
    assert isinstance(harness_event, HarnessEvent)
    assert harness_event.event == 'progress'

  @pytest.mark.parametrize(
    'message,match',
    [
      (_message('new_contract_type', 3), 'unknown message type'),
      (_message('tool_call', 3, call_id='', tool_name='read', arguments={}), 'call_id'),
      (_message('assistant', 3, content=1), 'assistant content'),
    ],
  )
  def test_contract_drift_and_malformed_known_records_fail_with_provenance(
    self, message: dict[str, Any], match: str
  ):
    adapter = RecordedAdapter(_client(FakeClient()))
    with pytest.raises(DisplayDataError, match=match) as caught:
      adapter.message_records('trail', [message])
    assert caught.value.source == RecordedSource('trail', 3)

  def test_paired_live_and_recorded_fixtures_normalize_and_present_equally(self):
    live_session = CaptureSession()
    observer = LiveDisplayObserver(
      cast(Any, live_session),
      run_id='run',
      now=lambda: datetime(2026, 8, 15, 1, 2, 3, tzinfo=UTC),
    )
    for event in (
      TurnStartedEvent('hello'),
      ReasoningEvent('think'),
      InterimAssistantTextEvent('working'),
      ToolCallEvent('call', 'repo__read', {'path': 'x'}),
      ToolResultEvent('call', 'repo__read', {'ok': True}),
      TurnCompletedEvent('done'),
    ):
      observer.on_event(event)

    recorded = RecordedAdapter(_client(FakeClient())).message_records(
      'trail',
      [
        _message('user_input', 0, content='hello'),
        _message('reasoning', 1, content='think'),
        _message('assistant', 2, content='working', terminal=False),
        _message('tool_call', 3, call_id='call', tool_name='repo__read', arguments={'path': 'x'}),
        _message('tool_result', 4, call_id='call', tool_name='repo__read', content={'ok': True}),
        _message('assistant', 5, content='done', terminal=True),
      ],
    )

    def normalize(records):
      return [
        replace(
          record,
          key=f'record:{sequence}',
          origin=Origin.LIVE,
          source=LiveSource('normalized', sequence),
          timestamp='2026-08-15T01:02:03+00:00',
        )
        for sequence, record in enumerate(records)
      ]

    normalized_live = normalize(live_session.records)
    normalized_recorded = normalize(recorded)
    assert normalized_recorded == normalized_live

    live_renderer = CaptureRenderer()
    with DisplaySession(preset('rewind-show'), live_renderer) as session:
      session.consume(normalized_live)
    recorded_renderer = CaptureRenderer()
    with DisplaySession(preset('rewind-show'), recorded_renderer) as session:
      session.consume(normalized_recorded)
    assert recorded_renderer.operations == live_renderer.operations


class TestCollection:
  @pytest.mark.parametrize('kind', [None, 'resume', 'trail', 'branch'])
  def test_fork_chain_honors_the_exact_step_and_index_bound(self, kind):
    fake = FakeClient()
    fake.headers['parent'] = _header('parent', extent=3)
    fake.headers['child'] = _header(
      'child',
      extent=1,
      forked_from={
        'trail_id': 'parent',
        'step_id': 1,
        'index': 1,
        **({'kind': kind} if kind is not None else {}),
      },
    )
    fake.messages['parent'] = [
      _message('user_input', 0, content='kept zero'),
      _message('assistant', 1, 0, content='kept one'),
      _message('assistant', 1, 1, content='kept two'),
      _message('assistant', 1, 2, content='cut by index'),
      _message('assistant', 2, content='cut by step'),
    ]
    fake.messages['child'] = [_message('user_input', 0, content='child')]

    records = RecordedAdapter(_client(fake)).conversation_records(fake.headers['child'])

    message_content = [
      record.content
      for record in records
      if isinstance(record, (UserInput, AssistantText, InterimAssistantText))
    ]
    assert message_content == ['kept zero', 'kept one', 'kept two', 'child']
    boundaries = [record for record in records if isinstance(record, SegmentBoundary)]
    assert len(boundaries) == 1
    assert boundaries[0].edge_kind == kind

  def test_a_fork_bound_past_the_parents_steps_is_malformed(self):
    fake = FakeClient()
    fake.headers['parent'] = _header('parent', extent=2)
    fake.headers['child'] = _header(
      'child', extent=1, forked_from={'trail_id': 'parent', 'step_id': 5}
    )

    with pytest.raises(
      DisplayDataError,
      match='malformed recorded trail child: fork bound step 5 lies past the 2 steps trail parent',
    ):
      RecordedAdapter(_client(fake)).conversation_records(fake.headers['child'])

  def test_tool_call_ids_are_scoped_across_collected_segments(self):
    fake = FakeClient()
    fake.headers['parent'] = _header('parent', extent=2)
    fake.headers['child'] = _header(
      'child', extent=2, forked_from={'trail_id': 'parent', 'step_id': 1}
    )
    fake.messages['parent'] = [
      _message('tool_call', 0, call_id='same', tool_name='read', arguments={}),
      _message('tool_result', 1, call_id='same', content='parent result'),
    ]
    fake.messages['child'] = [
      _message('tool_call', 0, call_id='same', tool_name='read', arguments={}),
      _message('tool_result', 1, call_id='same', content='child result'),
    ]
    adapter = RecordedAdapter(_client(fake))
    records = adapter.conversation_records(fake.headers['child'])
    renderer = RetainedRenderer()
    with DisplaySession(preset('rewind-show'), renderer) as session:
      session.consume(records)

    document = renderer.document()
    assert 'parent result' in document
    assert 'child result' in document


class TestStructures:
  def test_owner_and_native_header_fields_come_from_the_trail_format(self, monkeypatch):
    trail_format = replace(
      TEST_FORMAT,
      name='synthetic',
      owner=lambda header: f'owner:{header["id"]}',
      native_header_fields=lambda header: [('format field', header['native']['marker'])],
    )
    monkeypatch.setattr(backends, 'get_format', lambda name: trail_format)
    adapter = RecordedAdapter(_client(FakeClient()))
    header = _header('trail', harness='synthetic', native={'marker': 'value'})

    assert adapter.trail_list_row(header).owner == 'owner:trail'
    assert ('format field', 'value') in adapter.trail_metadata(header).fields

  def test_header_native_step_list_and_lineage_have_typed_records(self):
    fake = FakeClient()
    legacy_context = [{'title': 'recorded prompt', 'content': 'legacy text'}]
    fake.headers['root'] = _header(
      'root',
      native={'llm': {'model': 'gpt-5'}, 'step_counts_by_kind': {'end': 0, 'user': 1}},
      git={
        'repo': '/source/bro',
        'url': 'https://example.test/bro',
        'branch': 'feature',
        'base_sha': 'abc123',
      },
      legacy_launch_context=legacy_context,
    )
    fake.headers['child'] = _header('child', forked_from={'trail_id': 'root', 'step_id': 2})
    fake.children['root'] = [fake.headers['child']]
    adapter = RecordedAdapter(_client(fake))

    metadata = adapter.trail_metadata(fake.headers['root'])
    inline = adapter.native_step(
      'root', {'step_id': 0, 'kind': 'user_input', 'ts': None, 'body': 'hello'}
    )
    spilled = adapter.native_step(
      'root',
      {
        'step_id': 1,
        'kind': 'llm_call',
        'ts': None,
        'body': {'s3': 'key', 'url': 'https://example.test/body', 'size': 42},
      },
    )
    row = adapter.trail_list_row(fake.headers['root'])
    lineage = adapter.lineage_records('child')

    assert isinstance(metadata, TrailMetadata)
    assert ('step kinds', {'user': 1}) in metadata.fields
    assert ('repo', '/source/bro') in metadata.fields
    assert ('url', 'https://example.test/bro') in metadata.fields
    assert ('branch', 'feature') in metadata.fields
    assert ('base sha', 'abc123') in metadata.fields
    assert ('legacy launch context', legacy_context) in metadata.fields
    assert isinstance(inline, NativeStep) and isinstance(inline.body, InlineStepBody)
    assert isinstance(spilled.body, SpilledStepBody)
    assert spilled.body.size == 42
    assert isinstance(row, TrailListRow)
    assert [node.trail_id for node in lineage] == ['root', 'child']
    assert lineage[1].highlighted

  def test_claude_metadata_names_the_launch_command_under_either_key(self):
    adapter = RecordedAdapter(_client(FakeClient()))
    ride_header = _header(
      'ride', harness='claude', native={'llm': {}, 'ride_command': 'ride along ws'}
    )
    cw_header = _header('cw', harness='claude', native={'llm': {}, 'cw_command': 'cw ss ws'})

    assert ('ride', 'ride along ws') in adapter.trail_metadata(ride_header).fields
    assert ('cw', 'cw ss ws') in adapter.trail_metadata(cw_header).fields

  def test_a_bro_trail_names_the_launch_line_it_ran_under(self):
    adapter = RecordedAdapter(_client(FakeClient()))
    managed = _header('managed', native={'llm': {}, 'ride_command': 'ride solo dev go'})
    in_process = _header('in-process', native={'llm': {}})

    assert ('ride', 'ride solo dev go') in adapter.trail_metadata(managed).fields
    assert not any(name == 'ride' for name, _ in adapter.trail_metadata(in_process).fields)

  def test_structural_adapters_reject_invalid_segment_and_end_status(self):
    fake = FakeClient()
    fake.headers['parent'] = _header('parent', extent=1)
    fake.headers['child'] = _header(
      'child',
      native={'llm': {'model': 'gpt-5'}, 'segment': 3},
      forked_from={'trail_id': 'parent', 'step_id': 0},
    )
    adapter = RecordedAdapter(_client(fake))

    with pytest.raises(DisplayDataError, match='malformed recorded trail child: segment id'):
      adapter.conversation_records(fake.headers['child'])
    with pytest.raises(ValueError, match='trail end reason'):
      adapter.trail_list_row(_header('ended', end={'at': '2026-08-15T01:03:00Z'}))

  def test_native_step_never_fetches_a_spilled_body(self):
    fake = FakeClient()
    adapter = RecordedAdapter(_client(fake))
    record = adapter.native_step(
      'trail',
      {
        'step_id': 4,
        'kind': 'tool_result',
        'body': {'s3': 'key', 'url': 'https://example.test/body', 'size': 100},
      },
    )
    assert isinstance(record.body, SpilledStepBody)
