"""Probe the pinned Claude Code with scripted model replies and the session's real MCP and watch hooks."""

import contextlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from bro.claude.claude_argv import (
  STREAM_JSON_ARGS,
  permission_arguments,
  permission_settings,
  reach_arguments,
  watch_waiter_hooks,
)
from bro.claude.claude_config import _SESSION_SETTINGS_JSON
from bro.claude.interrupt import run_streaming
from bro.claude.live_claude_test_helper import Feed, bounded, terminal, watched_session
from bro.claude.mcp import http_mcp_config, start_session_mcp_server
from bro.claude.watch_turn import NO_REPLY_TOOL
from bro.registry import create_bro
from ride.workspace.metadata import Isolation

_PROMPT = 'begin-test-turn'
_GUIDED_PROMPT = 'check a normally gated tool'
_SILENT_LINE = 'probe-silent-watch-line'
_REPLY_LINE = 'probe-reply-watch-line'
_READY = 'READY-FOR-WATCHES'
_REPLY = 'SECOND-WATCH-REACHED'
_TIMEOUT_SECONDS = 45.0


def _stream_reply(body: dict, number: int, *, text: str = '', tool: str = '') -> bytes:
  block, delta = (
    (
      {'type': 'tool_use', 'id': f'toolu_probe_{number}', 'name': tool, 'input': {}},
      {'type': 'input_json_delta', 'partial_json': '{}'},
    )
    if tool
    else ({'type': 'text', 'text': ''}, {'type': 'text_delta', 'text': text})
  )
  usage = {'input_tokens': 25, 'output_tokens': 1}
  events = [
    {
      'type': 'message_start',
      'message': {
        'id': f'msg_probe_{number}',
        'type': 'message',
        'role': 'assistant',
        'content': [],
        'model': body['model'],
        'stop_reason': None,
        'stop_sequence': None,
        'usage': usage,
      },
    },
    {'type': 'content_block_start', 'index': 0, 'content_block': block},
    {'type': 'content_block_delta', 'index': 0, 'delta': delta},
    {'type': 'content_block_stop', 'index': 0},
    {
      'type': 'message_delta',
      'delta': {'stop_reason': 'tool_use' if tool else 'end_turn'},
      'usage': usage,
    },
    {'type': 'message_stop'},
  ]
  return ''.join(
    f'event: {event["type"]}\ndata: {json.dumps(event)}\n\n' for event in events
  ).encode()


