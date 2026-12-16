#!/usr/bin/env python
import json
import os
import re
import shlex
from datetime import UTC
from typing import cast

import pytest

import bro.brog.system as brog_system
import bro.workspace.paths as workspace_paths
import ride.cli as ride_cli
import ride.dive_in as dive_in
from bro.base import credentials
from bro.llm.providers import bind_recipe
from ride.harness import get_harness

UUID = '35ad38d8-5a6d-81ea-bce6-e4caf17ece7f'
HEX = '0123456789abcdef0123456789abcdef'
URL = f'https://tracker.example/tasks/my-task-{HEX}'
FRESH_SHA = 'a' * 40


def _parse_emitted(tokens: list[str]) -> dict:
  return ride_cli._parse(ride_cli.build_parser(), tokens)


def _workspace(tokens: list[str]) -> str:
  return tokens[tokens.index('--workspace') + 1]


def _brog_task(name: str = 'my task'):
  from bro.brog.model import Task

  return Task(
    id=UUID,
    name=name,
    status='open',
    url=URL,
    tags=[],
    project=None,
    blocked_by=[],
  )


@pytest.fixture
def fake_proj(monkeypatch, tmp_path, home_settings_file):
  home_settings_file.write_text(
    'default-bro = "bro-dev"\nharness = "claude"\n[llm]\nbro = "openai:gpt-5.6-terra"\nclaude = "anthropic:claude-opus-5"\n'
  )
  monkeypatch.setattr(workspace_paths, 'project_root', lambda: tmp_path)
  monkeypatch.setattr(dive_in, 'project_root', lambda: tmp_path)
  (tmp_path / 'pyproject.toml').write_text(
    '[tool.bro]\ndefault = "ignored-tree-bro"\nharness = "not-installed"\n'
  )
  monkeypatch.setattr(dive_in, '_fresh_origin_head', lambda _repo: FRESH_SHA)
  workspaces = workspace_paths.workspaces_dir()
  workspaces.mkdir(parents=True)
  return tmp_path


class TestLaunchCommand:
  """the emitted `ride along ...` command must parse cleanly under ride's parser."""

  @pytest.mark.parametrize(
    'kwargs',
    [
      {},
      {'forwarded': ['--unboxed']},
      {'forwarded': ['--unboxed', '--hold', 'guided']},
      {'message': 'do a thing', 'new': True},
    ],
  )
  def test_emitted_command_parses(self, kwargs, fake_proj, capsys):
    forwarded = kwargs.pop('forwarded', [])
    rc = dive_in.dive_in(forwarded=forwarded, dry_run=True, **kwargs)
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    assert tokens[0] == 'ride'
    # Parser.parse strips argv[0] as the program name, matching the console-script bridge.
    args = _parse_emitted(tokens)
    assert args['cmd'] == 'along'
    assert args['repo'] == str(fake_proj)
    assert len(args['workspace']) > 0

  @pytest.mark.parametrize('isolation', [[], ['--unboxed']])
  def test_an_omitted_hold_is_left_for_ride_along_to_resolve(self, isolation, fake_proj, capsys):
    rc = dive_in.main(['dive-in', '-n', *isolation])
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    args = _parse_emitted(tokens)
    assert args['hold'] is None
    assert args['unboxed'] == (len(isolation) > 0)

  def test_an_explicit_hold_is_forwarded(self, fake_proj, capsys):
    rc = dive_in.main(['dive-in', '-n', '--unboxed', '--hold', 'attended'])
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    args = _parse_emitted(tokens)
    assert args['hold'] == 'attended'

  def test_forwarded_flags_ride_verbatim(self, fake_proj, capsys, monkeypatch):
    monkeypatch.delenv('RIDE_BRO', raising=False)
    rc = dive_in.dive_in(forwarded=[], dry_run=True, bro='bro-dev')
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['bro'] == 'bro-dev'
    # ride owns the session theming (persona default, RIDE_BRO export); dive-in
    # must not preempt it
    assert 'RIDE_BRO' not in os.environ

  def test_harness_rides_the_forwarded_flags(self, fake_proj, capsys):
    rc = dive_in.main(['dive-in', '-n', '--harness', 'bro'])
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['harness'] == 'bro'


class TestConfiguration:
  def test_the_named_configuration_governs_the_prefetch_and_rides_the_forwarded_flags(
    self, fake_proj, capsys
  ):
    from bro.base import credentials, host_config

    (fake_proj / 'store').mkdir()
    rc = dive_in.main(
      ['dive-in', '-n', '--no-host-config', '--cred-store', str(fake_proj / 'store')]
    )
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['no_host_config'] and args['cred_store'] == str(fake_proj / 'store')
    assert host_config.file() is None and credentials.STORE_DIR == str(fake_proj / 'store')


