import json
import shlex
import subprocess
from pathlib import Path
from typing import ClassVar

import pytest

import bro.claude.claude_argv as ride_claude_argv
from bro.authority_view_test_helper import publish
from bro.base import credentials
from bro.base.spawn import console_script, module_argv
from bro.bro import BaseBro
from bro.claude import native_tools
from bro.claude.assembly import persona_servers
from bro.claude.harness import CLAUDE
from bro.claude.mcp import MCPEndpoint
from bro.claude.restored_lines import RestoredLines
from bro.claude.session_end_state import ANSWER_TOOL, RAISE_TOOL
from bro.claude.statusline import statusline_command
from bro.claude.watch_turn import NO_REPLY_TOOL
from bro.mcp import ANY, HOLDS, ToolLayer, brash, files
from bro.prompts import hold_fragment
from bro.workspace.launch_facts import LaunchFacts
from bro.workspace.launch_facts_test_helper import FACTS
from ride.session_test import _spec as _session_spec
from ride.workspace.metadata import Isolation

_ENDPOINT = MCPEndpoint(port=1234, token='tok')
_ACTIVITY_FILE = Path('/session/activity')


def _spec(**kwargs):
  kwargs.setdefault('bro', 'dev')
  return _session_spec(**kwargs)


@pytest.fixture(autouse=True)
def _brog_config(monkeypatch):
  # the launch builder constructs the session bro's live servers to enumerate
  # namespaces, and brog's state factory reads the self-contained `brog` secret
  # at build; pin a fake so launches build hermetically
  monkeypatch.setattr(
    'bro.base.credentials.get_json',
    lambda name: {'backend': 'github', 'token': 't', 'repo': 'owner/repository'},
  )


def _dev_persona_namespaces(hold: str) -> list[str]:
  from bro.registry import create_bro

  servers = persona_servers(create_bro('dev'), hold)
  return list(dict.fromkeys(server.namespace for server in servers))


def _ride_session_launch(spec, **kwargs) -> ride_claude_argv.ClaudeLaunch:
  kwargs.setdefault('isolation', Isolation.BOXED)
  kwargs.setdefault('resume_session', None)
  kwargs.setdefault('endpoint', _ENDPOINT)
  kwargs.setdefault('brash_policy', None)
  kwargs.setdefault('activity_file', _ACTIVITY_FILE)
  kwargs.setdefault('plugin_dir', None)
  kwargs.setdefault('launch_facts', FACTS)
  kwargs.setdefault('earlier_launches', 0)
  kwargs.setdefault('restored_lines', RestoredLines({}))
  return ride_claude_argv.build_claude_launch(spec, **kwargs)


def _settings(argv: list[str]) -> dict:
  return json.loads(argv[argv.index('--settings') + 1])


def _permission_mode(argv: list[str]) -> str:
  return argv[argv.index('--permission-mode') + 1]


def _tools(argv: list[str]) -> list[str]:
  return argv[argv.index('--tools') + 1].split(',')


def _append_prompt(argv: list[str]) -> str:
  return argv[argv.index('--append-system-prompt') + 1]


def _declaring(*layers: ToolLayer) -> BaseBro:
  class Declaring(BaseBro):
    name = 'declaring'
    description = 'd'
    tools: ClassVar = list(layers)

    def __init__(self):
      super().__init__(system_prompt='')

  return Declaring()


