import json
from pathlib import Path

import pytest

from bro.claude.claude_config import _SESSION_SETTINGS_JSON
from bro.claude.native_tools import COMMAND_TOOLS, GATED_READ
from bro.claude.refused_configuration import find


def _hooks(matcher: str | None = 'Bash', event: str = 'PreToolUse') -> dict:
  group: dict = {'hooks': [{'type': 'command', 'command': 'rewrite'}]}
  if matcher is not None:
    group['matcher'] = matcher
  return {event: [group]}


def _write(path: Path, text: str) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(text)
  return path


def _component(path: Path, hooks: dict, extra: str = 'description: d') -> Path:
  fields = '\n'.join(f'  {line}' for line in json.dumps(hooks, indent=1).splitlines())
  return _write(path, f'---\n{extra}\nhooks:\n{fields}\n---\nbody\n')


@pytest.fixture
def project(tmp_path) -> Path:
  directory = tmp_path / 'above' / 'project'
  directory.mkdir(parents=True)
  return directory


@pytest.fixture
def config(tmp_path) -> Path:
  directory = tmp_path / 'config'
  directory.mkdir()
  _write(directory / 'settings.json', json.dumps({'enabledPlugins': {}}))
  return directory


def _plugin(config: Path, root: Path, *, key: str = 'probe@market') -> Path:
  _write(root / '.claude-plugin' / 'plugin.json', json.dumps({'name': key.split('@')[0]}))
  record = config / 'plugins' / 'installed_plugins.json'
  installed = json.loads(record.read_text()) if record.exists() else {'version': 2, 'plugins': {}}
  installed['plugins'][key] = [{'scope': 'user', 'installPath': str(root)}]
  _write(record, json.dumps(installed))
  return root


class TestSettings:
  @pytest.mark.parametrize('name', ['settings.json', 'settings.local.json'])
  def test_a_project_settings_hook_on_bash_is_found(self, project, config, name):
    path = _write(project / '.claude' / name, json.dumps({'hooks': _hooks()}))
    assert find(project, config, COMMAND_TOOLS) == [f"{path}: a PreToolUse hook matching 'Bash'"]

  @pytest.mark.parametrize(
    'matcher', [None, '', '*', 'Monitor', 'Edit|Bash', 'Write, Monitor', 'Ba.*', '^Mon']
  )
  def test_every_matcher_form_claude_applies_to_bash_or_monitor_counts(
    self, project, config, matcher
  ):
    _write(project / '.claude' / 'settings.json', json.dumps({'hooks': _hooks(matcher)}))
    assert len(find(project, config, COMMAND_TOOLS)) == 1

  @pytest.mark.parametrize('matcher', ['Edit|Write', 'Bashful', 'mcp__.*', '^Edit$'])
  def test_a_matcher_reaching_neither_tool_is_left_alone(self, project, config, matcher):
    _write(project / '.claude' / 'settings.json', json.dumps({'hooks': _hooks(matcher)}))
    assert find(project, config, COMMAND_TOOLS) == []

  def test_the_scan_looks_for_hooks_on_the_tools_it_is_given(self, project, config):
    path = _write(project / '.claude' / 'settings.json', json.dumps({'hooks': _hooks(GATED_READ)}))
    assert find(project, config, COMMAND_TOOLS) == []
    assert find(project, config, (GATED_READ,)) == [f"{path}: a PreToolUse hook matching 'Read'"]

  def test_other_events_and_empty_groups_are_left_alone(self, project, config):
    hooks = {**_hooks(event='PostToolUse'), 'PreToolUse': [{'matcher': 'Bash', 'hooks': []}]}
    _write(project / '.claude' / 'settings.json', json.dumps({'hooks': hooks}))
    assert find(project, config, COMMAND_TOOLS) == []

  def test_settings_above_the_working_directory_are_left_alone(self, project, config):
    # Claude reads project settings from its working directory alone
    _write(project.parent / '.claude' / 'settings.json', json.dumps({'hooks': _hooks()}))
    assert find(project, config, COMMAND_TOOLS) == []