class TestBaseRef:
  """an omitted --into resolves to origin's fresh HEAD; explicit values pass through."""

  def test_omitted_into_forwards_the_fetched_sha(self, fake_proj, capsys):
    rc = dive_in.main(['dive-in', '-n'])
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['into'] == FRESH_SHA

  def test_explicit_into_skips_the_fetch(self, fake_proj, capsys, monkeypatch):
    monkeypatch.setattr(dive_in, '_fresh_origin_head', lambda _repo: pytest.fail('must not fetch'))
    rc = dive_in.main(['dive-in', '-n', '--into', 'feature'])
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['into'] == 'feature'

  def test_unreachable_origin_falls_back_to_the_host_head(self, fake_proj, capsys, monkeypatch):
    monkeypatch.setattr(dive_in, '_fresh_origin_head', lambda _repo: None)
    rc = dive_in.main(['dive-in', '-n'])
    assert rc == 0
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['into'] is None


class TestNewMode:
  def test_without_seed_uses_spell_command(self, fake_proj, capsys):
    rc = dive_in.dive_in(forwarded=[], dry_run=True, new=True)
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    assert tokens[-1] == '[[fix --new ""]]'

  def test_seed_stays_inside_spell_command(self, fake_proj, capsys):
    rc = dive_in.dive_in(forwarded=[], dry_run=True, new=True, message='do a thing')
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    assert tokens[-1] == '[[fix --new do a thing]]'


