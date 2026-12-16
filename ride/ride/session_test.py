import contextlib
import dataclasses
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

import bro.claude.harness as claude_harness
import ride.bro_worker
import ride.repo_attachment as repo_attachment
import ride.root
import ride.runtime_bundle as runtime_bundle_module
import ride.scope
import ride.session as ride_session
from bro.authority.patterns import Descriptor
from bro.authority.records import dump_request, dump_values
from bro.authority.rules import Request
from bro.base import credentials, host_config
from bro.bro import BaseBro
from bro.broker.execution import LocalExecution, WorkerEnded
from bro.broker.spawn import ChildHandle
from bro.llm.providers import bind_recipe
from bro.monitor import trail_pointer, workspace_party_dir, workspace_session_dir
from bro.workspace.human import HUMAN_EMAIL_ENV, HUMAN_NAME_ENV
from bro.workspace.launch_facts_test_helper import FACTS
from bro.workspace.paths import (
  CONTAINER_PARTY_DIR,
  CONTAINER_SESSION_DIR,
  CONTAINER_TRAILS_ROOT,
  TRAILS_ROOT_ENV,
  ride_trails_dir,
  workspace_dir,
)
from bro.workspace.settings import HomeSettings
from ride import pending_launch
from ride.attachments import AttachmentRequest
from ride.authority_test_helper import mission, reading, root_authority
from ride.bro_worker import pending_bro
from ride.flags import Sources
from ride.repo_attachment import repository_attachment
from ride.repository import Repository
from ride.runtime_bundle import RuntimeBundle, RuntimeBundleError
from ride.scope import ScopedSecrets
from ride.session_worker import session_started
from ride.workspace.docker import ContainerRuntime, ContainerRuntimeResolver
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace


@pytest.fixture(autouse=True)
def isolated_environ():
  """start_session exports session facts (RIDE_COMMAND, RIDE_WORKSPACE) into
  the live process environment; snapshot-restore it so
  no test here leaks them into the rest of the suite."""
  with patch.dict(os.environ, {}, clear=False):
    yield


def _spec(
  *,
  name: str = 'w',
  isolation: Isolation = Isolation.BOXED,
  drop: bool = False,
  no_trails: bool = False,
  hold: str = 'attended',
  cred: Optional[list[str]] = None,
  grant: Optional[list[str]] = None,
  revoke: Optional[list[str]] = None,
  llm: Optional[str] = None,
  solo: bool = False,
  resume: bool = False,
  into: Optional[str] = None,
  bro: Optional[str] = None,
  prompt: Optional[str] = None,
  env: Optional[dict[str, str]] = None,
) -> ride_session.SessionSpec:
  resolved_bro = bro if bro is not None else 'bro-dev'
  spec = ride_session.SessionSpec(
    name=name,
    repo=str(Path.cwd()),
    harness='claude',
    workspace_pinned=True,
    isolation=isolation,
    drop=drop,
    no_trails=no_trails,
    hold=hold,
    cred=cred if cred is not None else [],
    grant=grant if grant is not None else [],
    revoke=revoke if revoke is not None else [],
    llm=llm,
    resolved_recipe={
      'recipe': bind_recipe(llm or 'anthropic:claude-opus-5').dump(),
      'source': '--llm',
    },
    solo=solo,
    resume=resume,
    into=into,
    bro=resolved_bro,
    prompt=prompt,
    subject=prompt,
    env=env if env is not None else {},
  )
  source = reading()
  from ride.authority_launch import request
  from ride.bro_worker import BroType

  requested, _ = request(
    BroType,
    {
      'target': resolved_bro,
      'harness': spec.harness,
      'placement': spec.isolation.value,
      'hold': spec.hold,
      'timeout': None,
      'grant': spec.grant,
      'revoke': spec.revoke,
      'pass': spec.cred,
      **({'llm': llm} if llm is not None else {}),
    },
    source,
    source.operator(),
    forward=False,
  )
  return replace(spec, authority_request=dump_request(requested, Descriptor('bro', {})))


def _resume(
  name: str = 'w',
  *,
  cred: Optional[list[str]] = None,
  grant: Optional[list[str]] = None,
  revoke: Optional[list[str]] = None,
) -> int:
  return ride_session.resume_session(
    name,
    cred=cred if cred is not None else [],
    grant=grant if grant is not None else [],
    revoke=revoke if revoke is not None else [],
  )


def _materialize_store(_store, directory: Path) -> Path:
  """The empty scoped store a host launch materializes."""
  directory.mkdir(parents=True, exist_ok=True)
  (directory / credentials.STORE_FILE).write_text('{"defaults": [], "sources": {}}')
  return directory


def _scoped_store() -> dict[str, bytes]:
  """a hydrated scope with no secret in it — the registry file `build_scoped_store`
  always emits, and nothing else."""
  return {credentials.STORE_FILE: b'{"defaults": [], "sources": {}}'}


def _launch_scope(**overrides) -> ride_session.ScopedLaunch:
  base = {
    'scoped': ScopedSecrets({'github'}, set()),
    **root_authority(mission()),
    'store': _scoped_store(),
  }
  base.update(overrides)
  return ride_session.ScopedLaunch(**base)


def _workspace(tmp_path, kind: Isolation = Isolation.BOXED) -> Workspace:
  return Workspace.ensure('w', (repository_attachment(tmp_path, 'w'),), kind)


def _prepared_container_environment(launch) -> dict[str, str]:
  from ride.workspace.docker import prepare_container

  with patch('ride.workspace.docker._create_container', return_value='container') as create:
    assert prepare_container(launch) == 'container'
  argv = create.call_args.args[0]
  environment = {}
  for index, argument in enumerate(argv[:-1]):
    if argument == '-e':
      key, separator, value = argv[index + 1].partition('=')
      environment[key] = value if separator else os.environ[key]
  return environment


def _runtime_bundle(tmp_path) -> RuntimeBundle:
  root = tmp_path / ('a' * 64)
  (root / 'host' / 'venv' / 'bin').mkdir(parents=True, exist_ok=True)
  (root / 'host' / 'bin').mkdir(exist_ok=True)
  (root / 'host' / '.complete').touch()
  ride = root / 'host' / 'venv' / 'bin' / 'ride'
  ride.touch()
  ride.chmod(0o755)
  for command in ('broker', 'summon'):
    binary = shutil.which(command)
    assert binary is not None
    destination = root / 'host' / 'bin' / command
    if not destination.exists():
      destination.symlink_to(binary)
  return RuntimeBundle(root, '3.12')


@pytest.fixture(autouse=True)
def configured_project(monkeypatch, tmp_path):
  monkeypatch.chdir(tmp_path)
  monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'state'))
  # a launch reads the human it credits out of git; without this the operator's
  # own configured identity would decide what these launches carry
  monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'gitconfig'))
  monkeypatch.setenv('GIT_CONFIG_SYSTEM', str(tmp_path / 'gitconfig-system'))

  @contextlib.contextmanager
  def resolved_runtime_bundle(reference=None):
    yield _runtime_bundle(tmp_path)

  monkeypatch.setattr(ride_session, 'resolve_runtime_bundle', resolved_runtime_bundle)
  monkeypatch.setattr(ride_session, 'reexec_from_runtime', lambda _reference, _argv: None)


class _Replaced(Exception):
  """the fake re-exec: the process image was replaced."""


def _fake_credentials(secrets, optional_secrets):
  def scoped(mission, *, recording=True):
    values = mission.descriptor.values
    dropped = values.get('drop', frozenset())
    kinds = (set(secrets) | set(optional_secrets) | values.get('add', frozenset())) - dropped
    selection = {
      name.removeprefix('cred.'): value
      for name, value in values.items()
      if name.startswith('cred.')
    }
    kinds.update(
      name.removeprefix('cred.') for name in mission.request.values if name.startswith('cred.')
    )
    selection = {name: value for name, value in selection.items() if name in kinds and value != ''}
    optional = kinds & optional_secrets
    return ScopedSecrets(kinds - optional, optional, selection)

  return scoped


class _ContainerHarness:
  """patches for driving start_session through the container path without docker,
  bro imports, or git side effects."""

  def __init__(
    self,
    secrets: Optional[set[str]] = None,
    optional_secrets: Optional[set[str]] = None,
    sources: Optional[Sources] = None,
  ):
    self.secrets = secrets if secrets is not None else {'github'}
    self.optional_secrets = optional_secrets if optional_secrets is not None else set()
    self.sources = sources if sources is not None else Sources()
    self.run_started_party = MagicMock(return_value=0)

  def _commit(self, root, token, spec):
    from ride.authority_launch import mission_view, request
    from ride.bro_worker import BroType

    source = reading()
    requested, _ = request(
      BroType,
      {
        'target': spec.bro,
        'harness': spec.harness,
        'placement': spec.isolation.value,
        'hold': spec.hold,
      },
      source,
      source.operator(),
      forward=False,
    )
    record = source.rules.start(requested, source.operator(), source)
    return {
      **mission_view(record),
      'request': dump_request(requested, record.descriptor),
      'required': list(self.secrets),
      'optional': list(self.optional_secrets),
      'resolved_recipe': spec.resolved_recipe,
      'attachable': source.installation.bro(spec.bro).attachable,
      'sources': dataclasses.asdict(self.sources),
      'commit': 'commit-' + token,
    }

  def _run_started_party(self, prepare, workspace, **kwargs):
    with prepare() as launch:
      return self.run_started_party(launch, workspace, **kwargs)

  def __enter__(self):
    self._patches = [
      patch.dict('os.environ', {}, clear=False),
      patch('ride.session.find_container_id', return_value=None),
      patch('ride.session.run_started_party', side_effect=self._run_started_party),
      patch(
        'ride.session.credentials_for',
        side_effect=_fake_credentials(self.secrets, self.optional_secrets),
      ),
      patch('bro.claude.harness.CLAUDE.preflight_auth', return_value=None),
      patch('ride.scope.credentials.build_scoped_store', return_value=({}, frozenset())),
      patch('bro.claude.harness.container_claude_state', return_value=([], {})),
      patch('ride.workspace.model.BoxedWorkspace.remove'),
      patch('ride.session._print_resume_hint'),
      patch('ride.session.ConfigurationSnapshot.take', side_effect=lambda: reading()),
      patch('ride.session.local_trails_mounts', return_value=()),
      patch(
        'ride.workspace.docker.ContainerRuntimeResolver.resolve',
        return_value=ContainerRuntime('runtime-image', 'bundle-hash'),
      ),
      patch('ride.repo_attachment.rev_parse_commit', return_value='headsha'),
      patch('ride.repo_attachment.ensure_clone'),
      patch('ride.operator.commit_launch', side_effect=self._commit),
      patch(
        'ride.operator.claim_launch',
        side_effect=lambda root, token, commit, workspace: pending_launch.claim(
          token, workspace=workspace
        ),
      ),
    ]
    entered = [p.__enter__() for p in self._patches]
    self.env = entered[0]
    self.env.pop('RIDE_BRO', None)
    self.preflight_auth = entered[4]
    self.build_scoped_store = entered[5]
    self.container_claude_state = entered[6]
    self.remove_workspace = entered[7]
    self.credentials_for = entered[3]
    self.take_reading = entered[9]
    self.local_trails_mounts = entered[10]
    return self

  def __exit__(self, *exception):
    for p in reversed(self._patches):
      p.__exit__(*exception)
    return False