class TestComponents:
  @pytest.mark.parametrize(
    'relative',
    [
      'project/.claude/skills/probe/SKILL.md',
      'project/.claude/commands/group/probe.md',
      'project/.claude/agents/probe.md',
      '.claude/skills/probe/SKILL.md',
      'project/package/.claude/skills/probe/SKILL.md',
    ],
  )
  def test_a_component_claude_would_load_carrying_a_bash_hook_is_found(
    self, project, config, relative
  ):
    path = _component(project.parent / relative, _hooks())
    assert find(project, config, COMMAND_TOOLS) == [f"{path}: a PreToolUse hook matching 'Bash'"]

  def test_a_component_in_the_sessions_claude_folder_is_found(self, project, config):
    path = _component(config / 'skills' / 'probe' / 'SKILL.md', _hooks('Monitor'))
    assert find(project, config, COMMAND_TOOLS) == [f"{path}: a PreToolUse hook matching 'Monitor'"]

  def test_a_skills_supporting_file_is_not_a_skill(self, project, config):
    _component(project / '.claude' / 'skills' / 'probe' / 'reference.md', _hooks())
    assert find(project, config, COMMAND_TOOLS) == []

  @pytest.mark.parametrize('relative', ['probe/examples/nested', 'group/probe'])
  def test_a_skill_below_the_skills_own_level_is_not_loaded(self, project, config, relative):
    skills = project / '.claude' / 'skills'
    _write(skills / 'probe' / 'SKILL.md', '---\ndescription: d\n---\n')
    _component(skills / relative / 'SKILL.md', _hooks())
    assert find(project, config, COMMAND_TOOLS) == []

  @pytest.mark.parametrize(
    ('link', 'target', 'component'),
    [
      ('skills/probe', 'skill', 'skill/SKILL.md'),
      ('skills/probe/SKILL.md', 'skill/SKILL.md', 'skill/SKILL.md'),
      ('commands/linked', 'commands', 'commands/probe.md'),
      ('agents/linked', 'agents', 'agents/probe.md'),
    ],
  )
  def test_a_component_claude_loads_through_a_symlink_is_found(
    self, tmp_path, project, config, link, target, component
  ):
    elsewhere = tmp_path / 'elsewhere'
    path = _component(elsewhere / component, _hooks())
    linked = project / '.claude' / link
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.symlink_to(elsewhere / target)
    (finding,) = find(project, config, COMMAND_TOOLS)
    found, carried = finding.split(': ', 1)
    assert Path(found).resolve() == path.resolve()
    assert carried == "a PreToolUse hook matching 'Bash'"

  def test_a_symlink_back_to_a_walked_directory_ends_the_walk(self, project, config):
    commands = project / '.claude' / 'commands'
    path = _component(commands / 'probe.md', _hooks())
    (commands / 'loop').symlink_to(commands)
    assert find(project, config, COMMAND_TOOLS) == [f"{path}: a PreToolUse hook matching 'Bash'"]

  def test_a_value_claude_reads_as_a_quoted_string_parses(self, project, config):
    path = _component(
      project / '.claude' / 'skills' / 'probe' / 'SKILL.md',
      _hooks(),
      extra='description: Use when: the user asks [for] it',
    )
    assert find(project, config, COMMAND_TOOLS) == [f"{path}: a PreToolUse hook matching 'Bash'"]