class TestTaskMode:
  @pytest.fixture(autouse=True)
  def fake_backend(self, monkeypatch):
    monkeypatch.setattr(
      dive_in,
      '_task_system',
      lambda cred, grant, revoke, bro, harness, llm: object(),
    )

  def test_every_launch_picks_a_fresh_workspace_name(self, fake_proj, monkeypatch, capsys):
    monkeypatch.setattr(
      dive_in, '_prefetch_task', lambda system, ref: (_brog_task('My Task!'), 'task block')
    )
    rc = dive_in.dive_in(forwarded=[], dry_run=True, task=UUID)
    assert rc == 0
    name = _workspace(shlex.split(capsys.readouterr().out.strip()))
    assert re.fullmatch(r'my-task-[0-9a-f]{8}', name) is not None

  def test_empty_slug_falls_back_to_dive_in(self, fake_proj, monkeypatch, capsys):
    monkeypatch.setattr(
      dive_in, '_prefetch_task', lambda system, ref: (_brog_task('!!!'), 'task block')
    )
    rc = dive_in.dive_in(forwarded=[], dry_run=True, task=UUID)
    assert rc == 0
    name = _workspace(shlex.split(capsys.readouterr().out.strip()))
    assert re.fullmatch(r'dive-in-[0-9a-f]{8}', name) is not None

  def test_seeds_fix_with_the_original_ref(self, fake_proj, monkeypatch, capsys):
    monkeypatch.setattr(dive_in, '_prefetch_task', lambda system, ref: (_brog_task(), 'task block'))
    rc = dive_in.dive_in(forwarded=[], dry_run=True, task=URL)
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    prompt = tokens[-1]
    assert prompt.startswith(f'[[fix {URL}]]\n\ntask block')

  def test_prefetch_and_the_message_stay_outside_the_spell_command(
    self, fake_proj, monkeypatch, capsys
  ):
    monkeypatch.setattr(dive_in, '_prefetch_task', lambda system, ref: (_brog_task(), 'task block'))
    message = "isn't the access problem odd?"
    rc = dive_in.dive_in(
      forwarded=['--bro', 'bro-dev'],
      dry_run=True,
      task=URL,
      message=message,
    )
    assert rc == 0
    tokens = shlex.split(capsys.readouterr().out.strip())
    prompt = tokens[-1]
    assert prompt.startswith(f'[[fix {URL}]]\n\ntask block\n\n')
    assert prompt.endswith(f'\n\n{message}')

  def test_prefetch_binds_the_launch_scope_flags(self, fake_proj, monkeypatch, capsys):
    captured = {}

    def fake_task_system(cred, grant, revoke, bro, harness, llm):
      captured.update(
        cred=cred,
        grant=grant,
        revoke=revoke,
        bro=bro,
        harness=harness,
        llm=llm,
      )
      return object()

    monkeypatch.setattr(dive_in, '_task_system', fake_task_system)
    monkeypatch.setattr(dive_in, '_prefetch_task', lambda system, ref: (_brog_task(), 'task block'))
    argv = [
      'dive-in',
      '-n',
      '-t',
      UUID,
      '--cred',
      'brog+github',
      '--llm',
      'anthropic:claude-opus-5-5,effort=high',
    ]
    rc = dive_in.main([*argv, '--bro', 'dev'])
    assert rc == 0
    assert captured == {
      'cred': ['brog+github'],
      'grant': [],
      'revoke': [],
      'bro': 'dev',
      'harness': 'claude',
      'llm': 'anthropic:claude-opus-5-5,effort=high',
    }
    # the flags still ride into the forwarded `ride along` untouched
    args = _parse_emitted(shlex.split(capsys.readouterr().out.strip()))
    assert args['cred'] == ['brog+github']
    assert args['grant'] is None
    assert args['revoke'] is None
    assert args['llm'] == 'anthropic:claude-opus-5-5,effort=high'

  def test_a_malformed_llm_selection_is_a_cli_error(self, fake_proj, capsys):
    with pytest.raises(SystemExit):
      dive_in.main(['dive-in', '-n', '-t', UUID, '--llm', '::ludicrous'])
    assert 'ludicrous' in capsys.readouterr().err

  def test_a_preset_name_is_refused(self, fake_proj, monkeypatch, capsys):
    import json

    config = fake_proj / 'bro.json'
    config.write_text(json.dumps({'llm': {'broken': None}}))
    monkeypatch.setattr('bro.base.host_config.HOST_CONFIG_FILE', str(config))
    with pytest.raises(SystemExit):
      dive_in.main(['dive-in', '-n', '-t', UUID, '--llm', 'broken'])
    assert 'broken' in capsys.readouterr().err

  def test_a_scope_failure_fails_before_any_launch(self, fake_proj, monkeypatch, capsys):
    from ride.scope import LaunchScopeError

    def bad_override(cred, grant, revoke, bro, harness, llm):
      raise LaunchScopeError("cannot grant 'brog': already in the scoped credential set")

    monkeypatch.setattr(dive_in, '_task_system', bad_override)
    rc = dive_in.dive_in(forwarded=[], dry_run=True, task=UUID, grant=['brog'])
    assert rc == 1
    assert capsys.readouterr().out == ''

  def test_a_scope_failure_inside_the_prefetch_fails_before_any_launch(
    self, fake_proj, monkeypatch, capsys
  ):
    # the backend re-reads its config per operation, so the read can fail inside
    # the prefetch itself
    from ride.scope import LaunchScopeError

    def unreadable(system, ref):
      raise LaunchScopeError("secret 'brog' is not valid json")

    monkeypatch.setattr(dive_in, '_prefetch_task', unreadable)
    rc = dive_in.dive_in(forwarded=[], dry_run=True, task=UUID)
    assert rc == 1
    assert capsys.readouterr().out == ''

  def test_focus_flag_is_rejected(self):
    with pytest.raises(SystemExit):
      dive_in.main(['dive-in', '--focus'])

  def test_resume_flag_is_rejected(self):
    with pytest.raises(SystemExit):
      dive_in.main(['dive-in', '--resume', '-t', UUID])