class TestRuntimeBundle:
  def test_resolution_failure_precedes_workspace_creation(self, monkeypatch, tmp_path, caplog):
    @contextlib.contextmanager
    def fail_resolution():
      raise RuntimeBundleError('unclassifiable installation')
      yield

    monkeypatch.setattr(ride_session, 'resolve_runtime_bundle', fail_resolution)

    assert ride_session.start_session(_spec(name='fresh')) == 1
    assert 'unclassifiable installation' in caplog.text
    assert not workspace_dir('fresh').exists()

  def test_the_launch_reexecs_from_the_held_bundle_before_any_workspace(
    self, monkeypatch, tmp_path
  ):
    events = []
    monkeypatch.setattr(
      RuntimeBundle, 'materialize_host', lambda bundle: events.append(('materialize', bundle.root))
    )

    def replaced(reference, argv):
      events.append(('reexec', reference, argv))
      raise _Replaced

    monkeypatch.setattr(ride_session, 'reexec_from_runtime', replaced)
    spec = _spec(name='fresh')

    with pytest.raises(_Replaced):
      ride_session.start_session(spec)

    bundle = _runtime_bundle(tmp_path)
    assert events == [('materialize', bundle.root), ('reexec', bundle.hash, spec.to_command_argv())]
    assert not workspace_dir('fresh').exists()

  def test_recorded_runtime_is_read_without_loading_the_session_spec(self, tmp_path):
    workspace = _workspace(tmp_path, Isolation.UNBOXED)
    workspace.resume_file.write_text(json.dumps({'runtime_bundle': '/runtime', 'future': 'shape'}))
    assert ride_session.recorded_runtime_reference('w') == '/runtime'

  def test_resume_reexec_carries_only_the_command_scope_overrides(self, monkeypatch, tmp_path):
    workspace = _workspace(tmp_path)
    ride_session.record_resume_spec(
      workspace,
      _spec(
        cred=['brog+github'],
        grant=['github', '@bro', 'bro.placement=boxed'],
        revoke=['openai'],
      ),
    )
    calls = []

    def replaced(reference, argv):
      calls.append((reference, argv))
      raise _Replaced

    monkeypatch.setattr(ride_session, 'reexec_from_runtime', replaced)
    with pytest.raises(_Replaced):
      _resume(
        cred=['trails+write'],
        grant=['openai', '@dev'],
        revoke=['github', 'bro.placement=boxed'],
      )

    bundle = _runtime_bundle(tmp_path)
    assert calls == [
      (
        bundle.hash,
        [
          'ride',
          'resume',
          '--cred',
          'trails+write',
          '--grant',
          'openai',
          '--grant',
          '@dev',
          '--revoke',
          'github',
          '--revoke',
          'bro.placement=boxed',
          'w',
        ],  # fmt: skip
      )
    ]


class TestGrantRevoke:
  def test_start_session_applies_grant_and_revoke(self):
    with _ContainerHarness(secrets={'brog', 'trails', 'github'}) as h:
      rc = ride_session.start_session(_spec(drop=True, grant=['aws'], revoke=['brog']))
    assert rc == 0
    launch = h.run_started_party.call_args.args[0]
    assert 'aws' in launch.secrets
    assert 'brog' not in launch.secrets

  def test_start_session_cred_replaces_a_credential_instance(self):
    with _ContainerHarness(secrets={'brog', 'github'}) as harness:
      rc = ride_session.start_session(_spec(drop=True, cred=['brog+github']))
    assert rc == 0
    launch = harness.run_started_party.call_args.args[0]
    assert launch.secrets == {'brog', 'github'}
    assert launch.credential_selection['brog'] == 'github'

  def test_start_session_can_revoke_an_optional_secret(self):
    with _ContainerHarness(optional_secrets={'openai'}) as harness:
      rc = ride_session.start_session(_spec(drop=True, revoke=['openai']))
    assert rc == 0
    launch = harness.run_started_party.call_args.args[0]
    assert launch.optional_secrets == set()

  def test_missing_secret_fails_cleanly_before_container_launch(self, caplog):
    with _ContainerHarness() as harness:
      harness.build_scoped_store.side_effect = credentials.SecretNotFound('github')
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 1
    assert harness.run_started_party.call_count == 0
    assert 'github' in caplog.text

  def test_missing_setup_token_has_actionable_container_error(self, caplog):
    with _ContainerHarness() as harness:
      harness.preflight_auth.return_value = (
        'claude_code secret not resolvable — mint and store one with `claude-setup-token`'
      )
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 1
    assert harness.run_started_party.call_count == 0
    assert 'mint and store one with `claude-setup-token`' in caplog.text

  def test_start_session_grant_already_present_is_harmless(self):
    with _ContainerHarness() as harness:
      code = ride_session.start_session(_spec(drop=True, grant=['github']))
    assert code == 0
    assert harness.run_started_party.call_args.args[0].secrets == {'github'}


class TestNoTrails:
  """The neutral recording need, environment switch, and trails mounts."""

  def test_no_trails_removes_the_recording_need(self):
    with _ContainerHarness() as harness:
      assert ride_session.start_session(_spec(drop=True, no_trails=True)) == 0
    assert harness.local_trails_mounts.call_count == 0

  def test_no_trails_disables_recording_and_binds_no_trails_root(self):
    with _ContainerHarness() as h:
      assert ride_session.start_session(_spec(drop=True, no_trails=True)) == 0
    launch = h.run_started_party.call_args.args[0]
    assert launch.env['TRAILS_DISABLED'] == '1'
    assert h.local_trails_mounts.call_count == 0

  def test_recording_stays_on_by_default(self):
    with _ContainerHarness() as h:
      assert ride_session.start_session(_spec(drop=True)) == 0
    launch = h.run_started_party.call_args.args[0]
    assert 'TRAILS_DISABLED' not in launch.env
    assert h.local_trails_mounts.call_count == 1


def _configure_human(tmp_path, name='Ada Lovelace', email='ada@example.com'):
  (tmp_path / 'gitconfig').write_text(f'[user]\n\tname = {name}\n\temail = {email}\n')


class TestHumanIdentity:
  """the human a session credits travels with its launch: a container carries
  none of the host's git configuration to read it back from."""

  def test_container_launch_carries_the_attachments_human(self, tmp_path):
    _configure_human(tmp_path)
    with _ContainerHarness() as harness:
      assert ride_session.start_session(_spec(drop=True)) == 0
      environment = _prepared_container_environment(harness.run_started_party.call_args.args[0])
    assert environment[HUMAN_NAME_ENV] == 'Ada Lovelace'
    assert environment[HUMAN_EMAIL_ENV] == 'ada@example.com'

  def test_a_detached_launch_carries_no_human(self, tmp_path):
    _configure_human(tmp_path)
    with _ContainerHarness() as harness:
      assert ride_session.start_session(replace(_spec(drop=True), repo=None)) == 0
      environment = _prepared_container_environment(harness.run_started_party.call_args.args[0])
    assert HUMAN_NAME_ENV not in environment
    assert HUMAN_EMAIL_ENV not in environment


class TestDetachedSession:
  def test_container_launch_records_no_attachment_or_branch(self):
    spec = replace(_spec(drop=False), repo=None)
    with _ContainerHarness() as harness:
      assert ride_session.start_session(spec) == 0
      assert 'RIDE_REPO' not in os.environ
      assert '--repo' not in os.environ['RIDE_COMMAND']
    workspace = Workspace.open('w')
    assert not workspace.attachments
    launch = harness.run_started_party.call_args.args[0]
    assert '--repo' not in launch.command
    assert launch.base_ref is None

  def test_into_is_refused_without_an_attachment(self, caplog):
    spec = replace(_spec(into='feature'), repo=None)
    with _ContainerHarness() as harness:
      assert ride_session.start_session(spec) == 1
    assert '--into requires --repo' in caplog.text
    harness.run_started_party.assert_not_called()

  def test_an_unattachable_bro_refuses_an_attachment(self, caplog, register_test_bros):
    register_test_bros(_Reader)
    with _ContainerHarness() as harness:
      assert ride_session.start_session(_spec(name='fresh', bro='reader')) == 1
    assert 'reader is not attachable; drop --repo' in caplog.text
    harness.run_started_party.assert_not_called()
    assert not workspace_dir('fresh').exists()

  def test_unboxed_launch_uses_a_plain_directory_and_skips_project_setup(self, tmp_path):
    spec = replace(_spec(isolation=Isolation.UNBOXED), repo=None)
    workspace = Workspace.create('detached-host', (), Isolation.UNBOXED)
    harness = MagicMock()
    with (
      patch('ride.session.get_harness', return_value=harness),
      patch('ride.repo_attachment.ensure_clone') as ensure_worktree,
      patch('ride.session.materialize_scoped_store', new=_materialize_store),
    ):
      launch = ride_session.started_party_launch(
        spec,
        workspace,
        None,
        _launch_scope(),
        runtime_bundle=_runtime_bundle(tmp_path),
        container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
        env={},
        credential_directory=workspace.path / 'credentials',
        install_directory=workspace.path / 'environment',
      )
    assert isinstance(launch, ride_session.ProcessLaunch)
    assert workspace.tree.is_dir()
    ensure_worktree.assert_not_called()


class TestContainerCommand:
  def test_command_is_the_in_place_invocation(self):
    # the docker command is the same do-ride executable unboxed isolation spawns; the
    # argv/MCP/spell-delivery work happens inside the container, next to claude
    with _ContainerHarness() as h:
      rc = ride_session.start_session(
        _spec(
          drop=True,
          bro='dev',
          llm='anthropic:claude-opus-5-5,effort=xhigh,fast_mode=true',
          prompt='go',
        )
      )
    assert rc == 0
    command = h.run_started_party.call_args.args[0].command
    assert command == [
      'do-ride', 'along', '--workspace', 'w', '--harness', 'claude', '--attachment', json.dumps(repository_attachment(Path(str(Path.cwd())), 'w').dump()),
      '--hold', 'attended', '--', 'dev', 'go',
    ]  # fmt: skip

  def test_bro_carried_in_command_and_stamped_into_the_container_env(self):
    spec = _spec(drop=True, bro='dev')
    with _ContainerHarness() as h:
      rc = ride_session.start_session(spec)
    assert rc == 0
    command = h.run_started_party.call_args.args[0].command
    assert command == [
      'do-ride',
      'along',
      '--workspace',
      'w',
      '--harness',
      'claude',
      '--attachment',
      json.dumps(repository_attachment(Path(str(Path.cwd())), 'w').dump()),
      '--hold',
      'attended',
      '--',
      'dev',
    ]
    # RIDE_BRO themes the whole container (ride exec shells), set explicitly in the
    # container env — never forwarded from the launcher's environment
    launch = h.run_started_party.call_args.args[0]
    assert launch.env['RIDE_BRO'] == 'dev'
    assert launch.env['RIDE_ISOLATION'] == 'boxed'
    assert launch.attachments[0].fields['branch'] == 'workspace-w'
    assert launch.base_ref == 'headsha'
    assert launch.env['RIDE_COMMAND'] == spec.ride_command

  def test_env_additions_are_the_containers_own_lowest_layer(self):
    spec = _spec(drop=True, bro='dev', env={'IS_SANDBOX': '1', 'RIDE_BRO': 'impostor'})
    with _ContainerHarness() as h:
      assert ride_session.start_session(spec) == 0
    launch = h.run_started_party.call_args.args[0]
    assert launch.additions == spec.env
    assert 'IS_SANDBOX' not in launch.env
    assert launch.env['RIDE_BRO'] == 'dev'
    # the party's children carry the same additions
    assert h.run_started_party.call_args.kwargs['session_env'] == spec.env

  def test_the_trails_root_is_the_launchs_own_above_env_additions(self):
    spec = _spec(drop=True, env={TRAILS_ROOT_ENV: '/tmp/independent-recordings'})
    with _ContainerHarness() as h:
      assert ride_session.start_session(spec) == 0
      environment = _prepared_container_environment(h.run_started_party.call_args.args[0])
    assert environment[TRAILS_ROOT_ENV] == str(CONTAINER_TRAILS_ROOT)

  def test_local_trails_data_is_combined_with_claude_launch_data(self):
    with _ContainerHarness(secrets={'github', 'trails'}) as harness:
      harness.container_claude_state.return_value = (
        ['/host/claude:/home/ride/.claude'],
        {'CLAUDE_CONFIG_DIR': '/home/ride/.claude'},
      )
      harness.local_trails_mounts.return_value = ('/host/trails:/var/ride/trails',)
      result = ride_session.start_session(_spec(drop=True))

    assert result == 0
    harness.local_trails_mounts.assert_called_once_with(ScopedSecrets({'github', 'trails'}, set()))
    launch, workspace = harness.run_started_party.call_args.args[:2]
    assert launch.extra_mounts == (
      '/host/claude:/home/ride/.claude',
      '/host/trails:/var/ride/trails',
      f'{workspace_session_dir(workspace.path)}:{CONTAINER_SESSION_DIR}',
      f'{workspace_party_dir(workspace.path)}:{CONTAINER_PARTY_DIR}',
    )

  def test_solo_launch_has_no_container_tty(self):
    spec = replace(
      _spec(solo=True, hold='unattended', prompt='go'),
      workspace_pinned=False,
    )
    with _ContainerHarness() as harness:
      assert ride_session.start_session(spec) == 0
    launch = harness.run_started_party.call_args.args[0]
    assert not launch.tty
    assert launch.command == [
      'do-ride', 'solo', '--workspace', 'w', '--harness', 'claude', '--attachment', json.dumps(repository_attachment(Path(str(Path.cwd())), 'w').dump()),
      '--hold', 'unattended', '--', 'bro-dev', 'go',
    ]  # fmt: skip

  def test_ride_session_stamps_the_default_bro_as_ride_bro(self):
    with _ContainerHarness() as h:
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 0
    launch = h.run_started_party.call_args.args[0]
    assert launch.env['RIDE_BRO'] == 'bro-dev'

  def test_path_attachment_defaults_to_the_source_head(self):
    with _ContainerHarness() as h:
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 0
    launch = h.run_started_party.call_args.args[0]
    assert launch.base_ref == 'headsha'

  def test_an_unreadable_source_head_fails_launch(self, caplog):
    with _ContainerHarness() as h:
      with patch('ride.repo_attachment.rev_parse_commit', return_value=None):
        rc = ride_session.start_session(_spec(drop=True))
    assert rc == 1
    assert 'cannot read HEAD' in caplog.text
    assert h.run_started_party.call_count == 0

  def test_url_attachment_uses_fresh_origin_head_as_the_default_base(self, tmp_path):
    mirror = tmp_path / 'mirror'
    mirror.mkdir()
    repository = Repository('https://example.test/owner/repo.git', mirror, 'urlsha')
    spec = replace(_spec(drop=True), repo=repository.identity)
    with _ContainerHarness() as harness:
      with (
        patch(
          'ride.repo_attachment.hold_repository', return_value=contextlib.nullcontext(repository)
        ),
        patch('ride.repo_attachment.open_repository', return_value=repository),
      ):
        rc = ride_session.start_session(spec)
    assert rc == 0
    launch = harness.run_started_party.call_args.args[0]
    assert launch.base_ref == 'urlsha'
    assert launch.attachments == (repository_attachment(repository, 'w'),)
    assert Workspace.open('w').attachments[0].fields['repo'] == repository.identity

  def test_into_threads_the_resolved_base_into_the_container_launch(self):
    with _ContainerHarness() as h:
      with patch('ride.repo_attachment.resolve_ref', return_value='intosha') as resolve:
        rc = ride_session.start_session(_spec(drop=True, into='feature'))
    assert rc == 0
    assert resolve.call_args[0][1] == 'feature'
    launch = h.run_started_party.call_args.args[0]
    assert launch.base_ref == 'intosha'

  def test_unresolvable_into_fails_launch(self):
    with _ContainerHarness() as h:
      with patch('ride.repo_attachment.resolve_ref', return_value=None):
        rc = ride_session.start_session(_spec(drop=True, into='nope'))
    assert rc == 1
    assert h.run_started_party.call_count == 0

  def test_resume_guard_fails_fast_without_a_session(self, tmp_path):
    with _ContainerHarness() as h:
      with patch('bro.claude.harness.workspace_projects_dir') as projects:
        projects.return_value = tmp_path / 'projects'
        rc = ride_session.start_session(_spec(resume=True))
    assert rc == 1
    assert h.run_started_party.call_count == 0

  def test_resume_carried_as_bare_flag_the_runner_resolves(self, tmp_path):
    _workspace(tmp_path)
    projects_dir = tmp_path / 'projects'
    projects_dir.mkdir()
    (projects_dir / 'abc.jsonl').write_text('{}')
    with _ContainerHarness() as h:
      with patch('bro.claude.harness.workspace_projects_dir') as projects:
        projects.return_value = projects_dir
        rc = ride_session.start_session(_spec(resume=True))
    assert rc == 0
    command = h.run_started_party.call_args.args[0].command
    assert command == [
      'do-ride',
      'along',
      '--workspace',
      'w',
      '--harness',
      'claude',
      '--resume',
      '--attachment',
      json.dumps(repository_attachment(Path(str(Path.cwd())), 'w').dump()),
      '--hold',
      'attended',
      '--',
      'bro-dev',
    ]