class TestRideSessionLaunch:
  def test_basic_shape(self):
    argv = _ride_session_launch(_spec()).argv
    assert argv[:2] == ['--model', _spec().recipe.model]
    assert '--effort' not in argv
    assert '--bare' not in argv and '--resume' not in argv
    assert argv[argv.index('--disallowed-tools') + 1] == 'mcp__claude_ai_*'
    assert '--append-system-prompt' in argv

  @pytest.mark.parametrize('solo', [False, True])
  def test_turn_end_text_follows_the_launch_mode_not_the_hold(self, monkeypatch, solo):
    publish(monkeypatch, targets=('reviewer',))
    argv = _ride_session_launch(_spec(solo=solo, hold='attended', prompt='go')).argv
    prompt = _append_prompt(argv)

    assert ('# Interactive turn end' in prompt) is not solo
    assert ('# One-shot turn end' in prompt) is solo

  def test_prompt_ends_with_the_rendered_hold_after_the_tool_guidance(self):
    spec = _spec(bro='bro', hold='guided')
    prompt = _append_prompt(_ride_session_launch(spec).argv)
    assert 'Available native tools:' in prompt
    assert prompt.endswith(
      hold_fragment(spec.hold, harness=CLAUDE, creds=credentials.known_names())
    )

  def test_prompt_names_the_launch_allowlist_and_keeps_unlisted_natives_off(self, monkeypatch):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(files(write=False)))
    argv = _ride_session_launch(_spec(bro='declaring')).argv
    prompt = _append_prompt(argv)
    available = next(line for line in prompt.splitlines() if line.startswith('Available native'))
    assert available.split('`')[1::2] == _tools(argv)
    withheld = next(line for line in prompt.splitlines() if line.startswith('All other native'))
    assert set(withheld.split('`')[1::2]).isdisjoint(_tools(argv))
    assert '`Edit`' in withheld
    assert '`Monitor`' in withheld
    assert 'opens only' not in prompt

  def test_prompt_points_gated_read_to_output_and_routes_workspace_reads_and_waits(
    self, monkeypatch
  ):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(brash(ANY)))
    argv = _ride_session_launch(_spec(bro='declaring')).argv
    prompt = _append_prompt(argv)
    assert '`Read` opens only' in prompt
    assert 'not workspace files' in prompt
    assert 'Use `Bash` to read' in prompt
    assert '`bro::watch` instead of `Monitor`' in prompt

  def test_prompt_does_not_offer_shell_or_watch_to_a_persona_without_them(self, monkeypatch):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring())
    prompt = _append_prompt(_ride_session_launch(_spec(bro='declaring')).argv)
    assert '`Read` opens only' in prompt
    assert 'Use `Bash`' not in prompt
    assert '`bro::watch`' not in prompt

  def test_tools_carry_the_allowlist_the_personas_reach_maps_to(self):
    from bro.registry import create_bro

    argv = _ride_session_launch(_spec(bro='dev')).argv
    assert _tools(argv) == list(native_tools.allowlist(create_bro('dev').reach()))

  def test_a_persona_declaring_no_group_keeps_the_loop_tools_and_a_gated_read(self, monkeypatch):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring())
    argv = _ride_session_launch(_spec(bro='declaring')).argv
    assert _tools(argv) == [native_tools.GATED_READ, *native_tools.LOOP]
    (entry,) = _settings(argv)['hooks']['PreToolUse']
    assert entry['matcher'] == native_tools.GATED_READ
    (hook,) = entry['hooks']
    assert hook['type'] == 'command'
    assert shlex.split(hook['command']) == module_argv('bro.claude.read_gate')

  @pytest.mark.parametrize('write', [True, False])
  def test_files_serve_an_ungated_read(self, monkeypatch, write):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(files(write=write)))
    argv = _ride_session_launch(_spec(bro='declaring')).argv
    assert native_tools.GATED_READ in _tools(argv)
    assert 'PreToolUse' not in _settings(argv)['hooks']

  def test_read_only_files_withhold_the_writing_natives(self, monkeypatch):
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(files(write=False)))
    tools = _tools(_ride_session_launch(_spec(bro='declaring')).argv)
    assert set(native_tools.READ) <= set(tools)
    assert set(native_tools.WRITE).isdisjoint(tools)

  def test_a_finite_command_list_runs_bash_through_the_command_gate(self, monkeypatch, tmp_path):
    monkeypatch.setattr(
      'bro.registry.create_bro', lambda name: _declaring(files(), brash('git status'))
    )
    policy = tmp_path / 'brash-policy.json'
    argv = _ride_session_launch(_spec(bro='declaring'), brash_policy=policy).argv
    assert set(native_tools.SHELL) <= set(_tools(argv))
    hooks = _settings(argv)['hooks']['PreToolUse']
    assert [entry['matcher'] for entry in hooks] == ['Bash']
    for entry in hooks:
      (hook,) = entry['hooks']
      assert hook['type'] == 'command'
      assert shlex.split(hook['command']) == [
        *module_argv('bro.claude.command_gate'),
        console_script('brash'),
        str(policy),
      ]

  def test_a_served_monitor_runs_through_the_command_gate_beside_bash(self, monkeypatch, tmp_path):
    monkeypatch.setattr(native_tools, 'SHELL', (*native_tools.SHELL, 'Monitor'))
    monkeypatch.setattr(
      'bro.registry.create_bro', lambda name: _declaring(files(), brash('git status'))
    )
    argv = _ride_session_launch(
      _spec(bro='declaring'), brash_policy=tmp_path / 'brash-policy.json'
    ).argv
    assert 'Monitor' in _tools(argv)
    assert '`bro::watch`' not in _append_prompt(argv)
    hooks = {entry['matcher']: entry['hooks'] for entry in _settings(argv)['hooks']['PreToolUse']}
    assert set(hooks) == {'Bash', 'Monitor'}
    assert hooks['Monitor'] == hooks['Bash']

  def test_a_brash_policy_goes_with_a_finite_command_list_and_nothing_else(
    self, monkeypatch, tmp_path
  ):
    with pytest.raises(ValueError, match='brash policy'):
      _ride_session_launch(_spec(), brash_policy=tmp_path / 'brash-policy.json')
    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(brash('git status')))
    with pytest.raises(ValueError, match='brash policy'):
      _ride_session_launch(_spec(bro='declaring'))

  def test_a_summoning_session_without_brash_gets_no_shell(self, monkeypatch):

    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring())
    publish(monkeypatch, targets=('reviewer',))
    argv = _ride_session_launch(_spec(bro='declaring')).argv
    assert set(native_tools.SHELL).isdisjoint(_tools(argv))
    matchers = [entry['matcher'] for entry in _settings(argv)['hooks']['PreToolUse']]
    assert matchers == [native_tools.GATED_READ]

  def test_an_unrestricted_shell_declares_no_tool_gate(self):
    assert 'PreToolUse' not in _settings(_ride_session_launch(_spec()).argv)['hooks']

  def test_every_session_is_woken_by_the_watch_waiter_at_each_turn_end(self):
    for spec in (_spec(), _spec(solo=True, hold='unattended', prompt='go')):
      hooks = _settings(_ride_session_launch(spec).argv)['hooks']
      for event in ('Stop', 'StopFailure'):
        (entry,) = [entry for entry in hooks[event] if entry['hooks'][0].get('asyncRewake')]
        (hook,) = entry['hooks']
        assert 'matcher' not in entry
        assert hook['asyncRewake'] is True
        # the waiter's one argument is the bound claude ends it at
        expected = [*module_argv('bro.claude.watch_waiter'), str(hook['timeout'])]
        assert shlex.split(hook['command'])[-len(expected) :] == expected

  def test_a_session_given_a_plugin_copy_loads_it(self, tmp_path):
    argv = _ride_session_launch(_spec(prompt='go'), plugin_dir=tmp_path / 'plugin').argv

    assert argv[argv.index('--plugin-dir') + 1] == str(tmp_path / 'plugin')
    assert argv[-2:] == ['--', 'go']

  def test_a_session_given_no_plugin_loads_none(self):
    assert '--plugin-dir' not in _ride_session_launch(_spec()).argv

  def test_every_turn_and_tool_call_touches_the_activity_file(self, tmp_path):
    for event in ride_claude_argv.ACTIVITY_EVENTS:
      activity_file = tmp_path / event
      argv = _ride_session_launch(_spec(), activity_file=activity_file).argv
      (command,) = [
        hook['command']
        for entry in _settings(argv)['hooks'][event]
        if 'matcher' not in entry
        for hook in entry['hooks']
        if hook.get('asyncRewake') is None
      ]
      subprocess.run(['sh', '-c', command], check=True)
      assert activity_file.is_file()

  def test_every_session_stops_the_turn_of_a_call_that_ended_it(self):
    for spec in (_spec(), _spec(solo=True, hold='unattended', prompt='go')):
      hooks = _settings(_ride_session_launch(spec).argv)['hooks']['PostToolUse']
      stops = {entry['matcher']: entry['hooks'] for entry in hooks if 'matcher' in entry}
      assert set(stops) == {ANSWER_TOOL, RAISE_TOOL}
      for (hook,) in stops.values():
        assert hook['type'] == 'command'
        assert shlex.split(hook['command']) == module_argv('bro.claude.session_end')

  def test_every_session_registers_its_launch_facts_where_a_transcript_starts(self):
    restored_lines = RestoredLines({'restored': (range(212), range(212, 230))})
    for spec in (_spec(), _spec(solo=True, hold='unattended', prompt='go')):
      argv = _ride_session_launch(spec, earlier_launches=3, restored_lines=restored_lines).argv
      ((hook,),) = [entry['hooks'] for entry in _settings(argv)['hooks']['SessionStart']]
      *command, earlier, facts, restored = shlex.split(hook['command'])
      assert command == module_argv('bro.claude.session_start')
      assert int(earlier) == 3
      assert LaunchFacts.from_wire(json.loads(facts)) == FACTS
      assert RestoredLines.from_wire(json.loads(restored)) == restored_lines

  def test_a_summoning_solo_session_keeps_both_hook_kinds(self, monkeypatch, tmp_path):

    monkeypatch.setattr('bro.registry.create_bro', lambda name: _declaring(brash('git status')))
    publish(monkeypatch, targets=('reviewer',))
    argv = _ride_session_launch(
      _spec(bro='declaring', solo=True, hold='unattended', prompt='go'),
      brash_policy=tmp_path / 'brash-policy.json',
    ).argv

    hooks = _settings(argv)['hooks']
    assert [entry['matcher'] for entry in hooks['PreToolUse']] == ['Bash', 'Read']
    assert 'bro.claude.watch_waiter' in shlex.split(hooks['Stop'][0]['hooks'][0]['command'])

  def test_fast_mode_lands_in_settings(self):
    assert (
      _settings(_ride_session_launch(_spec(llm='anthropic:claude-opus-5-5,fast_mode=true')).argv)[
        'fastMode'
      ]
      is True
    )
    assert _settings(_ride_session_launch(_spec()).argv)['fastMode'] is False

  def test_status_line_lands_in_settings(self):
    status_line = _settings(_ride_session_launch(_spec()).argv)['statusLine']
    assert status_line['type'] == 'command'
    assert status_line['command'] == statusline_command()

  @pytest.mark.parametrize('selection', ['anthropic:claude-opus-5', 'anthropic:claude-opus-5-5'])
  def test_unset_provider_effort_leaves_claude_to_choose(self, selection):
    argv = _ride_session_launch(_spec(llm=selection)).argv
    assert '--effort' not in argv

  def test_effort_injected(self):
    argv = _ride_session_launch(_spec(llm='anthropic:claude-opus-5-5,effort=xhigh')).argv
    assert argv[argv.index('--effort') + 1] == 'xhigh'

  def test_a_named_model_is_passed_on(self):
    argv = _ride_session_launch(_spec(llm='anthropic:claude-opus-5-5')).argv
    assert argv[:2] == ['--model', 'claude-opus-5-5']

  def test_an_explicit_model_without_effort_is_passed_on(self):
    argv = _ride_session_launch(_spec(llm='anthropic:claude-opus-5')).argv
    assert argv[:2] == ['--model', 'claude-opus-5']

  @pytest.mark.parametrize('hold', ['unattended', 'detached', 'attended'])
  def test_boxed_non_guided_holds_skip_permissions(self, hold):
    argv = _ride_session_launch(_spec(hold=hold), isolation=Isolation.BOXED).argv
    assert _permission_mode(argv) == 'bypassPermissions'

  @pytest.mark.parametrize('hold', ['unattended', 'detached', 'attended'])
  def test_unboxed_non_guided_holds_run_auto_mode(self, hold):
    argv = _ride_session_launch(_spec(hold=hold), isolation=Isolation.UNBOXED).argv
    assert _permission_mode(argv) == 'auto'

  @pytest.mark.parametrize('isolation', list(Isolation))
  def test_the_guided_hold_preapproves_only_the_turn_end_tool(self, isolation):
    argv = _ride_session_launch(_spec(hold='guided'), isolation=isolation).argv
    assert _permission_mode(argv) == 'manual'
    allowed = argv.index('--allowedTools')
    assert argv[allowed + 1] == NO_REPLY_TOOL
    assert argv[allowed + 2].startswith('--')

  @pytest.mark.parametrize('hold', HOLDS)
  def test_boxed_settings_pre_answer_the_bypass_mode_dialog(self, hold):
    settings = _settings(_ride_session_launch(_spec(hold=hold), isolation=Isolation.BOXED).argv)
    assert settings['skipDangerousModePermissionPrompt'] is True
    assert 'permissions' not in settings

  @pytest.mark.parametrize('hold', HOLDS)
  def test_unboxed_settings_turn_bypass_mode_off(self, hold):
    settings = _settings(_ride_session_launch(_spec(hold=hold), isolation=Isolation.UNBOXED).argv)
    assert settings['permissions'] == {'disableBypassPermissionsMode': 'disable'}
    assert 'skipDangerousModePermissionPrompt' not in settings

  def test_mcp_config_covers_the_personas_namespaces(self):
    spec = _spec(bro='dev')
    argv = _ride_session_launch(spec).argv
    config = json.loads(argv[argv.index('--mcp-config') + 1])
    namespaces = _dev_persona_namespaces(spec.hold)
    # the service server's `banner` tool rides the `bro` namespace
    assert 'bro' in namespaces
    assert list(config['mcpServers']) == namespaces
    for namespace, entry in config['mcpServers'].items():
      assert entry['type'] == 'http'
      assert entry['url'] == f'http://127.0.0.1:1234/{namespace}'
      assert entry['headers'] == {'Authorization': 'Bearer tok'}
      assert entry['alwaysLoad'] is True

  def test_the_launch_config_is_the_sessions_only_mcp_source(self):
    argv = _ride_session_launch(_spec(bro='dev')).argv
    assert '--strict-mcp-config' in argv

  def test_a_resume_continues_its_session_before_the_prompt_tail(self):
    argv = _ride_session_launch(_spec(prompt='go'), resume_session='session-id').argv
    assert argv[-4:] == ['--resume', 'session-id', '--', 'go']

  def test_a_solo_resume_continues_its_session_in_print_mode_with_the_prompt(self):
    spec = _spec(solo=True, hold='unattended', prompt='why?')
    launch = _ride_session_launch(spec, resume_session='session-id')
    assert '-p' in launch.argv
    assert launch.argv[-2:] == ['--resume', 'session-id']
    assert launch.prompt == 'why?'

  def test_solo_adds_print_mode_to_the_full_session_composition(self):
    argv = _ride_session_launch(_spec(solo=True, hold='unattended', prompt='answer')).argv
    assert '-p' in argv
    assert '--permission-mode' in argv
    assert '--mcp-config' in argv
    assert '--append-system-prompt' in argv
    assert '--no-session-persistence' not in argv


