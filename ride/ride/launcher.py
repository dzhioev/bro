"""In-process launcher for a tree's workers."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from bro.base import log
from bro.broker.execution import ChannelStart, LocalExecution, WorkerExecution
from bro.broker.job import CommandJob, job_execution
from bro.broker.transports.tcp import LOCAL_HOST
from bro.mission_types import Container, LaunchRequest, PeerDescription
from bro.monitor import trail_pointer
from ride.artifact_bytes import ArtifactBytes, artifact_store
from ride.bro_worker import SummonLaunchSpec
from ride.launch_reports import ParentContext, WorkerStarted
from ride.override_files import LocalOverrideFiles
from ride.session_worker import SessionLauncher, session_started
from ride.worker_container import WorkerContainerLaunch, WorkerContainerLauncher
from ride.workspace.docker import bridge_gateway
from ride.workspace.model import Workspace
from ride.workspace.spawn import (
  SESSION_GRACE_PERIOD,
  DockerLaunchSpec,
  DockerSpawner,
  ExecSpawner,
  PartyMembers,
  ProcessLaunchSpec,
  ProcessSpawner,
)

if TYPE_CHECKING:
  from bro.broker.spawn import LaunchSpec
  from ride.configuration_snapshot import ConfigurationSnapshot
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntimeResolver


class WorkerLauncher(Protocol):
  def session(
    self, launch: SummonLaunchSpec, before_spawn: Callable[[str], None]
  ) -> WorkerExecution[ChannelStart, WorkerStarted]: ...

  def container(
    self, request: LaunchRequest, run: Container, before_spawn: Callable[[str], None]
  ) -> WorkerExecution[ChannelStart, WorkerStarted]: ...

  def job(self, command: CommandJob, grace_period: float) -> WorkerExecution[Path, None]: ...

  def manual_location(self, mission: str, workspace: str) -> WorkerStarted: ...


class InProcessLauncher:
  def __init__(
    self,
    workspace: Workspace,
    runtime: RuntimeBundle,
    container_runtime: ContainerRuntimeResolver,
    artifacts: ArtifactBytes,
    snapshot: ConfigurationSnapshot,
  ):
    self.overrides = LocalOverrideFiles()
    register_applier = self.overrides.register_applier
    party = PartyMembers()
    docker = DockerSpawner(workspace.host_log, party, credentials=register_applier)
    process = ProcessSpawner(workspace.host_log, party, credentials=register_applier)
    execute = ExecSpawner(party, credentials=register_applier)
    self._sessions = SessionLauncher(
      docker, process, execute, runtime, container_runtime, artifacts
    )
    self._containers = WorkerContainerLauncher(docker, container_runtime, artifacts)
    self._workspace = workspace
    self._snapshot = snapshot
    self.name = workspace.name
    self.artifacts = artifacts
    self.runtime_reference = runtime.reference

  def root(
    self,
    prepare: LaunchSpec | Callable[[], LaunchSpec],
    continuable: Callable[[int], bool] | None,
  ) -> WorkerExecution[ChannelStart, WorkerStarted]:
    async def start(request: ChannelStart):
      launch = await asyncio.to_thread(prepare) if callable(prepare) else prepare
      if not isinstance(launch, (DockerLaunchSpec, ProcessLaunchSpec)):
        raise TypeError(f'unsupported root launch {type(launch).__name__}')
      report = session_started(self._workspace)
      if isinstance(launch, DockerLaunchSpec):
        report = replace(report, published_ports=tuple(launch.launch.published_ports))
      child = await self._sessions.start_root(launch, request)
      self.overrides.started(request.mission, report)
      return report, child

    async def check_continuation(code: int) -> bool:
      return continuable is not None and await asyncio.to_thread(continuable, code)

    return LocalExecution(start, SESSION_GRACE_PERIOD, continuable=check_continuation)

  def session(
    self, launch: SummonLaunchSpec, before_spawn: Callable[[str], None]
  ) -> WorkerExecution[ChannelStart, WorkerStarted]:
    launch = replace(launch, record=replace(launch.record, reading=self._snapshot))

    async def start(request: ChannelStart):
      report, child = await self._sessions.start(launch, request, before_spawn)
      self.overrides.started(request.mission, report)
      return report, child

    return LocalExecution(start, SESSION_GRACE_PERIOD)

  def container(
    self, request: LaunchRequest, run: Container, before_spawn: Callable[[str], None]
  ) -> WorkerExecution[ChannelStart, WorkerStarted]:
    launch = WorkerContainerLaunch(
      type=request.type,
      spec=run.spec,
      passes=request.passes,
    )
    return LocalExecution(
      partial(self._containers.start, launch, before_spawn=before_spawn), run.grace_period
    )

  def job(self, command: CommandJob, grace_period: float) -> WorkerExecution[Path, None]:
    return job_execution(command, grace_period)

  def manual_location(self, mission: str, workspace: str) -> WorkerStarted:
    report = replace(session_started(Workspace.open(workspace)), artifact_view=None)
    self.overrides.started(mission, report)
    return report


@contextlib.contextmanager
def open_launcher(
  workspace: Workspace,
  runtime: RuntimeBundle,
  container_runtime: ContainerRuntimeResolver,
  snapshot: ConfigurationSnapshot,
) -> Iterator[InProcessLauncher]:
  with artifact_store(workspace.name) as store:
    store.provision_mint(workspace.name)
    if workspace.isolation == 'boxed':
      store.view(workspace.name)
    yield InProcessLauncher(workspace, runtime, container_runtime, store, snapshot)


def read_parent(
  owner: PeerDescription, records: Path, member: str | None, journal_trail: str | None
) -> ParentContext:
  workspace = Workspace.open(owner.workspace)
  attribution: dict[str, Any] = {'workspace': owner.workspace, 'type': owner.type}
  if owner.extension is not None:
    attribution['extension'] = dict(owner.extension.view())
  trail_id = trail_pointer.read(trail_pointer.session_pointer(records)) or journal_trail
  if trail_id is not None:
    attribution['trail_id'] = trail_id
  return ParentContext(
    replace(owner, mission_record=None),
    attribution,
    workspace.attachments,
    workspace.isolation,
    member,
  )


def broker_bind_hosts() -> list[str]:
  """Every address a worker's channels must answer on."""
  gateway = bridge_gateway()
  if gateway is None or gateway == LOCAL_HOST:
    return [LOCAL_HOST]
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    try:
      probe.bind((gateway, 0))
    except OSError:
      log.verbose('docker bridge gateway %s is not an address of this host', gateway)
      return [LOCAL_HOST]
  return [LOCAL_HOST, gateway]