class TestContainerDrop:
  def test_drop_removes_the_workspace_on_clean_exit(self):
    with _ContainerHarness() as h:
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 0
    assert h.remove_workspace.call_count == 1

  def test_drop_keeps_the_workspace_when_the_session_failed(self):
    with _ContainerHarness() as h:
      h.run_started_party.return_value = 3
      rc = ride_session.start_session(_spec(drop=True))
    assert rc == 3
    assert h.remove_workspace.call_count == 0


class TestCommandArgv:
  def test_create_command_includes_drop_and_into(self):
    parts = _spec(
      hold='attended',
      drop=True,
      llm='anthropic:claude-opus-5-5,effort=xhigh,fast_mode=true',
      bro='dev',
      cred=['github+work'],
      grant=['aws', '@bro'],
      revoke=['brog'],
      into='feature',
    ).to_command_argv()
    assert parts == [
      'ride', 'along', '--drop', '--repo', str(Path.cwd()), '--hold', 'attended', '--llm', 'anthropic:claude-opus-5-5,effort=xhigh,fast_mode=true',
      '--harness', 'claude', '--workspace', 'w', '--cred', 'github+work',
      '--grant', 'aws', '--grant', '@bro', '--revoke', 'brog', '--into', 'feature', 'dev',
    ]  # fmt: skip

  def test_unboxed_session_carries_the_unboxed_flag(self):
    parts = _spec(isolation=Isolation.UNBOXED, hold='detached').to_command_argv()
    assert parts == [
      'ride',
      'along',
      '--unboxed',
      '--repo',
      str(Path.cwd()),
      '--hold',
      'detached',
      '--harness',
      'claude',
      '--workspace',
      'w',
      'bro-dev',
    ]

  def test_the_resolved_hold_is_restated_even_at_its_default(self):
    # the reconstruction never trusts a re-parse to re-derive the default
    assert _spec(hold='attended').to_command_argv() == [
      'ride',
      'along',
      '--repo',
      str(Path.cwd()),
      '--hold',
      'attended',
      '--harness',
      'claude',
      '--workspace',
      'w',
      'bro-dev',
    ]

  def test_solo_command_uses_keep_only_for_a_retained_automatic_workspace(self):
    automatic = replace(
      _spec(solo=True, drop=True, hold='unattended', prompt='go'),
      workspace_pinned=False,
    )
    assert automatic.to_command_argv() == [
      'ride',
      'solo',
      '--repo',
      str(Path.cwd()),
      '--hold',
      'unattended',
      '--harness',
      'claude',
      'bro-dev',
      'go',
    ]
    assert replace(automatic, drop=False).to_command_argv() == [
      'ride',
      'solo',
      '--keep',
      '--repo',
      str(Path.cwd()),
      '--hold',
      'unattended',
      '--harness',
      'claude',
      'bro-dev',
      'go',
    ]

  def test_env_additions_are_restated_in_order(self):
    parts = _spec(hold='attended', env={'IS_SANDBOX': '1', 'PAIR': 'a=b'}).to_command_argv()
    first = parts.index('--env')
    assert parts[first : first + 4] == ['--env', 'IS_SANDBOX=1', '--env', 'PAIR=a=b']

  def test_a_resume_is_its_own_command(self):
    # the recorded spec carries the flags, so the name is the whole command
    assert _spec(hold='attended', bro='dev').resume_variant().to_command_argv() == [
      'ride',
      'resume',
      'w',
    ]


class TestResumeSpecRecord:
  def test_recorded_spec_clears_create_only_inputs_and_round_trips(self, tmp_path):
    spec = _spec(
      hold='attended',
      drop=True,
      llm='anthropic:claude-opus-5-5,effort=xhigh',
      bro='dev',
      cred=['github+work'],
      grant=['aws'],
      into='feature',
      prompt='do it',
      env={'IS_SANDBOX': '1'},
    )
    workspace = _workspace(tmp_path)
    ride_session.record_resume_spec(workspace, spec)
    loaded = ride_session.load_resume_spec(workspace)
    assert loaded is not None and loaded.dump() == spec.resume_variant().dump()
    assert loaded is not None and loaded.resume and not loaded.drop
    assert loaded.into is None and loaded.prompt is None
    assert loaded.authority_request == spec.authority_request
    assert loaded.env == spec.env
    assert not {'cred', 'grant', 'revoke', 'llm', 'summon_depth'} & loaded.dump().keys()

  @pytest.mark.parametrize('env', [[], {'A=B': '1'}, {'A': 1}])
  def test_a_record_with_malformed_env_additions_is_unreadable(self, tmp_path, caplog, env):
    workspace = _workspace(tmp_path)
    data = _spec(hold='attended').resume_variant().dump()
    data['env'] = env
    workspace.resume_file.write_text(json.dumps(data))
    assert ride_session.load_resume_spec(workspace) is None
    assert 'ignoring unreadable resume spec' in caplog.text

  def test_solo_resume_preserves_its_set_hold_as_an_along_session(self, tmp_path):
    solo = replace(
      _spec(solo=True, hold='unattended', prompt='go'),
      workspace_pinned=False,
    )
    workspace = _workspace(tmp_path)
    ride_session.record_resume_spec(workspace, solo)
    loaded = ride_session.load_resume_spec(workspace)
    assert loaded is not None
    assert not loaded.solo
    assert loaded.hold == solo.hold
    assert loaded.to_command_argv() == ['ride', 'resume', 'w']

  def test_recording_a_resume_is_a_fixpoint(self, tmp_path):
    workspace = _workspace(tmp_path)
    ride_session.record_resume_spec(workspace, _spec(bro='dev'))
    first = ride_session.load_resume_spec(workspace)
    assert first is not None
    ride_session.record_resume_spec(workspace, first)
    assert ride_session.load_resume_spec(workspace) == first

  def test_missing_record_reads_as_none(self, tmp_path):
    workspace = _workspace(tmp_path)
    assert ride_session.load_resume_spec(workspace) is None
    assert ride_session.harness_for_workspace(workspace) is None

  def test_workspace_with_an_uninstalled_harness_has_no_subject_driver(self, tmp_path, caplog):
    workspace = _workspace(tmp_path)
    workspace.resume_file.write_text(
      json.dumps(replace(_spec(), harness='other').resume_variant().dump())
    )

    assert ride_session.harness_for_workspace(workspace) is None
    assert 'installed harnesses: bro, claude' in caplog.text

  def test_ride_list_reads_a_record_carrying_the_empty_harness_arguments_of_older_rides(
    self, tmp_path
  ):
    workspace = _workspace(tmp_path)
    spec = _spec(bro='dev')
    workspace.resume_file.write_text(json.dumps({**spec.resume_variant().dump(), 'arguments': []}))

    assert ride_session.load_resume_spec(workspace) is None
    assert ride_session.harness_for_workspace(workspace) is claude_harness.CLAUDE

  def test_a_record_carrying_harness_arguments_is_unreadable(self, tmp_path, caplog):
    workspace = _workspace(tmp_path)
    workspace.resume_file.write_text(
      json.dumps({**_spec().resume_variant().dump(), 'arguments': ['--debug']})
    )

    assert ride_session.load_resume_spec(workspace) is None
    assert 'unreadable session record' in caplog.text

  def test_record_from_an_incompatible_ride_reads_as_none(self, tmp_path, caplog):
    workspace = _workspace(tmp_path)
    workspace.resume_file.write_text(json.dumps({'name': 'w', 'gone': True}))
    assert ride_session.load_resume_spec(workspace) is None
    assert 'unreadable resume spec' in caplog.text

  def test_start_session_records_before_launching(self):
    recorded = []

    def run(launch, workspace, **kwargs):
      recorded.append(ride_session.load_resume_spec(workspace))
      return 0

    with _ContainerHarness() as harness:
      harness.run_started_party.side_effect = run
      assert ride_session.start_session(_spec(drop=True, bro='dev')) == 0
    [spec] = recorded
    assert spec is not None
    assert spec.authority_request['values']['target'] == 'dev'
    assert spec.resume


