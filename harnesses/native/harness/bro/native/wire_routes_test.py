import asyncio
import json
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest

from bro.base import credentials
from bro.llm import retry as llm_retry
from bro.llm.llm import LLMStopped
from bro.llm.mcp import FunctionTool, InProcessMCPServer, ToolRegistry
from bro.llm.wire import Leg, SystemPrompt, Text, UserMessage, Wire
from bro.native import loop as native_loop
from bro.native.echo_declaration import Recipe as EchoSpec
from bro.native.fork import fork, latest_fork_point
from bro.native.launch.resume import resume
from bro.native.recording_test_helper import record_run, recorded_steps
from bro.native.run_log import read
from bro.native.runner import Runner
from bro.native.silent_turn_test_helper import JOB_TOOL, ReleaseWhenIdle, ShellBro, job_arguments
from bro.native.wire_fixtures_test_helper import call, message, response
from bro.openai.declaration import Recipe as ResponsesSpec
from bro.registry import create_bro
from bro.trails import rewind
from bro.trails.display import AssistantText, UserInput
from bro.trails.local import LocalStore
from bro.trails.network import NetworkStore
from bro.trails.server.loopback_test_helper import serve_store
from bro.wire_chat.decode import counts, decode


@pytest.fixture
def replies():
  return []


@pytest.fixture
def server(monkeypatch, replies):
  requests: list[dict] = []

  class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
      assert self.path == '/v1/responses'
      request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
      requests.append(request)
      raw = (
        replies.pop(0) if replies else response(message('reply'), id=f'response_{len(requests)}')
      )
      payload = json.dumps(raw).encode()
      self.send_response(200)
      self.send_header('Content-Type', 'application/json')
      self.send_header('Content-Length', str(len(payload)))
      self.end_headers()
      self.wfile.write(payload)

    def log_message(self, format: str, *args):
      pass

  with ExitStack() as resources:
    server = resources.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Handler))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    resources.callback(thread.join)
    resources.callback(server.shutdown)
    monkeypatch.setenv('OPENAI_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
    monkeypatch.setattr(credentials, 'get_json', lambda kind: {'api_key': 'fixture-key'})
    yield requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'recipe', [EchoSpec(model='echo'), ResponsesSpec(model='gpt-6.1-sol')], ids=['echo', 'responses']
)
async def test_run_record_resume_and_fork(recipe, server, monkeypatch, tmp_path, capsys):
  store = LocalStore(tmp_path)
  runner = Runner(create_bro('bro'), recipe, run_log=tmp_path / 'root.jsonl')
  assert await runner.run('reply', surface='test') == 'reply'
  runner_trail_id = record_run(store, runner)
  header = store.get_trail(runner_trail_id)
  assert runner.run_log is not None
  point = latest_fork_point(read(runner.run_log))
  calls = [step for step in recorded_steps(store, runner_trail_id) if step['kind'] == 'llm_call']
  assert [step['wire'] for step in calls] == [recipe.WIRE]
  assert any(
    event['type'] == 'assistant'
    for event in store.collect_messages(runner_trail_id, extent=header['extent'])
  )

  resumed_log = tmp_path / 'resumed.jsonl'
  resumed = resume(
    'bro', str(runner.run_log), recipe=recipe, hold='unattended', run_log=resumed_log
  )
  assert [
    entry.content for entry in resumed.history if isinstance(entry, (UserInput, AssistantText))
  ] == ['reply', 'reply']
  assert resumed.runner.run_log == resumed_log
  with resumed.runner:
    assert await resumed.runner.send('reply', surface='test') == 'reply'
  resumed_runner_trail_id = record_run(store, resumed.runner)
  child = store.get_trail(resumed_runner_trail_id)
  edge = child.get('forked_from')
  assert edge is not None
  assert edge['trail_id'] == runner_trail_id
  capsys.readouterr()
  with serve_store(store) as url:
    for open_reader in (lambda: store, lambda: NetworkStore(url, 'read')):
      monkeypatch.setattr(rewind, 'default_store', open_reader)
      assert rewind.main(['rewind', 'list', '--forked-from', runner_trail_id]) == 0
      assert resumed_runner_trail_id in capsys.readouterr().out
      assert rewind.main(['rewind', 'show', '--chain', resumed_runner_trail_id]) == 0
      shown = capsys.readouterr().out
      assert shown.count('  reply\n') == 4
      assert rewind.main(['rewind', 'tree', resumed_runner_trail_id]) == 0
      tree = capsys.readouterr().out
      assert tree.index(runner_trail_id) < tree.index(resumed_runner_trail_id)
      assert (
        rewind.main(
          [
            'rewind',
            'search',
            '--chain',
            '--type',
            'user_input,assistant',
            'reply',
            resumed_runner_trail_id,
          ]
        )
        == 0
      )
      hits = capsys.readouterr().out.splitlines()
      assert [line.partition(':')[0] for line in hits] == [
        runner_trail_id,
        runner_trail_id,
        resumed_runner_trail_id,
        resumed_runner_trail_id,
      ]
  if server:
    assert server[-1]['previous_response_id'] == calls[-1]['response_id']
    assert server[-1]['input'] == [{'role': 'user', 'content': 'reply'}]

  assert runner.run_log is not None
  restored = fork(
    runner.run_log,
    point,
    system_prompt='different prompt',
    hold='unattended',
    surface='test',
    run_log=tmp_path / 'forked.jsonl',
  )
  assert restored.run_log == tmp_path / 'forked.jsonl'
  with restored:
    assert await restored.send('reply', surface='test') == 'reply'
  if server:
    assert 'previous_response_id' not in server[-1]
    assert server[-1]['input'][0] == {'role': 'system', 'content': 'different prompt'}
    assert any(item.get('role') == 'assistant' for item in server[-1]['input'])

  if calls[-1].get('response_id') is not None:
    values = [json.loads(line) for line in runner.run_log.read_text().splitlines()]
    for value in values:
      value.pop('wire', None)
    runner.run_log.write_text(''.join(json.dumps(value) + '\n' for value in values))
    for prompt in (None, 'legacy replay'):
      continuation = fork(
        runner.run_log, point, system_prompt=prompt, hold='unattended', record=False, surface='test'
      )
      with continuation:
        assert await continuation.send('reply', surface='test') == 'reply'
      assert ('previous_response_id' in server[-1]) == (prompt is None)


