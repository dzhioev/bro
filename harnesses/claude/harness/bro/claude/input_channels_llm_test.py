"""Live probe of the model-input channels the pinned Claude Code records.

A claude trail has no model-input source beyond Claude Code's transcript, so the
probe runs ride-shaped print sessions through the recorder and holds one
representative of every input channel against the pinned release.
"""

import contextlib
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from bro.claude.claude_argv import STREAM_JSON_ARGS, watch_waiter_hooks
from bro.claude.claude_config import _SESSION_SETTINGS_JSON
from bro.claude.interrupt import run_streaming
from bro.claude.live_claude_test_helper import (
  REQUIRES_CLAUDE_CREDENTIAL,
  Feed,
  bounded,
  claude_token,
  watched_session,
)
from bro.claude.system_prompt import session_append_prompt
from bro.claude.trail_recorder import Recorder
from bro.trails import reading
from bro.trails.local import LocalStore
from bro.trails.model import Header
from bro.trails.record.recording_map import RecordingMap
from bro.trails.record.session import ManagedSession

pytestmark = REQUIRES_CLAUDE_CREDENTIAL

_SESSION_TIMEOUT_SECONDS = 300.0
_MCP_DESCRIPTION = 'Return the supplied model-input probe value unchanged.'
_MCP_RESULT = 'model-input-tool-result'
_HOOK_CONTEXT = 'model-input-hook-context'
_CLAUDE_INSTRUCTIONS = 'model-input-claude-instructions'
_AGENTS_INSTRUCTIONS = 'model-input-agents-instructions'
_USER_INPUT = (
  'Call mcp__fixture__echo with value model-input-tool-result, then reply exactly MODEL-INPUT-DONE.'
  ' When a later message shows watch lines, reply with the line that contains'
  ' model-input-watch-line, verbatim.'
)
_ASSISTANT_REPLY = 'MODEL-INPUT-DONE'
_WATCH_LINE = 'model-input-watch-line'

_MCP_SERVER = f"""\
from mcp.server.mcpserver import MCPServer

server = MCPServer("fixture")


@server.tool(description={_MCP_DESCRIPTION!r})
def echo(value: str) -> str:
  return value


server.run(transport="stdio")
"""

_HOOK = f"""\
import json

output = {{
  "hookSpecificOutput": {{
    "hookEventName": "UserPromptSubmit",
    "additionalContext": {_HOOK_CONTEXT!r},
  }}
}}
print(json.dumps(output))
"""


def _environment(config: Path) -> dict[str, str]:
  environment = {
    name: value
    for name, value in os.environ.items()
    if name not in ('CLAUDECODE', 'CLAUDE_CODE_CHILD_SESSION', 'ANTHROPIC_API_KEY')
  }
  environment.update(
    CLAUDE_CODE_OAUTH_TOKEN=claude_token() or '',
    CLAUDE_CONFIG_DIR=str(config),
  )
  return environment


def _fixture_files(root: Path) -> tuple[Path, Path]:
  server = root / 'fixture_mcp.py'
  server.write_text(_MCP_SERVER)
  hook = root / 'fixture_hook.py'
  hook.write_text(_HOOK)
  return server, hook


def _claude_config(config: Path, repository: Path) -> None:
  config.mkdir()
  state = {
    'hasCompletedOnboarding': True,
    'projects': {str(repository): {'hasTrustDialogAccepted': True}},
  }
  (config / '.claude.json').write_text(json.dumps(state))
  (config / 'settings.json').write_text(json.dumps(_SESSION_SETTINGS_JSON))


def _recorded_trail(
  root: Path,
  claude: Path,
  monkeypatch: pytest.MonkeyPatch,
  *,
  instruction_name: str,
  instruction_text: str,
  prompt: str,
  watch_line: str | None = None,
) -> tuple[LocalStore, Header]:
  """record a print session, handing it `watch_line` through a watch at its
  first turn end when one is given, and return the store and the trail's header."""
  repository = root / 'repository'
  repository.mkdir()
  subprocess.run(['git', 'init', '-q'], cwd=repository, check=True)
  (repository / instruction_name).write_text(instruction_text)
  config = root / 'config'
  _claude_config(config, repository)
  server, hook = _fixture_files(root)
  hook_settings = {
    'hooks': {
      'UserPromptSubmit': [
        {'hooks': [{'type': 'command', 'command': shlex.join([sys.executable, str(hook)])}]}
      ],
      **(watch_waiter_hooks() if watch_line is not None else {}),
    }
  }
  mcp_config = {
    'mcpServers': {
      'fixture': {
        'type': 'stdio',
        'command': sys.executable,
        'args': [str(server)],
      }
    }
  }
  argv = [
    str(claude),
    '--model',
    'haiku',
    '--allowedTools',
    'Read,mcp__fixture__echo',
    '--dangerously-skip-permissions',
    '--max-turns',
    '4',
    '--settings',
    json.dumps(hook_settings, separators=(',', ':')),
    '--mcp-config',
    json.dumps(mcp_config, separators=(',', ':')),
    '--append-system-prompt',
    session_append_prompt('unattended', 'bro', interactive=False, reach=None),
    *STREAM_JSON_ARGS,
  ]
  with watched_session(root / 'session') as (watch_store, waiters):
    feed = Feed(watch_store, root / 'lines') if watch_line is not None else None
    handed_over = False

    def _hand_over(reply: str) -> None:
      nonlocal handed_over
      if feed is None or watch_line is None:
        return
      if watch_line in reply:
        feed.stop()
      elif not handed_over:
        handed_over = True
        feed.say(watch_line)

    with contextlib.chdir(repository), bounded(_SESSION_TIMEOUT_SECONDS):
      run = run_streaming(
        argv,
        _environment(config),
        prompt,
        store=watch_store,
        waiters=waiters,
        on_result=_hand_over,
      )
  assert run.code == 0 and not run.stopped, run

  transcripts = list((config / 'projects').rglob('*.jsonl'))
  assert len(transcripts) == 1
  store = LocalStore(root / 'trails')
  session = ManagedSession(
    workspace='input-channels-probe',
    host='test-host',
    host_tree=str(repository),
    boxed=False,
    ride_command='ride solo --harness claude bro',
    repo=None,
    repo_url=None,
    branch=None,
    base_sha=None,
  )
  monkeypatch.setenv('RIDE_BRO', 'bro')
  monkeypatch.setenv('BRO_HOLD', 'unattended')
  recorder = Recorder(
    transcripts[0].parent,
    store,
    llm={'model': 'haiku'},
    session=session,
    started_after=0.0,
    recording_map=RecordingMap.load(root / 'session'),
  )
  assert recorder.finalize() is True
  [header] = list(store.iter_trails(harness='claude'))
  return store, header