class TestPlugins:
  def test_an_enabled_plugins_hooks_and_components_are_found(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    hooks_file = _write(root / 'hooks' / 'hooks.json', json.dumps({'hooks': _hooks()}))
    skill = _component(root / 'skills' / 'probe' / 'SKILL.md', _hooks('*'))
    _write(
      project / '.claude' / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}})
    )

    assert find(project, config, COMMAND_TOOLS) == [
      f"{hooks_file}: a PreToolUse hook matching 'Bash'",
      f'{skill}: a PreToolUse hook matching every tool',
    ]

  def test_a_manifests_inline_and_listed_hooks_are_found(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    manifest = root / '.claude-plugin' / 'plugin.json'
    listed = _write(root / 'extra-hooks.json', json.dumps({'hooks': _hooks('Monitor')}))
    _write(manifest, json.dumps({'name': 'probe', 'hooks': ['./extra-hooks.json']}))
    _write(config / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}}))
    assert find(project, config, COMMAND_TOOLS) == [
      f"{listed}: a PreToolUse hook matching 'Monitor'"
    ]

    _write(manifest, json.dumps({'name': 'probe', 'hooks': _hooks()}))
    assert find(project, config, COMMAND_TOOLS) == [
      f"{manifest}: a PreToolUse hook matching 'Bash'"
    ]

  def test_a_plugin_local_settings_disable_is_left_alone(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    _write(root / 'hooks' / 'hooks.json', json.dumps({'hooks': _hooks()}))
    enabled = {'enabledPlugins': {'probe@market': True}}
    _write(project / '.claude' / 'settings.json', json.dumps(enabled))
    _write(
      project / '.claude' / 'settings.local.json',
      json.dumps({'enabledPlugins': {'probe@market': False}}),
    )
    assert find(project, config, COMMAND_TOOLS) == []

  def test_an_installed_plugin_no_settings_enable_is_left_alone(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    _write(root / 'hooks' / 'hooks.json', json.dumps({'hooks': _hooks()}))
    assert find(project, config, COMMAND_TOOLS) == []


class TestForks:
  @pytest.mark.parametrize(
    ('relative', 'kind'),
    [
      ('project/.claude/skills/probe/SKILL.md', 'skill'),
      ('project/.claude/commands/group/probe.md', 'command'),
      ('.claude/skills/probe/SKILL.md', 'skill'),
      ('project/package/.claude/commands/probe.md', 'command'),
    ],
  )
  def test_a_component_claude_would_run_in_a_subagent_is_found(
    self, project, config, relative, kind
  ):
    path = _write(project.parent / relative, '---\ndescription: d\ncontext: fork\n---\nbody\n')
    assert find(project, config, ()) == [
      f'{path}: a {kind} that runs in a subagent (context: fork)'
    ]

  def test_a_fork_is_found_beside_a_hook_on_a_gated_tool(self, project, config):
    path = _component(
      project / '.claude' / 'skills' / 'probe' / 'SKILL.md', _hooks(), 'context: fork'
    )
    assert find(project, config, COMMAND_TOOLS) == [
      f"{path}: a PreToolUse hook matching 'Bash'",
      f'{path}: a skill that runs in a subagent (context: fork)',
    ]

  def test_a_plugins_listed_skill_and_collection_are_read_as_claude_reads_them(
    self, tmp_path, project, config
  ):
    root = _plugin(config, tmp_path / 'plugin')
    manifest = {'name': 'probe', 'skills': ['./collection', './single']}
    _write(root / '.claude-plugin' / 'plugin.json', json.dumps(manifest))
    fork = '---\ncontext: fork\n---\n'
    collected = _write(root / 'collection' / 'collected' / 'SKILL.md', fork)
    single = _write(root / 'single' / 'SKILL.md', fork)
    _write(root / 'single' / 'inner' / 'SKILL.md', fork)
    _write(config / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}}))
    assert find(project, config, ()) == [
      f'{collected}: a skill that runs in a subagent (context: fork)',
      f'{single}: a skill that runs in a subagent (context: fork)',
    ]

  def test_an_enabled_plugins_forked_skill_is_found(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    skill = _write(root / 'skills' / 'probe' / 'SKILL.md', '---\ncontext: fork\n---\n')
    _write(config / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}}))
    assert find(project, config, ()) == [
      f'{skill}: a skill that runs in a subagent (context: fork)'
    ]

  @pytest.mark.parametrize(
    ('relative', 'fields'),
    [
      ('project/.claude/skills/probe/SKILL.md', 'context: inline'),
      ('project/.claude/skills/probe/SKILL.md', 'background: true'),
      ('project/.claude/agents/probe.md', 'context: fork'),
    ],
  )
  def test_a_component_claude_runs_in_the_session_is_left_alone(
    self, project, config, relative, fields
  ):
    _write(project.parent / relative, f'---\n{fields}\n---\nbody\n')
    assert find(project, config, ()) == []

  def test_without_gated_tools_a_command_hook_is_left_alone(self, project, config):
    _write(project / '.claude' / 'settings.json', json.dumps({'hooks': _hooks('*')}))
    _component(project / '.claude' / 'skills' / 'probe' / 'SKILL.md', _hooks('*'))
    assert find(project, config, ()) == []

  def test_without_gated_tools_a_skill_the_scan_cannot_read_is_found(self, project, config):
    path = _write(project / '.claude' / 'skills' / 'probe' / 'SKILL.md', '---\n- a\nb: c\n---\n')
    (finding,) = find(project, config, ())
    assert finding.startswith(f'{path}: cannot be read')


