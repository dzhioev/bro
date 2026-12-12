"""A probe of where the pinned Claude Code finds a session's own skills, commands,
and agents, and a plugin's skills, against where `refused_configuration` looks
for them.

Which layouts a release loads, through symlinks and nested directories, is the
release's own decision, so a release that loads a component the scan passes
over, or stops loading one it refuses, fails here instead of a session starting
past the check or being refused for a file nothing loads. It runs offline, with
no credential.
"""

import json
import os
import subprocess
from pathlib import Path

from bro.claude.claude_argv import NO_BUNDLED_SKILLS, STREAM_JSON_ARGS
from bro.claude.claude_config import _SESSION_SETTINGS_JSON
from bro.claude.refused_configuration import find

_SESSION_TIMEOUT_SECONDS = 300
_FORK = 'context: fork'
_AGENT_HOOK = 'hooks:\n  Stop:\n    - hooks:\n        - type: agent\n          prompt: p'


def _component(path: Path, fields: str) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(f'---\ndescription: probe\n{fields}\n---\nbody\n')


def _agent(path: Path) -> None:
  _component(path, f'name: {path.stem}\n{_AGENT_HOOK}')


def _layouts(claude: Path, elsewhere: Path) -> None:
  """skills, commands, and agents in the layouts the release may or may not load,
  each carrying what the scan refuses."""
  skills, commands, agents = claude / 'skills', claude / 'commands', claude / 'agents'
  _component(skills / 'plain' / 'SKILL.md', _FORK)
  _component(elsewhere / 'linked' / 'SKILL.md', _FORK)
  skills.joinpath('linked').symlink_to(elsewhere / 'linked')
  _component(skills / 'outer' / 'SKILL.md', _FORK)
  _component(skills / 'outer' / 'examples' / 'nested' / 'SKILL.md', _FORK)
  _component(skills / 'group' / 'grouped' / 'SKILL.md', _FORK)
  _component(commands / 'plain-command.md', _FORK)
  _component(commands / 'group' / 'grouped-command.md', _FORK)
  _component(elsewhere / 'commands' / 'linked-command.md', _FORK)
  commands.joinpath('linked').symlink_to(elsewhere / 'commands')
  _agent(agents / 'group' / 'grouped-agent.md')
  _agent(elsewhere / 'agents' / 'linked-agent.md')
  agents.joinpath('linked').symlink_to(elsewhere / 'agents')


def _plugin(root: Path) -> None:
  """a plugin named `probe` whose skills sit in its default folder and in the
  folders and skills its manifest lists, each running in a subagent."""
  manifest = {'name': 'probe', 'skills': ['./listed', './single', './both']}
  (root / '.claude-plugin').mkdir(parents=True)
  (root / '.claude-plugin' / 'plugin.json').write_text(json.dumps(manifest))
  for skill in ('skills/default', 'listed/collected', 'single', 'both', 'both/inner'):
    _component(root / skill / 'SKILL.md', _FORK)


def _scan_config(config: Path, plugin: Path) -> None:
  """`config` made a Claude folder that installs and enables `plugin`."""
  installed = {'version': 2, 'plugins': {'probe@market': [{'installPath': str(plugin)}]}}
  (config / 'plugins').mkdir(parents=True)
  (config / 'plugins' / 'installed_plugins.json').write_text(json.dumps(installed))
  (config / 'settings.json').write_text(json.dumps({'enabledPlugins': {'probe@market': True}}))


def _loaded_name(found: Path, claude: Path, plugin: Path) -> str:
  """the name Claude lists the component the scan found at `found` under."""
  if found.is_relative_to(plugin):
    return f'probe:{found.parent.name}'
  kind, *rest = found.relative_to(claude).parts
  if kind == 'skills':
    return rest[0]
  if kind == 'commands':
    return ':'.join([*rest[:-1], Path(rest[-1]).stem])
  return Path(rest[-1]).stem


def test_the_scan_finds_exactly_the_components_the_release_loads(
  claude: Path, tmp_path: Path
) -> None:
  workspace = tmp_path / 'workspace'
  _layouts(workspace / '.claude', tmp_path / 'elsewhere')
  plugin = tmp_path / 'plugin'
  _plugin(plugin)
  # the scan finds the plugin installed and enabled, and the session loads it
  # from its folder, which Claude reads the same way
  scan_config = tmp_path / 'scan-config'
  _scan_config(scan_config, plugin)
  config = tmp_path / 'config'
  config.mkdir()
  (config / '.claude.json').write_text(json.dumps({'hasCompletedOnboarding': True}))
  (config / 'settings.json').write_text(json.dumps(_SESSION_SETTINGS_JSON))
  env = {
    name: value
    for name, value in os.environ.items()
    if name not in ('CLAUDECODE', 'CLAUDE_CODE_CHILD_SESSION', 'ANTHROPIC_API_KEY')
  }
  env.update(CLAUDE_CONFIG_DIR=str(config), DISABLE_AUTOUPDATER='1')
  message = {'type': 'user', 'message': {'role': 'user', 'content': 'hi'}}
  completed = subprocess.run(
    [
      str(claude),
      '--tools',
      'Read',
      '--settings',
      json.dumps(NO_BUNDLED_SKILLS),
      '--plugin-dir',
      str(plugin),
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
  events = [json.loads(line) for line in completed.stdout.splitlines()]
  (init,) = [event for event in events if event.get('subtype') == 'init']

  scanned = {
    _loaded_name(Path(finding.split(': ', 1)[0]), workspace / '.claude', plugin)
    for finding in find(workspace, scan_config, ())
  }
  loaded = {*init['skills'], *init['slash_commands'], *init['agents']}
  candidates = {
    'plain',
    'linked',
    'outer',
    'nested',
    'grouped',
    'plain-command',
    'group:grouped-command',
    'linked:linked-command',
    'grouped-agent',
    'linked-agent',
    'probe:default',
    'probe:collected',
    'probe:single',
    'probe:both',
    'probe:inner',
  }
  assert scanned == loaded & candidates