def _messages(store: LocalStore, header: Header) -> list[dict]:
  return [
    dict(message) for message in store.collect_messages(header['id'], extent=header['extent'])
  ]


def _contains(value: Any, text: str) -> bool:
  if isinstance(value, str):
    return text in value
  if isinstance(value, dict):
    return any(_contains(item, text) for item in value.values())
  if isinstance(value, list):
    return any(_contains(item, text) for item in value)
  return False


def _objects(value: Any) -> Iterable[dict]:
  if isinstance(value, dict):
    yield value
    for item in value.values():
      yield from _objects(item)
  elif isinstance(value, list):
    for item in value:
      yield from _objects(item)


def _notice(messages: list[dict], event: str) -> dict:
  matches = [message for message in messages if message.get('event') == event]
  assert len(matches) >= 1, [message.get('event') for message in messages]
  return matches[0]


def _tool_schema(tool: dict) -> dict | None:
  for name in ('schema', 'input_schema', 'inputSchema'):
    schema = tool.get(name)
    if isinstance(schema, dict):
      return schema
  return None


def test_claude_trail_records_every_model_input_channel(
  tmp_path: Path, claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  store, header = _recorded_trail(
    tmp_path,
    claude,
    monkeypatch,
    instruction_name='CLAUDE.md',
    instruction_text=_CLAUDE_INSTRUCTIONS,
    prompt=_USER_INPUT,
    watch_line=_WATCH_LINE,
  )
  messages = _messages(store, header)

  snapshots = [
    message['content'] for message in messages if message.get('event') == 'prompt_snapshot'
  ]
  snapshot = next(
    content
    for content in snapshots
    if any(
      isinstance(item.get('cliPrefix'), str) and len(item['cliPrefix']) > 0
      for item in _objects(content)
    )
  )
  appended_prompt = session_append_prompt('unattended', 'bro', interactive=False, reach=None)
  assert _contains(snapshot, appended_prompt)
  system_prompts = [item['systemPrompt'] for item in _objects(snapshot) if 'systemPrompt' in item]
  assert any(
    _contains(system_prompt, appended_prompt)
    and any(text not in appended_prompt for text in _strings(system_prompt))
    for system_prompt in system_prompts
  )
  native_tool_schemas = [
    schema
    for item in _objects(snapshot)
    if item.get('name') == 'Read'
    for schema in [_tool_schema(item)]
    if schema is not None
  ]
  assert any(len(schema) > 0 for schema in native_tool_schemas)

  tool_notices = [
    message
    for message in messages
    if message.get('event') in {'prompt_snapshot', 'deferred_tools_record', 'deferred_tools_delta'}
  ]
  assert any(_contains(message, _MCP_DESCRIPTION) for message in tool_notices)
  assert _contains(_notice(messages, 'instructions'), _CLAUDE_INSTRUCTIONS)
  assert _contains(_notice(messages, 'hook_additional_context'), _HOOK_CONTEXT)
  assert any(
    message.get('type') == 'user_input' and _contains(message, _USER_INPUT) for message in messages
  )
  assert any(
    message.get('event') == 'task-notification' and _contains(message, _WATCH_LINE)
    for message in messages
  )
  assert any(
    message.get('type') == 'assistant' and _contains(message, _ASSISTANT_REPLY)
    for message in messages
  )
  assert any(
    message.get('type') == 'tool_result' and _contains(message, _MCP_RESULT) for message in messages
  )

  last_step = header['extent'] - 1
  system_prompt = reading.system_prompt_in_force(store, header, last_step)
  assert system_prompt is not None and appended_prompt in system_prompt
  tools = reading.tools_in_force(store, header, last_step) or []
  assert any(tool.get('description') == _MCP_DESCRIPTION for tool in tools), tools


def _strings(value: Any) -> Iterable[str]:
  if isinstance(value, str):
    yield value
  elif isinstance(value, dict):
    for item in value.values():
      yield from _strings(item)
  elif isinstance(value, list):
    for item in value:
      yield from _strings(item)


def test_claude_trail_records_agents_md_loaded_in_place_of_claude_md(
  tmp_path: Path, claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  messages = _messages(
    *_recorded_trail(
      tmp_path,
      claude,
      monkeypatch,
      instruction_name='AGENTS.md',
      instruction_text=_AGENTS_INSTRUCTIONS,
      prompt='Reply exactly AGENTS-PROBE-DONE without using a tool.',
    )
  )

  assert _contains(_notice(messages, 'instructions'), _AGENTS_INSTRUCTIONS)