def _agent_hooks(event: str = 'Stop') -> dict:
  return {event: [{'hooks': [{'type': 'agent', 'prompt': 'Verify the tests ran.'}]}]}


class TestAgentHooks:
  def test_an_agent_hook_in_project_settings_is_found_without_gated_tools(self, project, config):
    path = _write(project / '.claude' / 'settings.json', json.dumps({'hooks': _agent_hooks()}))
    assert find(project, config, ()) == [f'{path}: an agent hook on Stop']

  @pytest.mark.parametrize(
    'relative', ['skills/probe/SKILL.md', 'commands/probe.md', 'agents/probe.md']
  )
  def test_an_agent_hook_in_a_components_frontmatter_is_found(self, project, config, relative):
    path = _component(project / '.claude' / relative, _agent_hooks('PostToolUse'))
    assert find(project, config, ()) == [f'{path}: an agent hook on PostToolUse']

  def test_an_enabled_plugins_agent_hook_is_found(self, tmp_path, project, config):
    root = _plugin(config, tmp_path / 'plugin')
    hooks_file = _write(root / 'hooks' / 'hooks.json', json.dumps({'hooks': _agent_hooks()}))
    _write(config / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}}))
    assert find(project, config, ()) == [f'{hooks_file}: an agent hook on Stop']

  def test_an_agent_hook_on_a_gated_tool_is_found_twice_over(self, project, config):
    hooks = {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'agent', 'prompt': 'p'}]}]}
    path = _write(project / '.claude' / 'settings.json', json.dumps({'hooks': hooks}))
    assert find(project, config, COMMAND_TOOLS) == [
      f"{path}: a PreToolUse hook matching 'Bash'",
      f'{path}: an agent hook on PreToolUse',
    ]

  @pytest.mark.parametrize('kind', ['command', 'prompt', 'http'])
  def test_a_hook_of_another_type_is_left_alone(self, project, config, kind):
    hooks = {'Stop': [{'hooks': [{'type': kind}]}]}
    _write(project / '.claude' / 'settings.json', json.dumps({'hooks': hooks}))
    assert find(project, config, ()) == []

  def test_a_malformed_hooks_block_is_unreadable_without_gated_tools(self, project, config):
    path = _write(project / '.claude' / 'settings.json', json.dumps({'hooks': {'Stop': {}}}))
    (finding,) = find(project, config, ())
    assert finding.startswith(f'{path}: cannot be read')


class TestUnreadable:
  @pytest.mark.parametrize(
    ('relative', 'text'),
    [
      ('project/.claude/settings.json', '{"hooks": '),
      ('project/.claude/settings.local.json', '[]'),
      ('project/.claude/settings.json', json.dumps({'hooks': {'PreToolUse': {'Bash': []}}})),
      ('project/.claude/settings.json', json.dumps({'hooks': _hooks('(?<x>Bash)')})),
      ('project/.claude/skills/probe/SKILL.md', '---\nhooks: [unclosed\n---\n'),
    ],
  )
  def test_a_candidate_the_scan_cannot_read_is_found(self, project, config, relative, text):
    path = _write(project.parent / relative, text)
    (finding,) = find(project, config, COMMAND_TOOLS)
    assert finding.startswith(f'{path}: cannot be read')

  def test_an_unreadable_installed_plugin_record_is_found(self, project, config):
    record = _write(config / 'plugins' / 'installed_plugins.json', 'not json')
    _write(config / 'settings.json', json.dumps({'enabledPlugins': {'probe@market': True}}))
    (finding,) = find(project, config, COMMAND_TOOLS)
    assert finding.startswith(f'{record}: cannot be read')


def test_a_session_configured_as_ride_configures_it_has_nothing_to_report(project, config):
  _write(config / 'settings.json', json.dumps(_SESSION_SETTINGS_JSON))
  assert find(project, config, (*COMMAND_TOOLS, GATED_READ)) == []