class TestResumeSession:
  def test_relaunches_the_recorded_spec(self, tmp_path):
    ride_session.record_resume_spec(_workspace(tmp_path), _spec(bro='dev', hold='attended'))
    with patch('ride.session.start_session', return_value=0) as start:
      assert _resume() == 0
    assert start.call_args[0][0].dump() == _spec(bro='dev', hold='attended').resume_variant().dump()

  def test_scope_overrides_reach_the_relaunch(self, tmp_path):
    ride_session.record_resume_spec(
      _workspace(tmp_path), _spec(cred=['brog+github'], grant=['brog'])
    )
    with patch('ride.session.start_session', return_value=0) as start:
      assert _resume(grant=['@bro-dev']) == 0
    spec = start.call_args[0][0]
    assert spec.authority_request['values']['cred.brog'] == 'github'
    assert spec.grant == ['@bro-dev']

  def test_a_no_op_launch_override_relaunches_harmlessly(self, tmp_path):
    ride_session.record_resume_spec(_workspace(tmp_path), _spec(grant=['@bro-dev']))
    with patch('ride.session.start_session', return_value=0) as start:
      assert _resume(grant=['@bro-dev']) == 0
    assert start.call_args.args[0].grant == ['@bro-dev']

  def test_pre_switch_records_are_refused(self, tmp_path, caplog):
    workspace = _workspace(tmp_path)
    data = _spec().dump()
    data.pop('authority_request')
    data['grant'] = []
    workspace.resume_file.write_text(json.dumps(data))
    assert _resume() == 1
    assert 'unreadable session record' in caplog.text

  def test_unknown_workspace_errors(self, caplog):
    with patch('ride.session.start_session') as start:
      assert _resume('gone') == 1
    assert start.call_count == 0
    assert 'workspace not found: gone' in caplog.text

  def test_workspace_without_a_record_errors(self, tmp_path, caplog):
    _workspace(tmp_path)
    with patch('ride.session.start_session') as start:
      assert _resume() == 1
    assert start.call_count == 0
    assert 'no session recorded for w' in caplog.text