class TestTaskSystem:
  @pytest.fixture(autouse=True)
  def default_bro(self, home_settings_file):
    home_settings_file.write_text(
      'default-bro = "bro-dev"\n[llm]\nbro = "openai:gpt-5.6-terra"\nclaude = "anthropic:claude-opus-5"\n'
    )

  """the prefetch backend reads `brog` through the launch's own scope binding."""

  @pytest.mark.parametrize('harness,llm', [('claude', None), ('bro', 'openai:gpt-7+passthrough')])
  def test_real_scope_view_reads_selected_brog_and_reference_targets(
    self, fake_proj, monkeypatch, harness, llm
  ):
    store = fake_proj / 'store'
    material = store / credentials.MATERIAL_DIR
    material.mkdir(parents=True)
    (material / 'brog+github.cred').write_text(
      json.dumps({'backend': 'github', 'token': {'$cred': 'github'}, 'repo': 'owner/repo'})
    )
    (material / 'github+reviewer.cred').write_text('reviewer-token')
    (material / 'claude_code.cred').write_text('claude-token')
    (material / 'openai.cred').write_text('{"api_key":"fixture-key"}')
    config = fake_proj / 'bro.json'
    config.write_text(
      json.dumps(
        {
          'homes': {
            'test-home': {
              'creds': ['brog+github', 'github+reviewer'],
            }
          }
        }
      )
    )
    monkeypatch.setattr(credentials, 'STORE_DIR', str(store))
    monkeypatch.setattr('bro.base.host_config.HOST_CONFIG_FILE', str(config))
    captured = {}

    def build_system(read_config):
      captured.update(read_config())
      return 'task-system'

    monkeypatch.setattr(brog_system, 'build_system', build_system)

    system = dive_in._task_system([], [], [], 'bro-dev', harness, llm)

    assert system == 'task-system'
    assert captured == {'backend': 'github', 'token': 'reviewer-token', 'repo': 'owner/repo'}

  def test_real_scope_view_rejects_a_picked_absent_name(self, fake_proj, monkeypatch):
    store = fake_proj / 'store'
    material = store / credentials.MATERIAL_DIR
    material.mkdir(parents=True)
    (material / 'github.cred').write_text('github-token')
    (material / 'claude_code.cred').write_text('claude-token')
    monkeypatch.setattr(credentials, 'STORE_DIR', str(store))

    with pytest.raises(
      dive_in.LaunchScopeError,
      match='required credential instances are missing:.*brog',
    ):
      dive_in._task_system(
        ['brog+missing'],
        [],
        [],
        'bro-dev',
        'claude',
        None,
      )

  def _fake_wiring(self, monkeypatch, calls: dict, read=None):
    class FakeStore:
      def get_json(self, name):
        calls['read'] = name
        if read is not None:
          return read()
        return {'backend': 'github', 'token': 't', 'repo': 'owner/repo'}

    def fake_scoped_secrets(bro_name, surface, *, recipe, cred, grant, revoke):
      calls['scoped'] = (bro_name, surface, cred, grant, revoke)
      calls['recipe'] = recipe
      return 'base-scope'

    monkeypatch.setattr(dive_in, 'scoped_secrets', fake_scoped_secrets)
    monkeypatch.setattr(
      dive_in,
      'launch_recipe',
      lambda driver, bro, llm: bind_recipe(
        llm or ('openai:gpt-5.6-terra' if driver.name == 'bro' else 'anthropic:claude-opus-5')
      ),
    )

    def fake_view(scoped):
      calls['view'] = scoped
      return FakeStore()

    monkeypatch.setattr(dive_in, 'launch_view_store', fake_view)

  def test_reads_brog_through_the_launch_view(self, monkeypatch):
    import bro.brog.github as brog_github
    from bro.claude.harness import CLAUDE

    calls: dict = {}
    self._fake_wiring(monkeypatch, calls)
    system = dive_in._task_system(['brog+github'], [], [], None, 'claude', None)
    assert calls['scoped'] == (
      'bro-dev',
      CLAUDE.scope_recipe(),
      ['brog+github'],
      [],
      [],
    )
    assert calls['view'] == 'base-scope'
    assert calls['read'] == 'brog'
    assert isinstance(system, brog_github.System)

  def test_an_explicit_bro_wins_over_the_default(self, monkeypatch):
    from bro.claude.harness import CLAUDE

    calls: dict = {}
    self._fake_wiring(monkeypatch, calls)
    dive_in._task_system([], [], [], 'dev', 'claude', None)
    assert calls['scoped'] == ('dev', CLAUDE.scope_recipe(), [], [], [])

  def test_bro_harness_scopes_the_native_recipe(self, monkeypatch):
    bro_recipe = get_harness('bro').scope_recipe()

    calls: dict = {}
    self._fake_wiring(monkeypatch, calls)
    dive_in._task_system([], [], [], None, 'bro', None)
    assert calls['scoped'] == ('bro-dev', bro_recipe, [], [], [])

  def test_the_prefetch_scope_follows_the_settled_recipe(self, monkeypatch, tmp_path):
    import json

    config = tmp_path / 'bro.json'
    config.write_text(
      json.dumps(
        {
          'homes': {
            'test-home': {
              'bros': {'bro-dev': {'llm': {'bro': 'openai:gpt-6.1-sol,reasoning_effort=xhigh'}}}
            }
          }
        }
      )
    )
    monkeypatch.setattr('bro.base.host_config.HOST_CONFIG_FILE', str(config))
    calls: dict = {}
    from ride.scope import launch_recipe

    self._fake_wiring(monkeypatch, calls)
    monkeypatch.setattr(dive_in, 'launch_recipe', launch_recipe)
    dive_in._task_system([], [], [], None, 'bro', 'openai:gpt-6.1-sol,reasoning_effort=low')
    assert calls['recipe'] == bind_recipe('openai:gpt-6.1-sol,reasoning_effort=low')

  def test_a_malformed_config_names_the_launch(self, monkeypatch):
    from ride.scope import LaunchScopeError

    def malformed():
      raise ValueError("secret 'brog' is not valid json")

    self._fake_wiring(monkeypatch, {}, read=malformed)
    with pytest.raises(LaunchScopeError, match='not valid json'):
      dive_in._task_system([], [], [], None, 'claude', None)

  def test_an_unresolvable_brog_names_the_launch(self, monkeypatch):
    from bro.base import credentials
    from ride.scope import LaunchScopeError

    def unresolvable():
      raise credentials.SecretNotFound('brog')

    self._fake_wiring(monkeypatch, {}, read=unresolvable)
    with pytest.raises(LaunchScopeError, match="secret 'brog' not found"):
      dive_in._task_system([], [], [], None, 'claude', None)

  def test_the_backends_own_re_read_names_the_launch(self, monkeypatch):
    from ride.scope import LaunchScopeError

    broken: list[bool] = []

    def read():
      if len(broken) > 0:
        raise ValueError("secret 'brog' is not valid json")
      return {'backend': 'github', 'token': 't', 'repo': 'owner/repo'}

    providers: list = []

    def capture(provider, **_):
      providers.append(provider)

    self._fake_wiring(monkeypatch, {}, read=read)
    monkeypatch.setattr(brog_system, 'build_system', capture)
    dive_in._task_system([], [], [], None, 'claude', None)
    broken.append(True)
    with pytest.raises(LaunchScopeError, match='not valid json'):
      providers[0]()