@pytest.mark.asyncio
async def test_stopped_run_records_failure_usage_and_resumes_before_refused_call(
  server, replies, monkeypatch, tmp_path
):
  stopped = response(message('partial'), id='refused')
  stopped.update(
    status='incomplete',
    incomplete_details={'reason': 'max_output_tokens'},
    usage={'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12},
  )
  replies.append(stopped)
  store = LocalStore(tmp_path)
  runner = Runner(create_bro('bro'), ResponsesSpec(model='gpt-6.1-sol'))
  with pytest.raises(LLMStopped, match='max_output_tokens'):
    await runner.run('original', surface='test')
  runner_trail_id = record_run(store, runner)
  header = store.get_trail(runner_trail_id)
  end = header['end']
  assert end is not None and 'reason' in end and end['reason'] == 'error'
  assert 'max_output_tokens' in end.get('detail', '')
  calls = [step for step in recorded_steps(store, runner_trail_id) if step['kind'] == 'llm_call']
  assert calls[0]['stopped'] == 'truncated'
  assert (header['index'] or {})['usage']
  projected = store.collect_messages(runner_trail_id, extent=header['extent'])
  assert (
    next(event for event in projected if event['type'] == 'llm_call').get('stop') == 'truncated'
  )
  resumed = resume(
    'bro',
    str(runner.run_log),
    recipe=ResponsesSpec(model='gpt-6.1-sol'),
    hold='unattended',
  )
  with resumed.runner:
    assert await resumed.runner.send('continue', surface='test') == 'reply'
  assert 'previous_response_id' not in server[-1]
  assert not any(item.get('role') == 'assistant' for item in server[-1]['input'])
  assert [item['content'] for item in server[-1]['input'] if item.get('role') == 'user'] == [
    'original',
    'continue',
  ]


@pytest.mark.asyncio
@pytest.mark.parametrize('refusals, expected_wait', [(3, 70), (100, 610)])
async def test_run_capacity_attempts_are_all_recorded_and_counted(
  refusals, expected_wait, monkeypatch, tmp_path
):
  waits = []
  requests = []
  wire = MagicMock(spec=Wire)

  async def pause(seconds):
    waits.append(seconds)

  async def exchange(inputs, tools, request_timeout):
    requests.append(list(inputs))
    stopped = len(requests) <= refusals
    raw = {
      'model': 'gpt-6.1-sol',
      'choices': [
        {
          'finish_reason': 'insufficient_system_resource' if stopped else 'stop',
          'message': {'content': 'partial' if stopped else 'reply'},
        }
      ],
      'usage': {'prompt_tokens': 10, 'completion_tokens': 2},
    }
    items = []
    for item in inputs:
      assert isinstance(item, (SystemPrompt, UserMessage))
      if isinstance(item, SystemPrompt):
        text = item.text
      else:
        assert len(item.content) == 1 and isinstance(item.content[0], Text)
        text = item.content[0].text
      items.append(
        {
          'role': 'system' if isinstance(item, SystemPrompt) else 'user',
          'content': text,
        }
      )
    decoded = decode(raw)
    return Leg.from_decoded(
      {'request': {'messages': items, 'tools': []}, 'response': raw},
      {},
      'chat',
      decoded,
      counts(decoded.usage),
    )

  wire.exchange = exchange
  monkeypatch.setattr(llm_retry, 'asyncio_sleep', pause)
  store = LocalStore(tmp_path)
  monkeypatch.setattr(
    native_loop,
    'create',
    lambda spec, wake_queue, **kwargs: native_loop.Loop(wire, wake_queue, **kwargs),
  )
  runner = Runner(create_bro('bro'), EchoSpec(model='echo'))
  if refusals == 3:
    assert await runner.run('original', surface='test') == 'reply'
  else:
    with pytest.raises(LLMStopped, match='insufficient_system_resource'):
      await runner.run('original', surface='test')
  runner_trail_id = record_run(store, runner)
  header = store.get_trail(runner_trail_id)
  calls = [step for step in recorded_steps(store, runner_trail_id) if step['kind'] == 'llm_call']
  assert [step.get('stopped') for step in calls] == (
    ['capacity'] * 3 + [None] if refusals == 3 else ['capacity'] * 7
  )
  assert {step['call_index'] for step in calls} == {1}
  assert {step['turn_index'] for step in calls} == {0}
  assert all(step['body']['request'] == calls[0]['body']['request'] for step in calls)
  assert all(request == requests[0] for request in requests)
  assert sum(waits) == expected_wait
  assert (header['index'] or {})['usage']['gpt-6.1-sol']['completion_tokens'] == len(calls) * 2
  end = header['end']
  assert (
    end is not None and 'reason' in end and end['reason'] == ('ok' if refusals == 3 else 'error')
  )


@pytest.mark.asyncio
async def test_interrupt_received_calls_records_answers_and_continues_the_same_chain(
  server, replies, monkeypatch, tmp_path
):
  entered = asyncio.Event()

  async def ping() -> str:
    entered.set()
    await asyncio.Future()
    raise AssertionError('unreachable')

  original_create = native_loop.create

  def create(*args, **kwargs):
    loop = original_create(*args, **kwargs)
    loop.tools = ToolRegistry(
      [InProcessMCPServer('svc', [FunctionTool(ping, description='blocks')])]
    )
    return loop

  monkeypatch.setattr(native_loop, 'create', create)
  replies.append(response(call('{}'), id='with-calls'))
  store = LocalStore(tmp_path)
  runner = Runner(create_bro('bro'), ResponsesSpec(model='gpt-6.1-sol'))
  with runner:
    turn = asyncio.create_task(runner.send('original', surface='test'))
    await entered.wait()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
      await turn
    assert await runner.send('continue', surface='test') == 'reply'
  runner_trail_id = record_run(store, runner)
  result = next(
    step for step in recorded_steps(store, runner_trail_id) if step['kind'] == 'tool_result'
  )
  assert result['body'] == native_loop.INTERRUPTED_TOOL_OUTPUT
  assert result['is_error'] is True
  assert server[-1]['previous_response_id'] == 'with-calls'
  assert server[-1]['input'] == [
    {
      'type': 'function_call_output',
      'call_id': 'call_1',
      'output': native_loop.INTERRUPTED_TOOL_OUTPUT,
    },
    {'role': 'user', 'content': 'continue'},
  ]


@pytest.mark.asyncio
async def test_silent_turn_end_waits_on_the_background_job_and_wakes_on_its_exit(
  server, replies, monkeypatch, tmp_path
):
  release = tmp_path / 'release'
  replies.extend(
    [
      response(call(job_arguments(release), name=JOB_TOOL), id='started'),
      response({**message(''), 'phase': 'final_answer'}, id='silent'),
      response(message('done'), id='woken'),
    ]
  )
  store = LocalStore(tmp_path / 'trails')
  runner = Runner(ShellBro(), ResponsesSpec(model='gpt-6.1-sol'))
  async with asyncio.timeout(60):
    assert await runner.run('go', observer=ReleaseWhenIdle(release), surface='test') == 'done'
  assert server[2]['previous_response_id'] == 'silent'
  [notification] = server[2]['input']
  assert notification['role'] == 'user'
  assert 'job-1' in notification['content'] and 'exited (code 0)' in notification['content']
  runner_trail_id = record_run(store, runner)
  header = store.get_trail(runner_trail_id)
  assert not any(
    'stopped' in step
    for step in recorded_steps(store, runner_trail_id)
    if step['kind'] == 'llm_call'
  )
  end = header['end']
  assert end is not None and 'reason' in end and end['reason'] == 'ok'


@pytest.mark.asyncio
async def test_summon_source_names_its_run_log_step_and_recorded_call(
  server, replies, monkeypatch, tmp_path
):
  from bro.authority_view_test_helper import publish
  from bro.llm import wires
  from bro.native.run_log import Reader

  publish(monkeypatch, ['bro'])
  monkeypatch.setattr('bro.bro.channel_intended', lambda: True)
  observed = []

  def summon(target, prompt, **options):
    observed.append((target, prompt, options, runner.current_tool_step_id))
    return 'child'

  monkeypatch.setattr('bro.summon.summon_detached', summon)
  replies.append(
    response(
      message('delegating'),
      call('{"target":"bro","prompt":"inspect"}', name='bro__summon'),
      id='summoning',
    )
  )
  runner = Runner(create_bro('bro'), ResponsesSpec(model='gpt-6.1-sol'))
  assert await runner.run('delegate', surface='test') == 'reply'
  [(target, prompt, options, source)] = observed
  assert (target, prompt) == ('bro', 'inspect')
  assert source is not None
  assert options['step'] == source['step'] and options['call_id'] == source['call_id']
  assert runner.current_tool_step_id is None
  assert runner.run_log is not None
  entries = Reader(runner.run_log).read(max_entries=100, max_bytes=1000000)
  step = next(entry for entry in entries if entry.step_number == source['step'])
  assert step.value['kind'] == 'llm_call'
  store = LocalStore(tmp_path / 'store')
  identifier = record_run(store, runner)
  row = store.get_row(identifier, source['step'])
  assert row['record'] == step.line
  exchange = json.loads(row['record'])
  decoded = wires.decode(exchange['wire'], exchange['body']['response'])
  summoned = next(part for part in decoded.calls if part.call_id == source['call_id'])
  assert summoned.name == 'bro__summon'
  assert summoned.arguments == {'target': 'bro', 'prompt': 'inspect'}
