import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from bro.deepseek.declaration import Recipe as ChatRecipe
from bro.llm.tracker import RunFork
from bro.monitor import workspace_session_dir
from bro.native.echo_declaration import Recipe as EchoRecipe
from bro.native.harness import BRO
from bro.native.run_log import RUNS, continuable, read
from bro.native.run_log_test_helper import conversation_log, echo_call, history_trail
from bro.openai.declaration import Recipe as OpenAIRecipe
from bro.trails.history import HistoryRow, HistoryTrail
from bro.trails.model import Edge
from bro.trails.record.recording_map import RecordingMap
from bro.trails.record.restoring import restore_records
from bro.wire_chat.fixtures_test_helper import call as chat_call, response as chat_response
from ride.workspace.metadata import Isolation, WorkspaceMetadata
from ride.workspace.model import UnboxedWorkspace

ECHO = EchoRecipe(model='echo')
OPENAI = OpenAIRecipe(model='gpt-6.1-sol')
CHAT = ChatRecipe(model='deepseek-v4-pro')


@pytest.fixture
def exchange(tmp_path):
  writer = conversation_log(tmp_path / 'source.jsonl')
  writer.step('user_input', 'a café')
  echo_call(writer)
  writer.end('ok')
  return history_trail(writer.path, 'original')


def _replace_row(segment: HistoryTrail, index: int, **fields) -> HistoryTrail:
  row = segment.rows[index]
  value = json.loads(row.record)
  new_row = HistoryRow(index, json.dumps({**value, **fields}))
  return replace(segment, rows=(*segment.rows[:index], new_row, *segment.rows[index + 1 :]))


@pytest.mark.parametrize('field', ['version', 'bro', 'recipe', 'hold'])
def test_restore_needs_the_recorded_run_fields(exchange, field):
  del exchange.header['run'][field]
  assert BRO.history_refusal((exchange,)) == f'trail original: header has no run.{field}'


@pytest.mark.parametrize('format_name,version', [('claude', 2), ('bro', 1)])
def test_restore_needs_the_native_record_format(exchange, format_name, version):
  exchange.header['record'].update(format=format_name, version=version)
  assert BRO.history_refusal((exchange,)) == (
    f'trail original: cannot restore record {format_name!r} version {version}'
  )


def test_restore_refuses_line_feeds_even_in_valid_json(exchange):
  first, row, last = exchange.rows
  exchange = replace(exchange, rows=(first, replace(row, record=row.record + '\n'), last))
  assert BRO.history_refusal((exchange,)) == 'trail original: step 1: record holds a line feed'


def test_restore_validates_the_run_log_sequence(exchange):
  exchange = _replace_row(exchange, 0, kind='user_input')
  assert BRO.history_refusal((exchange,)) == (
    'trail original: step 0: step 0 must be system_prompt with turn_index 0'
  )


def test_restore_demands_a_tool_list_attached_by_the_header(exchange):
  exchange.header['tools'] = []
  refusal = BRO.history_refusal((exchange,))
  assert refusal is not None
  assert refusal.startswith(
    'trail original: step 2: llm_call names a tool list the trail does not attach'
  )