@pytest.mark.parametrize('mode', ['print', 'tui', 'guided'])
def test_a_watch_turn_ends_silently_and_the_next_watch_wakes_the_session(
  claude: Path, tmp_path: Path, mode: str
) -> None:
  config = tmp_path / 'config'
  config.mkdir()
  (config / '.claude.json').write_text(
    json.dumps(
      {
        'hasCompletedOnboarding': True,
        'projects': {str(tmp_path): {'hasTrustDialogAccepted': True}},
      }
    )
  )
  (config / 'settings.json').write_text(json.dumps(_SESSION_SETTINGS_JSON))
  requests: list[list[dict]] = []

  class Provider(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
      if self.path.partition('?')[0] != '/v1/messages':
        self.send_error(404)
        return
      body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
      available_tools = {entry['name'] for entry in body.get('tools', [])}
      if available_tools:
        requests.append(body['messages'])
        payload = self.turn_reply(body, available_tools)
      else:
        # Claude also asks for a session title, outside the conversation.
        payload = _stream_reply(body, 0, text='watch probe')
      self.send_response(200)
      self.send_header('Content-Type', 'text/event-stream')
      self.send_header('Content-Length', str(len(payload)))
      self.end_headers()
      self.wfile.write(payload)

    def turn_reply(self, body: dict, available_tools: set[str]) -> bytes:
      number = len(requests)
      if number == 1:
        return _stream_reply(body, number)
      if number == 2:
        return _stream_reply(body, number, text=_READY)
      if number == 3:
        # The first waiter has already exited to deliver this batch; the
        # second batch requires a new waiter after this turn.
        feed.say(_REPLY_LINE)
        if NO_REPLY_TOOL in available_tools:
          return _stream_reply(body, number, tool=NO_REPLY_TOOL)
        return _stream_reply(
          body, number, text=f'no silent turn tool among {sorted(available_tools)}'
        )
      if number == 5 and _GUIDED_PROMPT in json.dumps(body['messages']):
        return _stream_reply(body, number, tool='mcp__bro__banner')
      if _REPLY_LINE in json.dumps(body['messages'][-1]['content']):
        return _stream_reply(body, number, text=_REPLY)
      return _stream_reply(body, number, text='unexpected model call')

  with (
    ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider,
    watched_session(tmp_path / 'session') as (store, waiters),
    contextlib.ExitStack() as stack,
  ):
    feed = Feed(store, tmp_path / 'lines')
    thread = threading.Thread(target=provider.serve_forever)
    thread.start()
    stack.callback(thread.join)
    stack.callback(provider.shutdown)
    hold = 'guided' if mode == 'guided' else 'attended'
    isolation = Isolation.BOXED
    environment = {
      **os.environ,
      'ANTHROPIC_AUTH_TOKEN': 'probe',
      'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{provider.server_port}',
      'BRO_HOLD': hold,
      'CLAUDE_CONFIG_DIR': str(config),
    }
    server = start_session_mcp_server('persona:bro', tmp_path, environment)
    stack.callback(server.stop)
    server.wait_healthy()
    launch = [
      str(claude),
      '--model',
      'haiku',
      *permission_arguments(hold, isolation),
      *reach_arguments(create_bro('bro').reach()),
      '--mcp-config',
      http_mcp_config(['bro'], port=server.endpoint.port, token=server.endpoint.token),
      '--settings',
      json.dumps({'hooks': watch_waiter_hooks(), **permission_settings(isolation)}),
    ]
    if mode == 'print':

      def on_result(reply: str) -> None:
        if reply == _READY:
          feed.say(_SILENT_LINE)
        elif reply == _REPLY:
          feed.stop()

      with contextlib.chdir(tmp_path), bounded(_TIMEOUT_SECONDS):
        run = run_streaming(
          [*launch, *STREAM_JSON_ARGS],
          environment,
          _PROMPT,
          store=store,
          waiters=waiters,
          on_result=on_result,
        )
      assert run.code == 0 and not run.stopped, run
      assert run.results == (_READY, '', _REPLY)
    else:
      with terminal([*launch, _PROMPT], environment, tmp_path) as tui:
        tui.await_drawn(_READY, timeout=_TIMEOUT_SECONDS)
        feed.say(_SILENT_LINE)
        tui.await_drawn(_REPLY, timeout=_TIMEOUT_SECONDS)
        if mode == 'guided':
          tui.type_line(_GUIDED_PROMPT)
          tui.await_drawn('Do you want to proceed?', timeout=_TIMEOUT_SECONDS)
      feed.stop()

  # An ordinary empty reply is retried; the silent wake makes just one request.
  initial, retry, silent_wake, next_wake, *later = requests
  if mode == 'guided':
    [guided_request] = later
    assert _GUIDED_PROMPT in json.dumps(guided_request)
  else:
    assert later == []
  assert _PROMPT in json.dumps(initial)
  assert 'previous response had no visible output' in json.dumps(retry)
  assert _SILENT_LINE in json.dumps(silent_wake) and NO_REPLY_TOOL in json.dumps(silent_wake)
  assert _REPLY_LINE in json.dumps(next_wake)

  [transcript] = (config / 'projects').rglob('*.jsonl')
  messages = [
    record['message']['content']
    for line in transcript.read_text().splitlines()
    if (record := json.loads(line))['type'] in ('user', 'assistant')
  ]
  start = next(index for index, content in enumerate(messages) if _SILENT_LINE in str(content))
  end = next(index for index, content in enumerate(messages) if _REPLY_LINE in str(content))
  [tool_use, tool_result] = messages[start + 1 : end]
  assert [block['type'] for block in tool_use] == ['tool_use']
  assert tool_use[0]['name'] == NO_REPLY_TOOL
  assert tool_result[0]['tool_use_id'] == tool_use[0]['id']
  assert not tool_result[0].get('is_error')