class TestPrefetchTask:
  def test_returns_task_and_embeds_metadata_description_and_comments(self):
    from datetime import datetime

    from bro.brog.model import Comment, Project, Task

    task = Task(
      id=UUID,
      name='my task',
      status='open',
      url=URL,
      tags=['infra'],
      project=Project(id='project-1', name='proj', summary='the project'),
      blocked_by=[],
    )

    class FakeSystem:
      def get_task(self, task_ref):
        assert task_ref == URL
        return task

      def get_task_description(self, task_id):
        assert task_id == UUID
        return '## Goal\nDo the thing.'

      def get_task_comments(self, task_id):
        assert task_id == UUID
        return [
          Comment(
            topic='plan',
            author='bro-dev',
            timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            body='the plan',
          )
        ]

    got, block = dive_in._prefetch_task(cast(brog_system.System, FakeSystem()), URL)
    assert got is task
    # description embedded verbatim
    assert '## Goal\nDo the thing.' in block
    # metadata embedded as json, nested project included
    assert '"status": "open"' in block
    assert '"name": "proj"' in block
    # comments embedded as json, datetimes stringified
    assert '"topic": "plan"' in block
    assert '2026-01-01 12:00:00+00:00' in block


@pytest.mark.parametrize('layer', ['launch', 'project', 'host', 'absent'])
def test_harness_resolution_precedes_task_prefetch(
  fake_proj, monkeypatch, caplog, capsys, layer, home_settings_file
):
  from bro.base import host_config

  home_settings_file.write_text(
    'default-bro = "bro-dev"\n' + ('harness = "bro"\n' if layer == 'project' else '')
  )
  project = fake_proj / 'pyproject.toml'
  project.write_text(
    '[tool.bro]\ndefault = "bro-dev"\n' + ('harness = "bro"\n' if layer == 'project' else '')
  )
  host = fake_proj / 'host.json'
  host.write_text(
    json.dumps({'defaults': {'harness': 'bro'}} if layer in ('project', 'host') else {})
  )
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(host))
  seen = []
  monkeypatch.setattr(dive_in, '_task_system', lambda *args: seen.append(args[4]))
  monkeypatch.setattr(dive_in, '_prefetch_task', lambda *_: (_brog_task(), 'task block'))
  flags = ['--harness', 'bro'] if layer == 'launch' else []
  result = dive_in.main(['dive-in', '-n', '--task', UUID, *flags])
  if layer == 'absent':
    assert result == 1
    assert seen == []
    assert capsys.readouterr().out == ''
    assert 'no harness for bro-dev: pass --harness' in caplog.text
  else:
    assert result == 0
    assert seen == ['bro']


def test_an_uninstalled_harness_refuses_dive_in_before_prefetch(fake_proj, monkeypatch, caplog):
  monkeypatch.setattr(dive_in, '_task_system', lambda *_: pytest.fail('prefetch must not start'))
  assert dive_in.main(['dive-in', '-n', '--task', UUID, '--harness', 'not-installed']) == 1
  assert 'not-installed' in caplog.text
