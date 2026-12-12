"""Probes of the natives and skills the pinned Claude Code serves a session held
to its reach.

`--tools` drops a name the pinned release does not serve without a word, and
which skills `disableBundledSkills` leaves is the release's own decision, so a
release that renames a tool or keeps another skill fails these probes instead of
changing a session's reach unseen. They run offline, with no credential.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bro import mcp
from bro.claude import native_tools
from bro.claude.claude_argv import NO_BUNDLED_SKILLS, STREAM_JSON_ARGS, reach_arguments
from bro.claude.claude_config import _SESSION_SETTINGS_JSON
from bro.registry import create_bro, declared_specs

_SESSION_TIMEOUT_SECONDS = 300
# the skills the pinned release keeps through `disableBundledSkills`, none of
# them registered to run in a subagent
_KEPT_SKILLS = {'design', 'doctor', 'plugin-authoring'}


def _session(tmp_path: Path) -> tuple[Path, dict[str, str]]:
  """a workspace carrying a project `.mcp.json`, and the environment of a session
  over the session's own settings."""
  workspace = tmp_path / 'workspace'
  workspace.mkdir()
  (workspace / '.mcp.json').write_text(
    json.dumps({'mcpServers': {'project-server': {'command': sys.executable, 'args': ['-V']}}})
  )
  config = tmp_path / 'config'
  config.mkdir()
  (config / '.claude.json').write_text(json.dumps({'hasCompletedOnboarding': True}))
  (config / 'settings.json').write_text(json.dumps(_SESSION_SETTINGS_JSON))
  env = {
    name: value
    for name, value in os.environ.items()
    if name not in ('CLAUDECODE', 'CLAUDE_CODE_CHILD_SESSION', 'ANTHROPIC_API_KEY')
  }
  env.update(
    CLAUDE_CONFIG_DIR=str(config),
    DISABLE_AUTOUPDATER='1',
    # what the first-party API host turns on, which an offline session lacks
    ENABLE_TOOL_SEARCH='true',
  )
  return workspace, env


def _init_event(claude: Path, reach: mcp.Reach, tmp_path: Path, *arguments: str) -> dict[str, Any]:
  workspace, env = _session(tmp_path)
  message = {'type': 'user', 'message': {'role': 'user', 'content': 'hi'}}
  completed = subprocess.run(
    [
      str(claude),
      *reach_arguments(reach),
      *arguments,
      '--dangerously-skip-permissions',
      *STREAM_JSON_ARGS,
    ],
    cwd=workspace,
    env=env,
    input=json.dumps(message) + '\n',
    capture_output=True,
    text=True,
    timeout=_SESSION_TIMEOUT_SECONDS,
  )
  for line in completed.stdout.splitlines():
    event = json.loads(line)
    if event.get('type') == 'system' and event.get('subtype') == 'init':
      return event
  raise AssertionError(f'no init event: {completed.stdout}\n{completed.stderr}')


@pytest.mark.parametrize('persona', sorted(declared_specs()))
def test_init_holds_the_personas_mapped_natives_and_no_project_server(
  claude: Path, tmp_path: Path, persona: str
) -> None:
  reach = create_bro(persona).reach()
  init = _init_event(claude, reach, tmp_path)

  assert set(init['tools']) == set(native_tools.allowlist(reach))
  assert init['mcp_servers'] == []


def test_bundled_skills_off_leave_only_the_skills_the_release_keeps(
  claude: Path, tmp_path: Path
) -> None:
  arguments = ('--settings', json.dumps(NO_BUNDLED_SKILLS))
  init = _init_event(claude, mcp.Reach(), tmp_path, *arguments)

  assert set(init['skills']) == _KEPT_SKILLS
