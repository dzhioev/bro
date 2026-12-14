from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock

import pytest

import ride.artifact_bytes
import ride.broker_root
import ride.root
import ride.workspace.docker as workspace_docker
import ride.workspace.spawn as workspace_spawn
from bro.workspace.paths import (
  CONTAINER_ARTIFACTS_ROOT,
  CONTAINER_MINT_DIR,
  MINT_DIR_ENV,
  workspace_dir,
)
from ride.authority_test_helper import mission, root_authority
from ride.repo_attachment import repository_attachment
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace
from ride.workspace.store import ScopedSecrets


def _workspace(tmp_path: Path, isolation: Isolation = Isolation.BOXED) -> Workspace:
  return Workspace.ensure('ws', (repository_attachment(tmp_path / 'project', 'ws'),), isolation)


def _scope() -> ScopedSecrets:
  return ScopedSecrets({'github'}, {'openai'}, {'github': 'reviewer'})


def _docker_launch() -> workspace_docker.Launch:
  return workspace_docker.Launch(
    name='ws',
    command=['do-ride'],
    env={'RIDE_BRO': 'bro-dev'},
    secrets=('github',),
    optional_secrets=('openai',),
    credential_selection={'github': 'reviewer'},
    tty=True,
    image='runtime-image',
    runtime_bundle_hash='bundle-hash',
  )


class TestDirectStartedParty:
  def test_boxed_prepare_then_attach_and_record(self, monkeypatch, tmp_path):
    monkeypatch.setattr(ride.root, 'broker_enabled', lambda: False)
    events: list[str] = []
    monkeypatch.setattr(
      ride.root,
      'prepare_container',
      lambda launch: events.append('prepare') or 'cid123',
    )
    monkeypatch.setattr(
      ride.root,
      'attach_interactive',
      lambda container_id: events.append(f'attach:{container_id}') or 7,
    )
    workspace = _workspace(tmp_path)

    code = ride.root.run_started_party(
      lambda: nullcontext(_docker_launch()),
      workspace,
      **root_authority(mission(values={'timeout': None})),
      container_runtime=MagicMock(),
      runtime_bundle=MagicMock(),
    )

    assert code == 7
    assert events == ['prepare', 'attach:cid123']
    assert (workspace_dir('ws') / 'exit').read_text() == '7'

  def test_process_run_clears_ambient_broker_facts(self, monkeypatch, tmp_path):
    monkeypatch.setattr(ride.root, 'broker_enabled', lambda: False)
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr(ride.root.subprocess, 'run', run)
    workspace = _workspace(tmp_path, Isolation.UNBOXED)
    launch = ride.root.ProcessLaunch(
      command=['do-ride'],
      cwd=str(workspace.tree),
      env={
        'RIDE_BRO': 'bro-dev',
        'BROKER_CHANNEL': 'ambient-channel',
        'BROKER_UPSTREAM': 'ambient-upstream',
      },
      interactive=False,
    )

    assert (
      ride.root.run_started_party(
        lambda: nullcontext(launch),
        workspace,
        **root_authority(mission(values={'placement': 'unboxed', 'timeout': None})),
        container_runtime=MagicMock(),
        runtime_bundle=MagicMock(),
      )
      == 0
    )
    assert 'BROKER_CHANNEL' not in run.call_args.kwargs['env']
    assert 'BROKER_UPSTREAM' not in run.call_args.kwargs['env']


class TestManualStartedParty:
  def test_claims_a_boxed_party_after_prepare_and_before_attach(self, monkeypatch, tmp_path):
    events: list[str] = []
    monkeypatch.setattr(
      ride.root,
      'prepare_container',
      lambda launch: events.append('prepare') or 'cid123',
    )
    monkeypatch.setattr(
      ride.root,
      'attach_interactive',
      lambda container_id: events.append(f'attach:{container_id}') or 0,
    )

    assert (
      ride.root.run_manual_started_party(
        _docker_launch(),
        _workspace(tmp_path),
        credential_scope=_scope(),
        claim=lambda: events.append('claim'),
      )
      == 0
    )
    assert events == ['prepare', 'claim', 'attach:cid123']

  def test_manual_solo_child_starts_without_a_tty(self, monkeypatch, tmp_path):
    events: list[str] = []
    monkeypatch.setattr(
      ride.root,
      'prepare_container',
      lambda launch: events.append('prepare') or 'cid123',
    )
    monkeypatch.setattr(
      ride.root,
      'attach_interactive',
      lambda container_id: pytest.fail(f'headless launch attached interactively: {container_id}'),
    )

    def run(arguments, *args, **kwargs):
      events.append(f'run:{arguments!r}')
      return MagicMock(returncode=0)

    monkeypatch.setattr(ride.root.subprocess, 'run', run)
    launch = workspace_docker.Launch(
      name='ws',
      command=['bro', 'run'],
      env={'RIDE_BRO': 'bro-dev'},
      secrets=(),
      tty=False,
      image='runtime-image',
      runtime_bundle_hash='bundle-hash',
    )

    assert (
      ride.root.run_manual_started_party(
        launch,
        _workspace(tmp_path),
        credential_scope=_scope(),
        claim=lambda: events.append('claim'),
      )
      == 0
    )
    assert events == ['prepare', 'claim', "run:['docker', 'start', '-a', 'cid123']"]


