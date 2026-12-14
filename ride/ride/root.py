import contextlib
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from types import MappingProxyType

from bro.authority.rules import Mission
from bro.base import log
from bro.broker.environment import BROKER_CHANNEL, BROKER_UPSTREAM
from ride.configuration_snapshot import SummonAllowance
from ride.runtime_bundle import RuntimeBundle
from ride.workspace.containers import attach_interactive, broker_enabled
from ride.workspace.docker import (
  ContainerRuntimeResolver,
  Launch as DockerLaunch,
  prepare_container,
)
from ride.workspace.model import Workspace
from ride.workspace.store import ScopedSecrets, log_scoped_secrets


@dataclass(frozen=True)
class ProcessLaunch:
  """A supervision-neutral process launch with a complete environment snapshot."""

  command: list[str]
  cwd: str
  env: dict[str, str]
  interactive: bool


def _run_via_broker(
  launch: DockerLaunch | ProcessLaunch,
  workspace: Workspace,
  *,
  mission: Mission,
  root_allowance: SummonAllowance,
  session_env: Mapping[str, str],
  container_runtime: ContainerRuntimeResolver,
  runtime_bundle: RuntimeBundle,
) -> int:
  from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT, CONTAINER_MINT_DIR, MINT_DIR_ENV
  from ride.artifacts import mint_dir, mint_mount, view_mount
  from ride.broker_root import run_root_via_broker
  from ride.workspace.spawn import DockerLaunchSpec, ProcessLaunchSpec

  launch_env = dict(launch.env)
  if isinstance(launch, DockerLaunch):
    launch_env[MINT_DIR_ENV] = str(CONTAINER_MINT_DIR)
    artifacts_mount = view_mount(
      workspace.name,
      workspace.name,
      PurePosixPath(CONTAINER_ARTIFACTS_ROOT),
    )
    broker_launch = DockerLaunchSpec(
      replace(
        launch,
        env=launch_env,
        extra_mounts=(
          *launch.extra_mounts,
          artifacts_mount,
          mint_mount(workspace.name, workspace.name),
        ),
      ),
      capture_output=False,
    )
  else:
    launch_env[MINT_DIR_ENV] = str(mint_dir(workspace.name, workspace.name))
    broker_launch = ProcessLaunchSpec(
      command=launch.command,
      cwd=launch.cwd,
      env=launch_env,
      interactive=launch.interactive,
    )
  return run_root_via_broker(
    broker_launch,
    workspace=workspace,
    bro=launch.env['RIDE_BRO'],
    mission=mission,
    root_allowance=root_allowance,
    session_env=session_env,
    container_runtime=container_runtime,
    runtime_bundle=runtime_bundle,
  )


def _run_direct(launch: DockerLaunch | ProcessLaunch) -> int:
  if isinstance(launch, ProcessLaunch):
    env = dict(launch.env)
    env.pop(BROKER_CHANNEL, None)
    env.pop(BROKER_UPSTREAM, None)
    return subprocess.run(launch.command, cwd=launch.cwd, env=env).returncode
  container_id = prepare_container(launch)
  if launch.tty:
    return attach_interactive(container_id)
  return subprocess.run(['docker', 'start', '-a', container_id]).returncode


def run_started_party(
  launch: DockerLaunch | ProcessLaunch,
  workspace: Workspace,
  *,
  mission: Mission,
  root_allowance: SummonAllowance,
  session_env: Mapping[str, str] = MappingProxyType({}),
  credential_scope: ScopedSecrets,
  container_runtime: ContainerRuntimeResolver,
  runtime_bundle: RuntimeBundle,
) -> int:
  """Supervise a started party's first session and record how it ended.

  `session_env` is the launch's `--env` additions, which every session the
  party spawns carries like the first."""
  log_scoped_secrets(
    workspace.name,
    credential_scope.required,
    credential_scope.optional,
  )
  workspace.clear_session_end()

  if broker_enabled():
    code = _run_via_broker(
      launch,
      workspace,
      mission=mission,
      root_allowance=root_allowance,
      session_env=session_env,
      container_runtime=container_runtime,
      runtime_bundle=runtime_bundle,
    )
  elif mission.descriptor.values['timeout'] != 'none':
    log.error('execution check: bro.timeout: finite deadlines require broker supervision')
    code = 1
  else:
    code = _run_direct(launch)
  workspace.record_session_end(code)
  return code


def run_manual_started_party(
  launch: DockerLaunch | ProcessLaunch,
  workspace: Workspace,
  *,
  credential_scope: ScopedSecrets,
  claim: Callable[[], object],
  applier_root: str | None = None,
  applier_mission: str | None = None,
) -> int:
  """Run a manually started party on its summoner's provisioned channel."""
  log_scoped_secrets(
    workspace.name,
    credential_scope.required,
    credential_scope.optional,
  )
  workspace.clear_session_end()
  if isinstance(launch, DockerLaunch):
    with contextlib.ExitStack() as cleanup:
      container_id = prepare_container(launch)
      cleanup.callback(
        subprocess.run, ['docker', 'rm', '-f', container_id], check=True, capture_output=True
      )
      claim()
      cleanup.pop_all()
    from ride.credential_applier import CredentialApplier
    from ride.workspace.docker import IMAGE_ENV

    applier = CredentialApplier(
      {**IMAGE_ENV, **launch.env, 'BRO_STORE': '/home/ride/.bro'}, container_id
    )
    with _manual_applier(applier_root, applier_mission, applier, workspace):
      if launch.tty:
        code = attach_interactive(container_id)
      else:
        code = subprocess.run(['docker', 'start', '-a', container_id]).returncode
  else:
    from ride.credential_applier import CredentialApplier

    claim()
    with _manual_applier(applier_root, applier_mission, CredentialApplier(launch.env), workspace):
      code = subprocess.run(launch.command, cwd=launch.cwd, env=launch.env).returncode
  workspace.record_session_end(code)
  return code


@contextlib.contextmanager
def _manual_applier(root, mission, applier, workspace):
  if root is None and mission is None:
    yield
    return
  if root is None or mission is None:
    raise ValueError('manual credential applier needs root and mission')
  from ride.manual_credentials import connected_applier

  with connected_applier(root, mission, applier, workspace.path):
    yield