class TestResumeHint:
  def test_shows_the_resume_command_on_stderr(self, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
    monkeypatch.setattr('sys.stderr.isatty', lambda: True)
    ride_session._print_resume_hint(_spec(solo=True, prompt='go'), _workspace(tmp_path))
    captured = capsys.readouterr()
    assert captured.out == ''
    assert '  ride resume w\n' in captured.err

  def test_silent_without_a_session_jsonl(self, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: False)
    monkeypatch.setattr('sys.stderr.isatty', lambda: True)
    ride_session._print_resume_hint(
      _spec(isolation=Isolation.UNBOXED), _workspace(tmp_path, Isolation.UNBOXED)
    )
    assert capsys.readouterr().err == ''

  def test_silent_when_stderr_is_redirected(self, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
    monkeypatch.setattr('sys.stderr.isatty', lambda: False)
    ride_session._print_resume_hint(_spec(), _workspace(tmp_path))
    assert capsys.readouterr().err == ''


class TestConcurrentSessionGuard:
  """the one-session-per-workspace lock, taken by start_session before either mode
  prepares anything."""

  @pytest.fixture(autouse=True)
  def launch_preflights(self, monkeypatch, home_settings_file):
    home_settings_file.write_text('[llm]\nclaude = "anthropic:claude-opus-5"\n')
    # start_session runs the auth and scope preflights ahead of the guards these
    # tests drive; without stubs they read the machine's own credential store
    monkeypatch.setattr(claude_harness.CLAUDE, 'preflight_auth', lambda spec, store: None)
    monkeypatch.setattr(
      ride_session, 'credentials_for', lambda *_a, **_k: ScopedSecrets(set(), set())
    )
    monkeypatch.setattr(
      ride.scope.credentials,
      'build_scoped_store',
      lambda store, names, optional=(): (_scoped_store(), frozenset()),
    )
    # the shared active-container refusal probes docker ahead of the launch body
    monkeypatch.setattr(ride_session, 'find_container_id', lambda tree: None)
    monkeypatch.setattr(repo_attachment, 'rev_parse_commit', lambda root, ref: 'headsha')

  def test_second_launch_is_refused_while_the_lock_is_held(self, tmp_path, caplog):
    workspace = _workspace(tmp_path)
    with workspace.hold_session_lock():
      with patch('ride.session._launch_session') as launch:
        assert ride_session.start_session(_spec()) == 1
    assert launch.call_count == 0
    assert 'session already active on workspace' in caplog.text

  def test_the_lock_releases_with_the_session(self, tmp_path):
    with patch('ride.session._launch_session', return_value=0):
      assert ride_session.start_session(_spec()) == 0
    assert not _workspace(tmp_path).is_active(set())

  def test_a_launch_naming_a_workspace_of_the_other_kind_is_refused(self, tmp_path, caplog):
    _workspace(tmp_path, Isolation.UNBOXED)
    with patch('ride.session._launch_session') as launch:
      assert ride_session.start_session(_spec()) == 1
    assert launch.call_count == 0
    assert 'is unboxed, not boxed' in caplog.text

  def test_container_refuses_an_orphaned_running_container(self, monkeypatch, tmp_path, caplog):
    # a launcher killed outright releases the lock but leaves its container bound
    monkeypatch.setattr(ride_session, 'find_container_id', lambda path: 'abc123')

    def boom(*_a, **_k):
      raise AssertionError('must not launch a second container session')

    monkeypatch.setattr(ride_session, 'run_started_party', boom)
    assert ride_session.start_session(_spec()) == 1
    assert 'session already active in the container' in caplog.text


class TestUnboxedSession:
  def _workspace(self, monkeypatch, tmp_path, *, attached: bool = True):
    workspace = Workspace.ensure(
      'w',
      (repository_attachment(tmp_path, 'w'),) if attached else (),
      Isolation.UNBOXED,
    )
    monkeypatch.setattr(repo_attachment, 'ensure_clone', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(repo_attachment, 'rev_parse_commit', lambda tree, ref: 'treehead')
    monkeypatch.setattr(ride_session, 'materialize_scoped_store', _materialize_store)
    monkeypatch.setattr(
      repo_attachment, 'recorded_origin_url', lambda _tree: 'https://example.test/repository.git'
    )
    monkeypatch.setattr(claude_harness, 'apply_claude_auth', lambda env, **_kwargs: None)
    monkeypatch.setattr(
      claude_harness,
      'provision_unboxed_claude_dir',
      lambda workspace, tree: tmp_path / 'claude-config',
    )
    return workspace

  def test_started_party_builder_prepares_the_process_snapshot(self, monkeypatch, tmp_path):
    workspace = self._workspace(monkeypatch, tmp_path)
    runtime_bundle = _runtime_bundle(tmp_path)
    monkeypatch.setenv('RIDE_SUMMONED', '1')
    monkeypatch.setenv('RIDE_IN_CONTAINER', '1')
    monkeypatch.setenv('RIDE_TRAILS_ROOT', '/parent/trails')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', '/parent/claude')
    monkeypatch.setenv('PWD', '/parent/tree')
    monkeypatch.setenv('TERM', 'xterm-kitty')
    monkeypatch.setattr(
      repo_attachment,
      'human_git_identity_env',
      lambda repository: {HUMAN_NAME_ENV: 'Ada Lovelace', HUMAN_EMAIL_ENV: 'ada@example.com'},
    )
    spec = _spec(
      isolation=Isolation.UNBOXED,
      hold='attended',
      llm='anthropic:claude-opus-5-5,effort=xhigh',
      prompt='go',
    )

    launch = ride_session.started_party_launch(
      spec,
      workspace,
      None,
      _launch_scope(hydrated_kinds=frozenset({'github', 'trails'})),
      runtime_bundle=runtime_bundle,
      container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      env={},
      credential_directory=workspace.path / 'credentials',
      install_directory=workspace.path / 'environment',
    )

    assert isinstance(launch, ride_session.ProcessLaunch)
    assert launch.command == [
      str(runtime_bundle.host_venv / 'bin' / 'do-ride'),
      'along',
      '--workspace',
      'w',
      '--harness',
      'claude',
      '--attachment',
      json.dumps(repository_attachment(Path(str(Path.cwd())), 'w').dump()),
      '--hold',
      'attended',
      '--',
      'bro-dev',
      'go',
    ]
    assert launch.env['RIDE_ISOLATION'] == 'unboxed'
    assert launch.env['RIDE_HOST'] == socket.gethostname()
    assert launch.env['RIDE_REPO'] == str(tmp_path)
    assert launch.env['RIDE_REPO_URL'] == 'https://example.test/repository.git'
    assert launch.env['RIDE_BRANCH'] == 'workspace-w'
    assert launch.env['RIDE_BASE_SHA'] == 'treehead'
    assert launch.env['RIDE_COMMAND'] == spec.ride_command
    assert launch.env['BRO_INSTALL_KINDS'] == 'github trails'
    assert launch.env[HUMAN_NAME_ENV] == 'Ada Lovelace'
    assert launch.env['CLAUDE_CONFIG_DIR'] == str(tmp_path / 'claude-config')
    assert launch.env['PWD'] == str(workspace.start_directory)
    assert launch.env['RIDE_HOST_TREE'] == str(workspace.tree)
    assert launch.env['TERM'] == 'xterm-kitty'
    assert 'RIDE_SUMMONED' not in launch.env
    assert 'RIDE_IN_CONTAINER' not in launch.env
    assert launch.env['RIDE_TRAILS_ROOT'] == str(ride_trails_dir())
    assert 'VIRTUAL_ENV' not in launch.env

  def test_env_additions_sit_beneath_everything_else_in_the_snapshot(self, monkeypatch, tmp_path):
    workspace = self._workspace(monkeypatch, tmp_path)
    monkeypatch.setenv('LANG', 'C.UTF-8')
    spec = _spec(
      isolation=Isolation.UNBOXED,
      hold='attended',
      env={
        'IS_SANDBOX': '1',
        'LANG': 'de_DE.UTF-8',
        'PATH': '/elsewhere',
        'PWD': '/elsewhere',
        'RIDE_BRO': 'impostor',
        'RIDE_COMMAND': 'forged',
      },
    )

    launch = ride_session.started_party_launch(
      spec,
      workspace,
      None,
      _launch_scope(),
      runtime_bundle=_runtime_bundle(tmp_path),
      container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      env={},
      credential_directory=workspace.path / 'credentials',
      install_directory=workspace.path / 'environment',
    )

    assert launch.env['IS_SANDBOX'] == '1'
    assert launch.env['LANG'] == 'C.UTF-8'
    assert launch.env['PATH'].startswith(str(_runtime_bundle(tmp_path).host_bin))
    assert launch.env['PWD'] == str(workspace.start_directory)
    assert launch.env['RIDE_HOST_TREE'] == str(workspace.tree)
    assert launch.env['RIDE_BRO'] == 'bro-dev'
    assert launch.env['RIDE_COMMAND'] == spec.ride_command

  def test_detached_builder_clears_ambient_attachment_and_channel_facts(
    self, monkeypatch, tmp_path
  ):
    workspace = self._workspace(monkeypatch, tmp_path, attached=False)
    monkeypatch.setenv('RIDE_REPO', '/parent/repository')
    monkeypatch.setenv('RIDE_REPO_URL', 'https://example.test/parent.git')
    monkeypatch.setenv('RIDE_BRANCH', 'workspace-parent')
    monkeypatch.setenv('BROKER_CHANNEL', 'ambient-channel')
    monkeypatch.setenv('BROKER_UPSTREAM', 'ambient-upstream')
    monkeypatch.setenv('RIDE_PARTY_MEMBER', 'broker-parent')
    monkeypatch.setenv('RIDE_SUMMONED', '1')
    monkeypatch.setenv('TERM', 'xterm-kitty')
    monkeypatch.setenv('RIDE_IN_CONTAINER', '1')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', '/parent/claude')
    monkeypatch.setenv('PWD', '/parent/tree')

    launch = ride_session.started_party_launch(
      replace(_spec(isolation=Isolation.UNBOXED, solo=True), repo=None),
      workspace,
      None,
      _launch_scope(),
      runtime_bundle=_runtime_bundle(tmp_path),
      container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      env={'MARKER': 'child'},
      credential_directory=workspace.path / 'credentials',
      install_directory=workspace.path / 'environment',
    )

    assert isinstance(launch, ride_session.ProcessLaunch)
    assert 'RIDE_REPO' not in launch.env
    assert 'RIDE_REPO_URL' not in launch.env
    assert 'RIDE_BRANCH' not in launch.env
    assert 'BROKER_CHANNEL' not in launch.env
    assert 'BROKER_UPSTREAM' not in launch.env
    assert 'RIDE_PARTY_MEMBER' not in launch.env
    assert 'RIDE_SUMMONED' not in launch.env
    assert 'TERM' not in launch.env
    assert 'RIDE_IN_CONTAINER' not in launch.env
    assert launch.env['CLAUDE_CONFIG_DIR'] == str(tmp_path / 'claude-config')
    assert launch.env['PWD'] == str(workspace.start_directory)
    assert launch.env['RIDE_HOST_TREE'] == str(workspace.tree)
    assert launch.env['MARKER'] == 'child'

  @pytest.mark.parametrize('external', [False, True])
  def test_detached_session_starts_in_its_tree_from_a_given_runtime(
    self, monkeypatch, tmp_path, external
  ):
    external_tree = tmp_path / 'task' if external else None
    if external_tree is not None:
      external_tree.mkdir()
    workspace = Workspace.ensure('detached', (), Isolation.UNBOXED, tree=external_tree)
    tree = workspace.tree
    monkeypatch.setattr(ride_session, 'materialize_scoped_store', _materialize_store)
    monkeypatch.setattr(claude_harness, 'apply_claude_auth', lambda env, **_kwargs: None)
    monkeypatch.setattr(
      claude_harness,
      'provision_unboxed_claude_dir',
      lambda workspace, tree: tmp_path / 'claude-config',
    )
    runtime_root = tmp_path / 'given-runtime'
    runtime_bin = runtime_root / 'venv' / 'bin'
    runtime_bin.mkdir(parents=True)
    (runtime_root / 'venv' / 'bro-installation-home').write_text('test-home\n')
    shim_directory = runtime_root / 'bin'
    shim_directory.mkdir()
    (runtime_bin / 'python').symlink_to(sys.executable)
    session_commands = ['ride', 'do-ride']
    monkeypatch.setattr(
      runtime_bundle_module, '_session_commands', lambda _python: session_commands
    )
    roots = (
      runtime_root / 'venv' / 'lib' / 'python3.12' / 'site-packages' / 'certifi' / 'cacert.pem'
    )
    monkeypatch.setattr(runtime_bundle_module.certifi, 'where', lambda: str(roots))
    for command in session_commands:
      executable = runtime_bin / command
      if command == 'do-ride':
        executable.write_text('#!/bin/sh\npwd > trial-cwd\necho "$SSL_CERT_FILE" > trial-roots\n')
        executable.chmod(0o755)
      else:
        source = shutil.which(command)
        assert source is not None
        executable.symlink_to(source)
      (shim_directory / command).symlink_to(executable)
    runtime_bundle = RuntimeBundle(runtime_root, '3.12', materialized=True)
    spec = replace(
      _spec(isolation=Isolation.UNBOXED, solo=True),
      name='detached',
      repo=None,
      tree=str(external_tree) if external_tree is not None else None,
      runtime_bundle=str(runtime_root),
    )

    launch = ride_session.started_party_launch(
      spec,
      workspace,
      None,
      _launch_scope(),
      runtime_bundle=runtime_bundle,
      container_runtime=ContainerRuntimeResolver(runtime_bundle),
      env={},
      credential_directory=tmp_path / 'private' / 'store',
      install_directory=tmp_path / 'private' / 'environment',
    )

    assert isinstance(launch, ride_session.ProcessLaunch)
    assert subprocess.run(launch.command, cwd=launch.cwd, env=launch.env).returncode == 0
    assert tree.joinpath('trial-cwd').read_text().strip() == str(tree)
    assert tree.joinpath('trial-roots').read_text().strip() == str(roots)

  def test_unboxed_root_secrets_exist_only_for_the_session(self, monkeypatch, tmp_path):
    workspace = self._workspace(monkeypatch, tmp_path)
    seen = []

    def run(prepare, _workspace, **_kwargs):
      with prepare() as launch:
        store = Path(launch.env['BRO_STORE'])
        install = Path(launch.env['BRO_INSTALL_DIR'])
        assert store.is_dir()
        assert install.parent == store.parent
        seen.extend((store, install.parent))
      return 0

    monkeypatch.setattr(ride_session, 'run_started_party', run)
    assert (
      ride_session._launch_session(
        _spec(isolation=Isolation.UNBOXED),
        workspace,
        None,
        _launch_scope(),
        runtime_bundle=_runtime_bundle(tmp_path),
        container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      )
      == 0
    )
    assert all(not path.exists() for path in seen)
    assert not (workspace.path / 'credentials').exists()
    assert not (workspace.path / 'environment').exists()

  def test_launch_session_supervises_the_built_process(self, monkeypatch, tmp_path):
    workspace = self._workspace(monkeypatch, tmp_path)
    captured: dict = {}

    def run(prepare, run_workspace, **kwargs):
      with prepare() as launch:
        captured.update(launch=launch, workspace=run_workspace, **kwargs)
      return 5

    monkeypatch.setattr(ride_session, 'run_started_party', run)
    spec = _spec(isolation=Isolation.UNBOXED)
    scope = _launch_scope(mission=mission(grant=['@dev']))

    assert (
      ride_session._launch_session(
        spec,
        workspace,
        None,
        scope,
        runtime_bundle=_runtime_bundle(tmp_path),
        container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      )
      == 5
    )
    assert isinstance(captured['launch'], ride_session.ProcessLaunch)
    assert captured['workspace'] is workspace
    assert captured['mission'] is scope.mission

  def test_resume_guard_precedes_clone_preparation(self, monkeypatch, tmp_path, caplog):
    workspace = self._workspace(monkeypatch, tmp_path)
    monkeypatch.setattr(
      claude_harness,
      'workspace_projects_dir',
      lambda workspace: tmp_path / 'absent-projects',
    )
    ensure_clone = MagicMock()
    monkeypatch.setattr(repo_attachment, 'ensure_clone', ensure_clone)

    assert (
      ride_session._launch_session(
        _spec(isolation=Isolation.UNBOXED, resume=True),
        workspace,
        None,
        _launch_scope(),
        runtime_bundle=_runtime_bundle(tmp_path),
        container_runtime=ContainerRuntimeResolver.fixed(ContainerRuntime('runtime', 'hash')),
      )
      == 1
    )
    ensure_clone.assert_not_called()
    assert 'no claude session found' in caplog.text


class TestBoxedMemberSession:
  def test_attached_member_publishes_the_repository_origin(self, monkeypatch, tmp_path):
    workspace = _workspace(tmp_path)
    workspace.tree.mkdir(parents=True)
    harness = MagicMock()
    monkeypatch.setattr(ride_session, 'get_harness', lambda _name: harness)
    monkeypatch.setattr(ride_session, 'find_container_id', lambda _tree: 'container-id')
    monkeypatch.setattr(repo_attachment, 'rev_parse_commit', lambda _tree, _ref: 'treehead')
    monkeypatch.setattr(
      repo_attachment, 'recorded_origin_url', lambda _tree: 'https://example.test/repository.git'
    )

    launch = ride_session.boxed_member_launch(
      _spec(),
      workspace,
      'broker-member',
      _launch_scope(),
      runtime_bundle=_runtime_bundle(tmp_path),
      env={},
    )

    assert launch.env['RIDE_REPO'] == str(tmp_path)
    assert launch.env['RIDE_REPO_URL'] == 'https://example.test/repository.git'
    assert launch.env['RIDE_BRANCH'] == 'workspace-w'
    assert launch.env['RIDE_BASE_SHA'] == 'treehead'


class TestHostBrokerPingRoundTrip:
  """the host broker channel, live: the runner process a host session spawns gets a
  provisioned channel in its env, and `broker request ping` receives a correlated
  pong over it — real socket, real broker loop, real CLI subprocess. Only the
  worktree git plumbing is stubbed (covered by its own tests); the claude-state
  provisioning runs for real against a fake HOME, so the test neither depends on
  the machine's claude login nor writes into the real ~/.claude."""

  def test_broker_request_ping_from_a_unboxed_session(self, monkeypatch, capfd, tmp_path):
    root = tmp_path
    monkeypatch.setenv('XDG_DATA_HOME', str(root / 'state'))
    home = root / 'home'
    home.mkdir()
    # the identity fields _seed_claude_json requires from the host ~/.claude.json
    (home / '.claude.json').write_text(json.dumps({'oauthAccount': {'id': 'acct'}, 'userID': 'u'}))
    monkeypatch.setenv('HOME', str(home))
    workspace = Workspace.create('w', (repository_attachment(root, 'w'),), Isolation.UNBOXED)
    workspace.tree.mkdir(parents=True)
    runtime_bundle = _runtime_bundle(root)
    session_binary = runtime_bundle.host_venv / 'bin' / 'do-ride'
    # The stub stands in for do-ride but starts no client swarm,
    # so it supplies the direct client channel itself instead of launching a broxy.
    session_binary.write_text(
      '#!/bin/sh\n'
      'BROKER_CHANNEL="$BROKER_UPSTREAM"\n'
      'export BROKER_CHANNEL\n'
      'unset BROKER_UPSTREAM\n'
      'exec broker request ping "{}" --timeout 30\n'
    )
    session_binary.chmod(0o755)

    monkeypatch.setattr(ride_session.os, 'chdir', lambda p: None)
    monkeypatch.setattr(
      repo_attachment,
      'ensure_clone',
      lambda repository, directory, *args, **kwargs: directory.mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(repo_attachment, 'rev_parse_commit', lambda tree, ref: 'treehead')
    monkeypatch.setattr(claude_harness.CLAUDE, 'preflight_auth', lambda spec, store: None)
    monkeypatch.setattr(
      ride_session, 'credentials_for', lambda *_a, **_k: ScopedSecrets(set(), set())
    )
    monkeypatch.setattr(
      ride.scope.credentials,
      'build_scoped_store',
      lambda store, names, optional=(): (_scoped_store(), frozenset()),
    )
    monkeypatch.delenv('BROKER_DISABLED', raising=False)
    assert (
      ride_session._launch_session(
        _spec(isolation=Isolation.UNBOXED),
        workspace,
        None,
        _launch_scope(),
        runtime_bundle=runtime_bundle,
        container_runtime=ContainerRuntimeResolver.fixed(
          ContainerRuntime('runtime-image', 'bundle-hash')
        ),
      )
      == 0
    )
    # the CLI printed the correlated reply's wire JSON
    assert '"outcome": "ok"' in capfd.readouterr().out
    # the channel socket is unlinked once the root exits
    assert list((root / 'var' / 'ride' / 'broker').glob('*.sock')) == []
    # the session claude state landed in the workspace, seeded from its identity
    seeded = workspace.path / 'claude' / '.claude.json'
    assert json.loads(seeded.read_text())['userID'] == 'u'


class TestManualSummonRoundTrip:
  """a manual summon, live: the root session registers it over a real broker,
  an external process discovers the pending record, attaches to the provisioned
  channel as the child, and the blocking summon collects its answer — the whole
  expected-peer path with no docker and no claude."""

  _ANSWER_CHILD = """
import json, os, sys, time
from pathlib import Path
from bro.broker import brotocol
from bro.broker.transport import connect
from bro.broker.transports.tcp import LOCAL_HOST, Endpoint

pending_dir = Path(sys.argv[1])
os.environ['XDG_DATA_HOME'] = str(pending_dir.parent.parent.parent)
deadline = time.time() + 15
records = []
while time.time() < deadline:
  records = list(pending_dir.glob('*.json'))
  if records:
    break
  time.sleep(0.05)
if not records:
  sys.exit(3)
record = json.loads(records[0].read_text())
from ride import pending_launch
from ride.bro_worker import pending_bro
pending_launch.claim(record['token'], workspace='external-ws')
client = connect(Endpoint(port=record['port'], token=record['channel_token']).address(LOCAL_HOST))
quest = record['token']
client.send(brotocol.mark(quest, 'trail', trail_id='t-manual'))
client.send(brotocol.result(quest, 'ok', value='the pair verdict'))
client.close(confirm=True)
"""

  def test_manual_summon_round_trip_from_a_unboxed_session(self, monkeypatch, capfd, tmp_path):
    from bro.monitor import trail_pointer as trail_pointer_module
    from bro.workspace.paths import launch_dir, workspace_dir

    root = tmp_path
    monkeypatch.setenv('XDG_DATA_HOME', str(root / 'state'))
    home = root / 'home'
    home.mkdir()
    (home / '.claude.json').write_text(json.dumps({'oauthAccount': {'id': 'acct'}, 'userID': 'u'}))
    monkeypatch.setenv('HOME', str(home))
    workspace = Workspace.create('w', (repository_attachment(root, 'w'),), Isolation.UNBOXED)
    workspace.tree.mkdir(parents=True)
    answer_child = root / 'answer_child.py'
    answer_child.write_text(self._ANSWER_CHILD)
    pending_dir = launch_dir() / 'pending'
    runtime_bundle = _runtime_bundle(root)
    session_binary = runtime_bundle.host_venv / 'bin' / 'do-ride'
    # stands in for do-ride: register the manual summon, let the
    # external child answer it, and block for the relayed answer
    session_binary.write_text(
      '#!/bin/sh\nBROKER_CHANNEL="$BROKER_UPSTREAM"\nexport BROKER_CHANNEL\nunset BROKER_UPSTREAM\n'
      f'{shlex.quote(sys.executable)} {shlex.quote(str(answer_child))} '
      f'{shlex.quote(str(pending_dir))} &\n'
      "exec summon --manual bro-dev 'pair on this'\n"
    )
    session_binary.chmod(0o755)

    monkeypatch.setattr(ride_session.os, 'chdir', lambda p: None)
    monkeypatch.setattr(
      repo_attachment,
      'ensure_clone',
      lambda repository, directory, *args, **kwargs: directory.mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(repo_attachment, 'rev_parse_commit', lambda tree, ref: 'treehead')
    monkeypatch.setattr(claude_harness.CLAUDE, 'preflight_auth', lambda spec, store: None)
    monkeypatch.setattr(
      ride_session, 'credentials_for', lambda *_a, **_k: ScopedSecrets(set(), set())
    )
    monkeypatch.setattr(
      ride.scope.credentials,
      'build_scoped_store',
      lambda store, names, optional=(): (_scoped_store(), frozenset()),
    )
    monkeypatch.delenv('BROKER_DISABLED', raising=False)
    assert (
      ride_session._launch_session(
        _spec(isolation=Isolation.UNBOXED),
        workspace,
        None,
        _launch_scope(mission=mission(grant=['@bro-dev'])),
        runtime_bundle=runtime_bundle,
        container_runtime=ContainerRuntimeResolver.fixed(
          ContainerRuntime('runtime-image', 'bundle-hash')
        ),
      )
      == 0
    )
    # the blocking summon relayed the external child's answer
    assert 'the pair verdict' in capfd.readouterr().out
    # the summon ended: both token records are discarded and the journal audit carries it
    assert list(pending_dir.glob('*.json')) == []
    assert list((launch_dir() / 'claimed').glob('*.json')) == []
    audit = [json.loads(line) for line in (launch_dir() / 'w.jsonl').read_text().splitlines()]
    summon_events = [
      entry for entry in audit if entry['kind'] == 'launch' and entry['type'] == 'bro'
    ]
    assert [entry['transition'] for entry in summon_events] == [
      'accepted',
      'started',
      'trail',
      'ended',
    ]
    assert summon_events[-2]['trail_id'] == 't-manual'
    assert summon_events[-1]['outcome'] == 'ok'
    # lifecycle observation is host-side only; the external session owns its
    # workspace trail pointer.
    pointer = trail_pointer_module.session_pointer(workspace_dir('external-ws'))
    assert trail_pointer_module.read(pointer) is None


class _Reader(BaseBro):
  name = 'reader'
  attachable = False


def _pending_record(tmp_path, **overrides):
  into = overrides.pop('into', None)
  extension = {
    'target': 'bro-dev',
    'prompt': 'pair on this',
    'request': dump_request(Request('bro', {'target': 'bro-dev'}), Descriptor('bro', {})),
    'root': 'root',
    'summoner': {'trail_id': 'T1'},
    'attachments': [repository_attachment(tmp_path, 'parent').dump()],
    'into': into,
  }
  extension.update(overrides.pop('extension', {}))
  for key in tuple(extension):
    if key in overrides:
      extension[key] = overrides.pop(key)
  record = pending_launch.PendingLaunch(
    token='TOK-1',
    runtime='/runtime',
    port=7321,
    channel_token='tk',
    type='bro',
    talk=('worker.say',),
    owner_tree=str(tmp_path / 'parent-tree'),
    extension=extension,
    **overrides,
  )
  pending_launch.write(record)
  return pending_bro(record)


class TestSummonedSession:
  def test_container_summoned_launch_attaches_to_the_summoners_channel(self, tmp_path):
    record = _pending_record(tmp_path)
    with (
      _ContainerHarness() as h,
      patch('ride.session.run_manual_started_party', return_value=0) as run,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head', return_value='parentsha') as head,
    ):
      spec = _spec(prompt='pair on this')
      rc = ride_session.start_session(spec, summoned=record)
    assert rc == 0
    assert h.run_started_party.call_count == 0  # no broker of its own
    assert head.call_args.args == (tmp_path, ride_session.Path(record.owner_tree) / tmp_path.name)
    launch = run.call_args.args[0]
    assert launch.env['BROKER_UPSTREAM'] == 'tcp://tk@host.docker.internal:7321'
    assert launch.env['RIDE_SUMMONED'] == '1'
    assert launch.env['BROKER_TALK'] == 'worker.say'
    assert launch.env['RIDE_WORKSPACE'] == 'w'
    assert json.loads(launch.env['RIDE_SUMMONER']) == {'trail_id': 'T1'}
    assert launch.base_ref == 'parentsha'
    assert launch.base_ref == 'parentsha'
    # the child forwards no ambient env, so the launch line reaches it explicitly
    assert launch.env['RIDE_COMMAND'] == spec.ride_command
    assert launch.tty
    # the threaded claim consumes the token
    run.call_args.kwargs['claim']()
    with pytest.raises(pending_launch.UnknownToken):
      pending_launch.peek(record.token)

  def test_a_manual_child_hydrates_from_and_records_its_roots_store_and_configuration(
    self, tmp_path
  ):
    store = tmp_path / 'root-store'
    store.mkdir()
    configuration = tmp_path / 'root.json'
    sources = Sources(str(store), str(configuration))
    record = _pending_record(tmp_path)
    with (
      _ContainerHarness(sources=sources) as h,
      patch('ride.session.run_manual_started_party', return_value=0),
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head', return_value='parentsha'),
    ):
      assert ride_session.start_session(_spec(prompt='pair on this'), summoned=record) == 0

    assert h.build_scoped_store.call_args.args[0].store_dir == store
    assert host_config.SELECTION is None
    recorded = ride_session.load_resume_spec(Workspace.open('w'))
    assert recorded is not None and recorded.sources == sources

  def test_solo_summoned_launch_uses_the_one_shot_mode(self, tmp_path):
    record = _pending_record(tmp_path)
    with (
      _ContainerHarness(),
      patch('ride.session.run_manual_started_party', return_value=0) as run,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head', return_value='parentsha'),
    ):
      code = ride_session.start_session(_spec(solo=True, prompt='finish this'), summoned=record)

    assert code == 0
    launch = run.call_args.args[0]
    assert launch.command[1] == 'solo'
    assert not launch.tty

  def test_summoned_launch_fails_cleanly_on_a_spent_token(self, tmp_path, caplog):
    record = _pending_record(tmp_path)
    pending_launch.claim(record.token, workspace='spender')

    def claim(*args, **keywords):
      return keywords['claim']()

    with (
      _ContainerHarness(),
      patch('ride.session.run_manual_started_party', side_effect=claim),
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head', return_value='parentsha'),
    ):
      code = ride_session.start_session(_spec(), summoned=record)

    assert code == 1
    assert 'already claimed' in caplog.text

  def test_summon_into_overrides_the_parent_head(self, tmp_path):
    record = _pending_record(tmp_path, into='release')
    with (
      _ContainerHarness(),
      patch('ride.session.run_manual_started_party', return_value=0) as run,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_ref', return_value='intosha') as ref,
    ):
      rc = ride_session.start_session(_spec(), summoned=record)
    assert rc == 0
    assert ref.call_args.args == (tmp_path, 'release')
    assert run.call_args.args[0].base_ref == 'intosha'

  def test_a_manual_child_of_an_unattachable_bro_starts_detached(
    self, tmp_path, register_test_bros
  ):
    register_test_bros(_Reader)
    record = _pending_record(tmp_path, extension={'target': 'reader'})
    with (
      _ContainerHarness(),
      patch('ride.session.run_manual_started_party', return_value=0) as run,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head') as head,
    ):
      rc = ride_session.start_session(_spec(bro='reader'), summoned=record)
    assert rc == 0
    head.assert_not_called()
    assert run.call_args.args[0].base_ref is None
    assert not Workspace.open('w').attachments

  def test_a_manual_child_of_an_unattachable_bro_refuses_into_at_commit(
    self, tmp_path, caplog, register_test_bros
  ):
    register_test_bros(_Reader)
    record = _pending_record(tmp_path, into='release', extension={'target': 'reader'})
    with (
      _ContainerHarness(),
      patch('ride.session.run_manual_started_party') as run,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_ref') as ref,
    ):
      rc = ride_session.start_session(_spec(bro='reader'), summoned=record)
    assert rc == 1
    assert 'bro.into: reader is not attachable' in caplog.text
    ref.assert_not_called()
    run.assert_not_called()
    assert not workspace_dir('w').exists()

  def test_container_summoned_requires_the_broker_channel(self, tmp_path, caplog):
    record = _pending_record(tmp_path)
    with (
      _ContainerHarness() as h,
      patch('ride.session.broker_enabled', return_value=False),
    ):
      rc = ride_session.start_session(_spec(), summoned=record)
    assert rc == 1
    assert h.run_started_party.call_count == 0
    assert "needs the summoner's broker channel" in caplog.text

  def test_unreadable_parent_head_fails_the_launch(self, tmp_path, caplog):
    record = _pending_record(tmp_path)
    with (
      _ContainerHarness() as h,
      patch('ride.session.broker_enabled', return_value=True),
      patch('ride.repo_attachment.resolve_head', return_value=None),
    ):
      rc = ride_session.start_session(_spec(), summoned=record)
    assert rc == 1
    assert h.run_started_party.call_count == 0
    assert "cannot read the summoner's HEAD" in caplog.text


class TestReadingAdmission:
  def test_root_limits_survive_runtime_reexec(self):
    spec = replace(_spec(), limit=['@dev for *'])
    arguments = spec.to_command_argv()
    position = arguments.index('--limit')
    assert arguments[position + 1] == spec.limit[0]

  def test_a_resume_runs_the_hold_its_operator_admitted(self, monkeypatch, tmp_path):
    _workspace(tmp_path)
    source = reading(config={'operator': {'limit': ['bro.hold=* for bro{hold=unattended}']}})
    with _ContainerHarness() as harness:
      harness.take_reading.side_effect = lambda: source
      monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
      assert ride_session.start_session(_spec(solo=True, hold='unattended').resume_variant()) == 0
    launched = harness.run_started_party.call_args.args[0]
    descriptor = harness.run_started_party.call_args.kwargs['mission'].descriptor
    assert launched.command[launched.command.index('--hold') + 1] == descriptor.values['hold']

  @pytest.mark.parametrize('into', [None, 'feature'])
  def test_url_attachment_is_not_an_input_to_the_reading(self, monkeypatch, tmp_path, into):
    repository = Repository('https://example.test/repository.git', tmp_path, 'remote-head')
    with _ContainerHarness() as harness:
      monkeypatch.setattr(
        repo_attachment, 'hold_repository', lambda identity: contextlib.nullcontext(repository)
      )
      monkeypatch.setattr(repo_attachment, 'resolve_ref', lambda directory, ref: 'selected-commit')
      spec = replace(_spec(), repo=repository.identity, into=into)
      with patch('ride.session._launch_session', return_value=0):
        assert ride_session.start_session(spec) == 0
    harness.take_reading.assert_called_once_with()

  def test_resumed_child_keeps_its_recorded_harness(self, monkeypatch, tmp_path):
    _workspace(tmp_path)
    source = reading()
    source = replace(source, settings=HomeSettings(summon_harness='bro'))
    requested = Request('bro', {'target': 'bro-dev'})
    spec = replace(
      _spec(resume=True), authority_request=dump_request(requested, Descriptor('bro', {}))
    )
    with _ContainerHarness() as harness:
      harness.take_reading.side_effect = lambda: source
      monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
      assert ride_session.start_session(spec) == 0
    launched = harness.run_started_party.call_args.args[0]
    command = launched.command
    assert command[command.index('--harness') + 1] == spec.harness
    assert (
      harness.run_started_party.call_args.kwargs['mission'].descriptor.values['harness']
      == spec.harness
    )


def test_manual_claim_rejects_a_superseded_launcher_before_execution(monkeypatch, tmp_path):
  import threading
  from concurrent.futures import ThreadPoolExecutor
  from types import SimpleNamespace
  from typing import Any, cast

  from bro.authority.rules import Mission
  from bro.broker.brotocol import request as message
  from ride import operator
  from ride.authority_launch import LaunchPreparation, request
  from ride.authority_scope import checked_recipe
  from ride.authority_test_helper import continue_immediately
  from ride.bro_worker import BroType
  from ride.launch_control import LaunchControl
  from ride.peer_facts import WorkerFacts

  store = tmp_path / 'host-store'
  (store / 'creds').mkdir(parents=True)
  (store / credentials.STORE_FILE).write_text('{}')
  for instance in ('a', 'b'):
    (store / 'creds' / f'github+{instance}.cred').write_text(instance + '-material')
  monkeypatch.setattr(credentials, 'STORE_DIR', str(store))
  source = ride_session.ConfigurationSnapshot.take()
  root_request, _ = request(
    BroType,
    {
      'target': 'bro',
      'harness': 'bro',
      'llm': 'echo:echo',
      'grant': ['@bro', 'bro.cred=github+{a,b}'],
    },
    source,
    source.operator(),
    forward=False,
  )
  root = source.rules.start(root_request, source.operator(), source)
  requested, _ = request(
    BroType,
    {'target': 'bro', 'prompt': 'read the pick', 'pass': ['github+a'], 'manual': True},
    source,
    root.authority,
  )
  prepared = source.rules.prepare(requested, root.authority, source)
  token = 'manual-generation'
  facts = {
    'root': WorkerFacts(
      type='bro', workspace='root', record=root, allowance=source.root_allowance('bro')
    ),
    token: WorkerFacts(type='bro', workspace=None, expected=True, record=prepared),
  }
  journal = SimpleNamespace(
    records={token: SimpleNamespace(parent='root', state='accepted')},
    ancestry=lambda identifier: ('root',),
  )

  def started(identifier, location):
    facts[identifier].workspace = location.workspace

  peers = SimpleNamespace(for_mission=facts.__getitem__, started=started)
  runtime = _runtime_bundle(tmp_path)
  control = LaunchControl(
    ride='root',
    types={'bro': BroType(cast(Any, object()))},
    peers=peers,
    journal=cast(Any, journal),
    audit_file=tmp_path / 'audit',
    runtime_reference=runtime.reference,
    session_env={},
    workers=cast(
      Any,
      SimpleNamespace(manual_location=lambda mission, name: session_started(Workspace.open(name))),
    ),
    installation=source.installation,
    launcher=LaunchPreparation(source),
    share_artifacts=lambda *args, **kwargs: pytest.fail('unexpected artifact share'),
  )
  control._prepared[token] = prepared
  pending_launch.write(
    pending_launch.PendingLaunch(
      token=token,
      runtime=runtime.reference,
      port=1,
      channel_token='channel',
      type='bro',
      talk=('worker.say',),
      owner_tree=str(tmp_path),
      extension={
        'target': 'bro',
        'prompt': 'read the pick',
        'request': dump_request(requested, Descriptor('bro', {})),
        'root': 'root',
        'summoner': None,
        'attachments': [],
        'into': None,
      },
    )
  )
  pending = pending_bro(pending_launch.peek(token))
  first_claim_ready = threading.Event()
  replacement_committed = threading.Event()
  first_claim_finished = threading.Event()
  dispatch_lock = threading.Lock()

  def operator_request(root, kind, args):
    if kind == 'operator.commit' and args['fields']['pass'] == ['github+b']:
      assert first_claim_ready.wait(10), 'first launcher did not reach its claim'
    if kind == 'operator.claim' and args['workspace'] == 'manual-a':
      first_claim_ready.set()
      assert replacement_committed.wait(10), 'replacement commit did not complete'
    if kind == 'operator.claim' and args['workspace'] == 'manual-b':
      assert first_claim_finished.wait(10), 'superseded claim did not finish'
    if kind == 'operator.commit' and args['fields']['pass'] == ['github+b']:
      args['fields']['talk'] = ['owner.say']
    replies = []
    with dispatch_lock:
      context = SimpleNamespace(
        journal=journal,
        reply=lambda peer, result: replies.append(result),
        draining=lambda mission: False,
        accepting=lambda mission: True,
        continue_after=continue_immediately,
      )
      handler = control.commit if kind == 'operator.commit' else control.claim
      handler(cast(Any, context), 'operator', message(kind, args))
    if kind == 'operator.claim' and args['workspace'] == 'manual-a':
      first_claim_finished.set()
    [reply] = replies
    if reply['outcome'] != 'ok':
      raise ValueError(reply['error'])
    if kind == 'operator.commit' and args['fields']['pass'] == ['github+b']:
      replacement_committed.set()
    return reply['value']

  monkeypatch.setattr(operator, '_request', operator_request)
  monkeypatch.setattr(
    ride_session, 'resolve_runtime_bundle', lambda: contextlib.nullcontext(runtime)
  )
  executions = []

  def execute(launch, workspace, *, claim, **kwargs):
    claim()
    selected = credentials.Store(credentials.default_registry(), launch.env['BRO_STORE'], {})
    executions.append(
      {
        'workspace': workspace.name,
        'credential': selected.get('github'),
        'recipe': json.loads(launch.env[ride_session.RESOLVED_RECIPE_ENV]),
        'isolation': launch.env['RIDE_ISOLATION'],
        'talk': launch.env['BROKER_TALK'],
      }
    )
    return 0

  monkeypatch.setattr(ride_session, 'run_manual_started_party', execute)

  def launch(instance):
    spec = ride_session.SessionSpec(
      name='manual-' + instance,
      harness='bro',
      workspace_pinned=True,
      isolation=Isolation.UNBOXED,
      drop=False,
      no_trails=True,
      hold='unattended',
      cred=['github+' + instance],
      grant=[],
      revoke=[],
      llm='echo:echo',
      resolved_recipe={},
      solo=True,
      resume=False,
      into=None,
      bro='bro',
      prompt=pending.prompt,
      subject=pending.prompt,
    )
    return ride_session.start_session(spec, summoned=pending)

  with ThreadPoolExecutor(max_workers=2) as executor:
    first = executor.submit(launch, 'a')
    second = executor.submit(launch, 'b')
    assert first.result(timeout=15) == 1
    assert second.result(timeout=15) == 0
  assert len(executions) == 1
  [executed] = executions
  assert executed['workspace'] == 'manual-b'
  assert executed['credential'] == 'b-material'
  assert facts[token].workspace == executed['workspace']
  assert pending_launch.claimed_workspace(token) == 'manual-b'
  host = facts[token].record
  assert isinstance(host, Mission)
  assert host.descriptor.values['cred.github'] == 'b'
  record = ride_session.load_resume_spec(Workspace.open('manual-b'))
  assert record is not None
  assert record.authority_request['values'] == dump_values(host.request.values)
  assert set(record.operator_values) == host.operator_values
  assert executed['isolation'] == host.descriptor.values['placement']
  assert set(executed['talk'].split(',')) == host.descriptor.values['talk']
  assert journal.records[token].talk == host.descriptor.values['talk']
  assert (
    executed['recipe'] == checked_recipe(host.descriptor, source, ('echo:echo', '--llm')).dump()
  )


@pytest.mark.parametrize('passthrough', [False, True])
def test_root_launch_admits_the_final_recipe_before_starting_a_party(passthrough, caplog):
  spec = replace(
    _spec(bro='dev'),
    harness='bro',
    authority_request={},
    llm='openai:gpt-7' + ('+passthrough' if passthrough else '') + ',reasoning_effort=high',
  )
  with _ContainerHarness() as host:
    assert ride_session.start_session(spec) == (0 if passthrough else 1)
    assert host.run_started_party.called is passthrough
  if not passthrough:
    assert 'gpt-7' in caplog.text and '+passthrough' in caplog.text


@pytest.mark.parametrize('harness', ['bro', 'claude'])
@pytest.mark.parametrize('layer', ['settings', 'defaults', 'home', 'shared-bro', 'bro', '--llm'])
def test_configured_record_reaches_harness_argv_and_banner(
  harness, layer, monkeypatch, tmp_path, home_settings_file
):
  from bro.base import host_config
  from bro.claude.claude_argv import build_claude_launch
  from bro.claude.mcp import MCPEndpoint
  from bro.claude.restored_lines import RestoredLines
  from bro.llm.providers import format_recipe
  from bro.llm.resolved import ResolvedRecipe
  from bro.native.harness import BRO
  from bro.workspace.banner import render_banner
  from ride import do_ride

  text = (
    'openai:gpt-6.1-sol,reasoning_effort=high,compact_threshold=12345'
    if harness == 'bro'
    else 'anthropic:claude-opus-5-5,effort=high,fast_mode=true'
  )
  baseline = 'openai:gpt-5.6-terra' if harness == 'bro' else 'anthropic:claude-opus-5'
  home_settings_file.write_text(f'harness = "{harness}"\n[llm]\n{harness} = "{baseline}"\n')
  config: dict = {'defaults': {'llm': {harness: baseline}}}
  selected = {'llm': {harness: text}}
  if layer == 'settings':
    home_settings_file.write_text(f'harness = "{harness}"\n[llm]\n{harness} = "{text}"\n')
    config = {}
    source = 'test-home home settings'
  elif layer == 'defaults':
    config['defaults'] = selected
    source = 'defaults'
  elif layer == 'home':
    config['homes'] = {'test-home': selected}
    source = 'homes.test-home'
  elif layer == 'shared-bro':
    config['defaults']['bros'] = {'bro': selected}
    source = 'defaults.bros.bro'
  elif layer == 'bro':
    config['homes'] = {'test-home': {'bros': {'bro': selected}}}
    source = 'homes.test-home.bros.bro'
  else:
    source = '--llm'
  host_file = tmp_path / 'host.json'
  host_file.write_text(json.dumps(config))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', host_file)
  real_reading = ride_session.ConfigurationSnapshot.take
  spec = replace(
    _spec(bro='bro'),
    repo=None,
    harness=None,
    harness_set=False,
    authority_request={},
    resolved_recipe={},
    llm=text if layer == '--llm' else None,
  )
  with _ContainerHarness() as host:
    host.take_reading.side_effect = real_reading
    assert ride_session.start_session(spec) == 0
  launch = host.run_started_party.call_args.args[0]
  for name, value in launch.env.items():
    monkeypatch.setenv(name, value)
  _, run = do_ride._session_run(do_ride._parse(launch.command))
  resolved = ResolvedRecipe.from_dict(run.resolved_recipe)
  assert resolved.recipe == bind_recipe(text)
  assert resolved.source == source
  assert f'llm: {format_recipe(resolved.recipe)} ({source})' in render_banner(plain=True)
  assert resolved.display() in render_banner()
  if harness == 'bro':
    spawned = []
    monkeypatch.setattr('bro.native.harness.spawn.console_script', lambda name: '/venv/bin/bro')
    monkeypatch.setenv('RIDE_SESSION_DIR', str(tmp_path / 'session'))
    monkeypatch.setenv('TRAILS_DISABLED', '1')
    monkeypatch.setattr(do_ride, 'run_agent', lambda argv, env: spawned.append(argv) or 0)
    assert BRO.run_session(run, FACTS) == 0
    [argv] = spawned
    assert json.loads(argv[argv.index('--resolved-recipe') + 1]) == run.resolved_recipe
  else:
    built = build_claude_launch(
      run,
      isolation=Isolation.BOXED,
      resume_session=None,
      endpoint=MCPEndpoint(port=1234, token='test'),
      brash_policy=None,
      activity_file=run.activity_file,
      plugin_dir=None,
      launch_facts=FACTS,
      earlier_launches=0,
      restored_lines=RestoredLines({}),
    )
    assert built.argv[built.argv.index('--model') + 1] == resolved.recipe.model
    assert built.argv[built.argv.index('--effort') + 1] == 'high'
    assert json.loads(built.argv[built.argv.index('--settings') + 1])['fastMode'] is True


@pytest.mark.parametrize('harness', ['bro', 'claude'])
@pytest.mark.parametrize('replacement', [False, True])
def test_resume_keeps_the_recorded_recipe_unless_replaced(
  harness, replacement, monkeypatch, tmp_path
):
  from bro.llm.resolved import ResolvedRecipe

  text = (
    'openai:gpt-6.1-sol,reasoning_effort=high'
    if harness == 'bro'
    else 'anthropic:claude-opus-5-5,effort=high'
  )
  recorded = ResolvedRecipe(bind_recipe(text), 'homes.test-home.bros.bro')
  spec = replace(_spec(bro='bro'), harness=harness, resolved_recipe=recorded.dump())
  workspace = _workspace(tmp_path)
  ride_session.record_resume_spec(workspace, spec)
  source = reading()
  if harness == 'bro':
    trail_pointer.write(trail_pointer.session_pointer(workspace.path), 'old-trail')
  monkeypatch.setattr(ride_session.get_harness(harness), 'session_exists', lambda workspace: True)
  changed = 'openai:gpt-5.6-terra' if harness == 'bro' else 'anthropic:claude-opus-5'
  with _ContainerHarness() as host:
    host.take_reading.side_effect = lambda: source
    assert (
      ride_session.resume_session(
        'w', cred=[], grant=[], revoke=[], llm=changed if replacement else None
      )
      == 0
    )
  launched = host.run_started_party.call_args.args[0]
  actual = ResolvedRecipe.from_dict(json.loads(launched.env[ride_session.RESOLVED_RECIPE_ENV]))
  expected = ResolvedRecipe(bind_recipe(changed), '--llm') if replacement else recorded
  assert actual == expected
  saved = ride_session.load_resume_spec(workspace)
  assert saved is not None and saved.resolved_recipe == expected.dump()


@pytest.mark.parametrize('replacement_kind', [None, 'listed', 'passthrough'])
def test_resume_checks_recorded_admission_but_only_checks_replacement_when_supplied(
  replacement_kind, tmp_path, monkeypatch, caplog
):
  from bro.llm.resolved import ResolvedRecipe
  from bro.openai.declaration import Recipe

  retired = next(iter(Recipe.RETIRED_MODELS))
  replacement = (
    None
    if replacement_kind is None
    else 'openai:gpt-6.1-sol'
    if replacement_kind == 'listed'
    else f'openai:{retired}+passthrough'
  )
  recorded = ResolvedRecipe(Recipe(model=retired), 'defaults')
  spec = replace(_spec(bro='bro'), harness='bro', resolved_recipe=recorded.dump())
  workspace = _workspace(tmp_path)
  ride_session.record_resume_spec(workspace, spec)
  monkeypatch.setattr(ride_session.get_harness('bro'), 'session_exists', lambda workspace: True)
  with _ContainerHarness() as host:
    assert ride_session.resume_session('w', cred=[], grant=[], revoke=[], llm=replacement) == (
      1 if replacement is None else 0
    )
    if replacement is None:
      host.run_started_party.assert_not_called()
      assert f'retired on {Recipe.RETIRED_MODELS[retired]}' in caplog.text
    else:
      actual = json.loads(
        host.run_started_party.call_args.args[0].env[ride_session.RESOLVED_RECIPE_ENV]
      )
      assert actual == ResolvedRecipe(bind_recipe(replacement), '--llm').dump()


def test_resume_refuses_a_replacement_on_another_wire_before_starting(
  tmp_path, monkeypatch, caplog
):
  from bro.llm.resolved import ResolvedRecipe

  spec = replace(
    _spec(bro='bro'),
    harness='bro',
    resolved_recipe=ResolvedRecipe(bind_recipe('openai:gpt-5.6-terra'), 'defaults').dump(),
  )
  ride_session.record_resume_spec(_workspace(tmp_path), spec)
  with _ContainerHarness() as host:
    assert ride_session.resume_session('w', cred=[], grant=[], revoke=[], llm='echo:echo') == 1
    host.run_started_party.assert_not_called()
  assert "cannot resume wire 'responses' with target wire 'echo'" in caplog.text


@pytest.mark.parametrize('harness', ['bro', 'claude'])
def test_pre_design_records_are_listed_but_refused_with_recovery_routes(
  harness, tmp_path, monkeypatch, caplog, capsys
):
  from ride.listing import list_workspaces

  workspace = _workspace(tmp_path)
  data = replace(_spec(bro='bro'), harness=harness).resume_variant().dump()
  del data['resolved_recipe']
  data['authority_request']['values']['effort'] = 'high'
  workspace.resume_file.write_text(json.dumps(data))
  trail_pointer.write(trail_pointer.session_pointer(workspace.path), 'old-trail')
  monkeypatch.setattr('ride.listing.running_mounts', lambda: set())
  assert list_workspaces() == 0
  assert workspace.name in capsys.readouterr().out
  with _ContainerHarness() as host:
    assert ride_session.resume_session('w', cred=[], grant=[], revoke=[]) == 1
    host.run_started_party.assert_not_called()
  assert 'record predates resolved recipes' in caplog.text
  assert 'start a new session' in caplog.text
  assert '--fork old-trail' not in caplog.text


def test_resume_replacement_survives_runtime_reexec(tmp_path, monkeypatch):
  spec = _spec(bro='bro')
  ride_session.record_resume_spec(_workspace(tmp_path), spec)
  seen = []

  def reexec(reference, arguments):
    seen.append(arguments)
    raise _Replaced

  monkeypatch.setattr(ride_session, 'reexec_from_runtime', reexec)
  with pytest.raises(_Replaced):
    ride_session.resume_session('w', cred=[], grant=[], revoke=[], llm='anthropic:claude-opus-5-5')
  assert seen == [['ride', 'resume', '--llm', 'anthropic:claude-opus-5-5', 'w']]


@pytest.mark.parametrize('replacement', [None, 'anthropic:claude-opus-5-5'])
def test_resume_checks_support_on_the_recorded_harness(tmp_path, monkeypatch, caplog, replacement):
  from bro.llm.resolved import ResolvedRecipe

  spec = replace(
    _spec(bro='bro'), resolved_recipe=ResolvedRecipe(bind_recipe('echo:echo'), 'defaults').dump()
  )
  ride_session.record_resume_spec(_workspace(tmp_path), spec)
  monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
  with _ContainerHarness() as host:
    assert ride_session.resume_session('w', cred=[], grant=[], revoke=[], llm=replacement) == (
      1 if replacement is None else 0
    )
    if replacement is None:
      host.run_started_party.assert_not_called()
      assert 'claude harness cannot run' in caplog.text


def test_a_started_child_resumes_on_its_roots_store_and_configuration(tmp_path, monkeypatch):
  from ride.bro_worker import SummonLaunchSpec, _child_session_spec

  store = tmp_path / 'root-store'
  store.mkdir()
  sources = Sources(str(store), None, True)
  sources.select()
  child = mission(target='bro', source=reading(), values={'harness': 'claude', 'timeout': None})
  launch = SummonLaunchSpec(
    record=child,
    prompt='work',
    parent='parent',
    parent_tree=tmp_path,
    summoner=None,
    attachment=AttachmentRequest('repo', {'repo': str(tmp_path)}),
  )
  workspace = _workspace(tmp_path)
  ride_session.record_resume_spec(workspace, _child_session_spec(launch, workspace.name, None))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(tmp_path / 'ambient'))
  monkeypatch.setattr(credentials, 'SELECTED_STORE', None)
  monkeypatch.setattr(host_config, 'SELECTION', None)
  started = []
  monkeypatch.setattr(
    ride_session, 'start_session', lambda spec, **kwargs: started.append(spec) or 0
  )

  assert ride_session.resume_session(workspace.name, cred=[], grant=[], revoke=[]) == 0
  assert started[0].sources == sources == Sources.selected()
  assert credentials.STORE_DIR == str(store)


def test_a_malformed_recorded_source_choice_is_refused(tmp_path):
  workspace = _workspace(tmp_path)
  ride_session.record_resume_spec(workspace, _spec())
  data = json.loads(workspace.resume_file.read_text())
  data['no_host_config'] = 'false'
  workspace.resume_file.write_text(json.dumps(data))

  with pytest.raises(ValueError, match='--no-host-config must be a boolean'):
    ride_session.SessionSpec.load(data)


@pytest.mark.parametrize('cap', [None, 0])
def test_resumed_child_enters_the_broker_with_a_fresh_root_allowance(cap, tmp_path, monkeypatch):
  from ride.bro_worker import SummonLaunchSpec, _child_session_spec
  from ride.root import _run_via_broker

  original = reading(config={'defaults': {'summon-depth': 2}})
  child = mission(target='bro', source=original, values={'harness': 'claude', 'timeout': None})
  assert original.child_allowance(original.root_allowance('bro'), child.descriptor).value == 1
  launch = SummonLaunchSpec(
    record=child,
    prompt='work',
    parent='parent',
    parent_tree=tmp_path,
    summoner=None,
    attachment=AttachmentRequest('repo', {'repo': str(tmp_path)}),
  )
  workspace = _workspace(tmp_path)
  spec = _child_session_spec(launch, workspace.name, '/runtime')
  ride_session.record_resume_spec(workspace, spec)
  current = reading(
    config={
      'defaults': {'summon-depth': 4},
      'homes': {'test-home': {'bros': {'bro': {} if cap is None else {'summon-depth': cap}}}},
    }
  )
  monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
  captured = []

  class RootRecorded(Exception):
    pass

  def record_root(root, **kwargs):
    captured.append(root)
    raise RootRecorded

  def run(launch, workspace, **kwargs):
    return _run_via_broker(lambda: contextlib.nullcontext(launch), workspace, **kwargs)

  monkeypatch.setattr('ride.broker_root.PeerFacts', record_root)
  with _ContainerHarness() as host:
    host.take_reading.side_effect = lambda: current
    host.run_started_party.side_effect = run
    with pytest.raises(RootRecorded):
      ride_session.resume_session('w', cred=[], grant=[], revoke=[])
  [root] = captured
  assert root.allowance.value == (4 if cap is None else 0)
  assert 'defaults.summon-depth=4' in root.allowance.sources


@pytest.mark.parametrize(
  ('solo', 'drop', 'code', 'damaged', 'continuable'),
  [
    (True, False, 0, False, False),
    (False, True, 0, False, False),
    (False, False, 0, False, True),
    (False, True, 23, False, True),
    (False, False, 23, True, False),
  ],
)
@pytest.mark.asyncio
async def test_end_report_uses_live_mode_and_preserves_exit_when_records_are_unreadable(
  monkeypatch, tmp_path, solo, drop, code, damaged, continuable
):
  workspace = _workspace(tmp_path, Isolation.UNBOXED)
  spec = _spec(solo=solo, drop=drop, isolation=Isolation.UNBOXED)
  ride_session.record_resume_spec(workspace, spec)
  if damaged:
    workspace.resume_file.write_text('{')
  monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)

  class Child(ChildHandle):
    async def wait(self):
      return code

    async def stop(self, grace_period):
      raise AssertionError('worker has ended')

    def output_tail(self):
      return 'last worker line'

  async def start(request):
    return None, Child()

  async def check_continuation(exit_code):
    return ride_session._can_continue(spec, workspace, exit_code)

  execution = LocalExecution(start, 0, continuable=check_continuation)
  await execution.start(None)
  assert await execution.ended() == WorkerEnded(code, 'last worker line', continuable)


def test_missing_root_credential_ends_an_admitted_launch(monkeypatch, caplog):
  from bro.workspace.paths import launch_dir

  with _ContainerHarness() as harness:
    monkeypatch.setattr(ride_session, 'run_started_party', ride.root.run_started_party)
    monkeypatch.delenv('BROKER_DISABLED', raising=False)
    harness.credentials_for.side_effect = ValueError(
      'required credential instances are missing: github+work'
    )
    spec = _spec()

    assert ride_session.start_session(spec) == 1

    rows = [
      json.loads(line) for line in (launch_dir() / f'{spec.name}.jsonl').read_text().splitlines()
    ]
    assert [row['transition'] for row in rows] == ['accepted', 'ended']
    assert rows[-1]['reason'] == 'launch'
    assert 'github+work' in caplog.text


@pytest.mark.parametrize('failure', ['scope', 'hydration', 'auth'])
def test_failed_root_resume_preserves_the_previous_settings_and_prepares_off_loop(
  monkeypatch, caplog, failure
):
  from threading import get_ident

  with _ContainerHarness() as harness:
    spec = _spec(cred=['github+prior'])
    assert ride_session.start_session(spec) == 0
    workspace = Workspace.open(spec.name)
    previous = workspace.resume_file.read_bytes()
    main_thread = get_ident()

    def refuse(*args, **kwargs):
      assert get_ident() != main_thread
      raise ValueError('fixture refused the replacement credential')

    if failure == 'scope':
      harness.credentials_for.side_effect = refuse
    elif failure == 'hydration':
      harness.build_scoped_store.side_effect = refuse
    else:
      harness.preflight_auth.side_effect = refuse
    monkeypatch.setattr(claude_harness.CLAUDE, 'session_exists', lambda workspace: True)
    monkeypatch.setattr(ride_session, 'run_started_party', ride.root.run_started_party)
    monkeypatch.delenv('BROKER_DISABLED', raising=False)

    assert (
      ride_session.resume_session(spec.name, cred=['github+replacement'], grant=[], revoke=[]) == 1
    )
    assert 'fixture refused the replacement credential' in caplog.text
    assert workspace.resume_file.read_bytes() == previous
