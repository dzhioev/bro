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
  DisplayDataError,
  DisplaySession,
  HarnessEvent,
  LiveDisplayObserver,
  LiveSource,
  Notice,
  Origin,
  RecordedSource,
  RendererCapabilities,
  UserInput,
  preset,
)
from bro.trails.display.recorded import MessageAdapter


def _message(
  message_type: str, step_id: int, index: int = 0, timestamp: str | None = None, **fields: Any
) -> dict[str, Any]:
  return {
    'type': message_type,
    'ts': timestamp,
    'source': {'step': step_id, 'index': index},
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
    adapter = MessageAdapter()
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
    adapter = MessageAdapter()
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

    recorded = MessageAdapter().message_records(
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

  def test_distinguishes_multiple_messages_at_the_same_wire_position(self):
    records = MessageAdapter().message_records(
      'trail',
      [
        _message('reasoning', 3, 2, content='first summary'),
        _message('reasoning', 3, 2, content='second summary'),
      ],
    )
    assert records[0].source == records[1].source
    assert records[0].key != records[1].key