class TestBrokerStartedParty:
  def test_wraps_a_boxed_root_with_its_authority_and_artifact_view(self, monkeypatch, tmp_path):
    captured: dict = {}

    def fake_run_root(launch, **kwargs):
      captured['launch'] = launch()
      captured.update(kwargs)
      return 3

    monkeypatch.setattr(ride.broker_root, 'run_root_via_broker', fake_run_root)
    workspace = _workspace(tmp_path)
    record = mission(grant=('@dev',))

    assert (
      ride.root._run_via_broker(
        lambda: nullcontext(_docker_launch()),
        workspace,
        **root_authority(record),
        session_env={'IS_SANDBOX': '1'},
        container_runtime=MagicMock(),
        runtime_bundle=MagicMock(),
      )
      == 3
    )
    assert captured['session_env'] == {'IS_SANDBOX': '1'}
    wrapped = captured['launch']
    assert isinstance(wrapped, workspace_spawn.DockerLaunchSpec)
    assert captured['mission'] is record
    assert wrapped.launch.extra_mounts == (
      ride.artifact_bytes.view_mount('ws', 'ws', PurePosixPath(CONTAINER_ARTIFACTS_ROOT)),
      ride.artifact_bytes.mint_mount('ws', 'ws'),
    )
    assert wrapped.launch.env[MINT_DIR_ENV] == str(CONTAINER_MINT_DIR)
    assert captured['workspace'] is workspace

  def test_wraps_an_unboxed_root_as_a_process_spec(self, monkeypatch, tmp_path):
    captured: dict = {}
    monkeypatch.setattr(
      ride.broker_root,
      'run_root_via_broker',
      lambda launch, **kwargs: captured.update(launch=launch(), **kwargs) or 0,
    )
    workspace = _workspace(tmp_path, Isolation.UNBOXED)
    launch = ride.root.ProcessLaunch(
      command=['do-ride'],
      cwd=str(workspace.tree),
      env={'RIDE_BRO': 'bro-dev'},
      interactive=True,
    )

    assert (
      ride.root._run_via_broker(
        lambda: nullcontext(launch),
        workspace,
        **root_authority(mission(values={'timeout': None})),
        session_env={},
        container_runtime=MagicMock(),
        runtime_bundle=MagicMock(),
      )
      == 0
    )
    assert isinstance(captured['launch'], workspace_spawn.ProcessLaunchSpec)
    assert captured['launch'].interactive
    assert captured['launch'].env[MINT_DIR_ENV] == str(ride.artifact_bytes.mint_dir('ws', 'ws'))


def test_a_disabled_broker_refuses_an_unenforceable_finite_deadline(monkeypatch, tmp_path, caplog):
  monkeypatch.setattr(ride.root, 'broker_enabled', lambda: False)
  prepare = MagicMock()
  monkeypatch.setattr(ride.root, 'prepare_container', prepare)
  workspace = _workspace(tmp_path)
  code = ride.root.run_started_party(
    lambda: nullcontext(_docker_launch()),
    workspace,
    **root_authority(mission(values={'timeout': 7})),
    container_runtime=MagicMock(),
    runtime_bundle=MagicMock(),
  )
  assert code != 0
  assert 'execution check: bro.timeout' in caplog.text
  prepare.assert_not_called()


def test_a_refused_manual_claim_removes_its_unstarted_container(monkeypatch, tmp_path):
  monkeypatch.setattr(ride.root, 'prepare_container', lambda launch: 'prepared-container')
  remove = MagicMock()
  monkeypatch.setattr(ride.root.subprocess, 'run', remove)

  def claim():
    raise ValueError('claim check: superseded')

  with pytest.raises(ValueError, match='superseded'):
    ride.root.run_manual_started_party(
      _docker_launch(), _workspace(tmp_path), credential_scope=_scope(), claim=claim
    )
  assert remove.call_args.args[0] == ['docker', 'rm', '-f', 'prepared-container']


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('boxed', [False, True])
def test_launches_without_a_store_get_no_mint_environment_or_mount(
  monkeypatch, tmp_path, manual, boxed
):
  monkeypatch.setattr(ride.root, 'broker_enabled', lambda: False)
  captured = {}

  def prepare(launch):
    captured['env'] = launch.env
    captured['mounts'] = launch.extra_mounts
    return 'container'

  def run(command, **kwargs):
    if 'env' in kwargs:
      captured['env'] = kwargs['env']
    return MagicMock(returncode=0)

  monkeypatch.setattr(ride.root, 'prepare_container', prepare)
  monkeypatch.setattr(ride.root.subprocess, 'run', run)
  monkeypatch.setattr(ride.root, 'attach_interactive', lambda container: 0)
  workspace = _workspace(tmp_path, Isolation.BOXED if boxed else Isolation.UNBOXED)
  launch = (
    _docker_launch()
    if boxed
    else ride.root.ProcessLaunch(['do-ride'], str(workspace.tree), {'RIDE_BRO': 'bro-dev'}, False)
  )
  if manual:
    ride.root.run_manual_started_party(
      launch, workspace, credential_scope=_scope(), claim=lambda: None
    )
  else:
    ride.root.run_started_party(
      lambda: nullcontext(launch),
      workspace,
      **root_authority(mission(values={'timeout': None})),
      runtime_bundle=MagicMock(),
      container_runtime=MagicMock(),
    )
  assert MINT_DIR_ENV not in captured['env']
  assert not any(str(CONTAINER_MINT_DIR) in mount for mount in captured.get('mounts', ()))