def test_unknown_bro_raises():
  with pytest.raises(KeyError, match='unknown bro'):
    ride_claude_argv.build_claude_launch(
      _spec(bro='does-not-exist'),
      isolation=Isolation.BOXED,
      resume_session=None,
      endpoint=_ENDPOINT,
      brash_policy=None,
      activity_file=_ACTIVITY_FILE,
      plugin_dir=None,
      launch_facts=FACTS,
      earlier_launches=0,
      restored_lines=RestoredLines({}),
    )


def test_the_attribution_opt_out_lands_in_settings():
  launch = _ride_session_launch(_spec())
  assert _settings(launch.argv)['attribution'] == ride_claude_argv._ATTRIBUTION


def test_hooks_stay_on_over_a_repositorys_own_switch():
  settings = _settings(_ride_session_launch(_spec()).argv)
  assert ride_claude_argv.HOOKS_ON.items() <= settings.items()


def test_bundled_skills_stay_off_over_a_repositorys_own_settings():
  settings = _settings(_ride_session_launch(_spec()).argv)
  assert ride_claude_argv.NO_BUNDLED_SKILLS.items() <= settings.items()


def test_a_solo_session_streams_its_prompt_over_stdin():
  launch = _ride_session_launch(_spec(solo=True, hold='unattended', prompt='go'))

  assert launch.prompt == 'go'
  assert '--' not in launch.argv and 'go' not in launch.argv
  assert '-p' in launch.argv and '--verbose' in launch.argv
  for flag, value in (('--input-format', 'stream-json'), ('--output-format', 'stream-json')):
    assert launch.argv[launch.argv.index(flag) + 1] == value


def test_an_interactive_session_seeds_its_prompt_through_the_argv():
  launch = _ride_session_launch(_spec(prompt='hi'))

  assert launch.prompt is None
  assert launch.argv[-2:] == ['--', 'hi'] and '-p' not in launch.argv