def test_restore_preserves_rows_and_only_the_tool_lists_used_within_the_bound(tmp_path, exchange):
  parent_path = tmp_path / 'parent.jsonl'
  parent = conversation_log(parent_path)
  parent.step('user_input', 'first request')
  echo_call(parent)
  echo_call(parent)
  parent.step(
    'llm_call',
    {'request': {'tools': [{'name': 'later'}]}, 'response': {'model': 'echo', 'text': 'later'}},
    wire='echo',
  )
  origin = history_trail(parent_path, 'original-id-from-an-older-store')
  origin = replace(origin, rows=origin.rows[:4])
  edge: Edge = {'trail_id': origin.header['id'], 'step': 3, 'kind': 'resume'}
  exchange.header['forked_from'] = edge
  history = (origin, exchange)
  assert BRO.history_refusal(history, ECHO) is None

  workspace = UnboxedWorkspace('test-restore', WorkspaceMetadata(Isolation.UNBOXED))
  older, newer = records = BRO.restored_records(workspace, history)
  directory = tmp_path / 'restored'
  assert not directory.exists()
  restore_records(directory, records)
  session = workspace_session_dir(directory)
  assert continuable(session / RUNS) == directory / newer.path
  assert older.path.parent == newer.path.parent == workspace_session_dir(Path()) / RUNS
  assert older.path.name < newer.path.name
  for index, (record, segment) in enumerate(zip(records, history, strict=True)):
    log = read(directory / record.path)
    assert log.opened['restored'] is True
    assert log.opened['at'] == segment.header['started_at']
    assert all(
      log.opened[name] == segment.header['run'].get(name) for name in ('bro', 'recipe', 'hold')
    )
    assert [entry.line for entry in log.entries if entry.step_number is not None] == [
      row.record for row in segment.rows
    ]
    first_call = next(i for i, entry in enumerate(log.entries) if entry.value['kind'] == 'llm_call')
    [tools] = [entry.value for entry in log.entries if entry.value['kind'] == 'tools']
    assert log.entries[first_call - 1].value == tools
    assert tools['at'] == log.entries[first_call].value['at']
    assert tools['tools'] == []
    assert log.entries[-1].value['kind'] != 'end'
    assert log.opened.get('forked_from') == (
      None if index == 0 else {'run': older.path.stem, 'step': edge['step']}
    )
  mapping = RecordingMap.load(session)
  for index, (record, segment) in enumerate(zip(records, history, strict=True)):
    [entry] = mapping.records[record.path.stem]
    assert entry.to_wire() == {
      'id': segment.header['id'],
      'restored': True,
      'ended': True,
      'spans': [[0, len(segment.rows)]],
      'forked_from': None
      if index == 0
      else {'trail_id': edge['trail_id'], 'step_id': edge['step'], 'kind': edge['kind']},
    }


@pytest.mark.parametrize(
  'call_id,message',
  [(None, 'no call id'), ('other', "no open call 'other'"), ('lookup', "no open call 'lookup'")],
)
def test_preflight_rejects_a_result_that_does_not_close_one_open_call(tmp_path, call_id, message):
  writer = conversation_log(tmp_path / 'log.jsonl', recipe=OPENAI)
  writer.step('user_input', 'look it up')
  echo_call(writer, calls=['lookup'])
  writer.step('tool_result', 'valid', call_id='lookup')
  writer.step('tool_result', 'bad', **({} if call_id is None else {'call_id': call_id}))
  segment = history_trail(writer.path, 'original')
  # The first result closes the call in every case, so the malformed tail is in the prefix.
  assert BRO.history_refusal((segment,)) is None
  assert (
    BRO.history_refusal((segment,), OPENAI) == f'trail original: step 4: tool_result has {message}'
  )


def _chat_call(writer, call_id: str, *, stopped: bool = False) -> int:
  return writer.step(
    'llm_call',
    {
      'request': {'tools': []},
      'response': chat_response(calls=[chat_call(call_id=call_id)], stop='tool_calls'),
    },
    wire=CHAT.WIRE,
    **({'stopped': 'failed'} if stopped else {}),
  )


@pytest.mark.parametrize('intervening', [None, 'user_input', 'notification'])
def test_preflight_pairs_calls_across_the_trail_boundary(tmp_path, intervening):
  parent = conversation_log(tmp_path / 'parent.jsonl', recipe=CHAT)
  parent.step('user_input', 'look it up')
  bound = _chat_call(parent, 'lookup')
  origin = history_trail(parent.path, 'original')
  child = conversation_log(
    tmp_path / 'child.jsonl', recipe=CHAT, parent=RunFork(parent.path.stem, bound)
  )
  edge: Edge = {'trail_id': origin.header['id'], 'step': bound, 'kind': 'resume'}
  assert BRO.history_refusal((origin, history_trail(child.path, 'later', edge=edge)), CHAT) == (
    f"trail original: step {bound}: tool call 'lookup' has no result"
  )
  if intervening is not None:
    child.step(intervening, 'replayed before the result')
  child.step('tool_result', 'found', call_id='lookup')
  child.step('user_input', 'continue')
  refusal = BRO.history_refusal((origin, history_trail(child.path, 'later', edge=edge)), CHAT)
  assert refusal == (
    None
    if intervening is None
    else f"trail later: step 1: {intervening} precedes the result of tool call 'lookup'"
  )


@pytest.mark.parametrize('stopped', [False, True])
def test_preflight_refuses_to_replay_a_chat_tool_call_without_an_id(tmp_path, stopped):
  writer = conversation_log(tmp_path / 'log.jsonl', recipe=CHAT)
  writer.step('user_input', 'look it up')
  number = _chat_call(writer, '', stopped=stopped)
  writer.step('user_input', 'next')
  refusal = BRO.history_refusal((history_trail(writer.path, 'original'),), CHAT)
  assert refusal == (
    None if stopped else f'trail original: step {number}: unusable recorded Chat response'
  )


def test_preflight_ignores_stopped_calls_when_pairing(tmp_path):
  writer = conversation_log(tmp_path / 'log.jsonl', recipe=OPENAI)
  writer.step('user_input', 'look it up')
  echo_call(writer, calls=['stopped'], stopped=True)
  echo_call(writer, calls=['accepted'])
  writer.step('tool_result', 'found', call_id='accepted')
  assert BRO.history_refusal((history_trail(writer.path, 'original'),), OPENAI) is None


def test_preflight_excludes_a_foreign_wire_after_the_selected_fork_point(exchange, tmp_path):
  writer = conversation_log(tmp_path / 'log.jsonl')
  writer.step('user_input', 'first')
  echo_call(writer)
  echo_call(writer, calls=['pending'])
  segment = history_trail(writer.path, 'later')
  assert BRO.history_refusal((segment,), ECHO) is None
  assert BRO.history_refusal((exchange,), OPENAI) == (
    "trail original: step 2: cannot fork wire 'echo' with target wire 'responses'; "
    "select a recipe on recorded wire 'echo'"
  )


def test_preflight_refuses_a_chain_without_any_replay_step(tmp_path):
  writer = conversation_log(tmp_path / 'parent.jsonl')
  origin = history_trail(writer.path, 'original')
  assert 'trail original: no step to resume from' == BRO.history_refusal((origin,), ECHO)
  child = conversation_log(tmp_path / 'child.jsonl', parent=RunFork(writer.path.stem, 0))
  segment = history_trail(
    child.path, 'later', edge={'trail_id': 'original', 'step': 0, 'kind': 'resume'}
  )
  assert BRO.history_refusal((origin, segment), ECHO) == (
    'trail later: step 0: the history has no step to replay'
  )


def test_preflight_rehearses_wire_restore_with_no_sdk_or_credentials(tmp_path, monkeypatch):
  writer = conversation_log(tmp_path / 'log.jsonl', recipe=OPENAI)
  writer.step('user_input', 'look it up')
  echo_call(writer, calls=['lookup'])
  writer.step('tool_result', 'found', call_id='lookup')
  sdk = Mock(side_effect=AssertionError('preflight initialized a provider client'))
  monkeypatch.setattr('bro.wire_responses.client.AsyncOpenAI', sdk)
  segment = history_trail(writer.path, 'original')
  assert BRO.history_refusal((segment,), OPENAI) is None
  # The decoder reads an absent output as empty; the replay encoder needs the actual list.
  broken = _replace_row(segment, 2, body={'response': {'id': 'response'}})
  broken = replace(broken, rows=broken.rows[:3])
  assert BRO.history_refusal((broken,), OPENAI) == "trail original: step 2: 'output'"
  sdk.assert_not_called()
