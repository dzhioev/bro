"""Lower and start a session worker in a new party or an existing one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from bro.broker.execution import ChannelStart
from bro.monitor import party_member_dir
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT
from ride import bro_worker
from ride.bro_worker import SummonLaunchSpec
from ride.launch_reports import WorkerStarted
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace
from ride.workspace.spawn import DockerLaunchSpec, ExecLaunchSpec, ProcessLaunchSpec

if TYPE_CHECKING:
  from bro.broker.spawn import ChildHandle
  from ride.artifact_bytes import ArtifactBytes
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntimeResolver
  from ride.workspace.spawn import DockerSpawner, ExecSpawner, ProcessSpawner


class SessionLauncher:
  def __init__(
    self,
    docker: DockerSpawner,
    process: ProcessSpawner,
    exec_spawner: ExecSpawner,
    runtime_bundle: RuntimeBundle,
    container_runtime: ContainerRuntimeResolver,
    artifacts: ArtifactBytes,
  ):
    self._docker = docker
    self._process = process
    self._exec = exec_spawner
    self._runtime_bundle = runtime_bundle
    self._container_runtime = container_runtime
    self._artifacts = artifacts

  async def start_root(
    self, launch: DockerLaunchSpec | ProcessLaunchSpec, request: ChannelStart
  ) -> ChildHandle:
    spawner = self._docker if isinstance(launch, DockerLaunchSpec) else self._process
    return await spawner.spawn(launch, request.channel, request.mission, request.talk)

  async def start(
    self, launch: SummonLaunchSpec, request: ChannelStart, before_spawn: Callable[[str], None]
  ) -> tuple[WorkerStarted, ChildHandle]:
    lowered, started = await asyncio.to_thread(self._prepare, launch, request.channel.channel)
    if isinstance(lowered, DockerLaunchSpec):
      spawner = self._docker
    elif isinstance(lowered, ExecLaunchSpec):
      spawner = self._exec
    else:
      spawner = self._process
    await asyncio.to_thread(before_spawn, started.workspace)
    return started, await spawner.spawn(lowered, request.channel, request.mission, request.talk)

  def _prepare(
    self, launch: SummonLaunchSpec, channel: str
  ) -> tuple[DockerLaunchSpec | ExecLaunchSpec | ProcessLaunchSpec, WorkerStarted]:
    child_name = bro_worker._workspace_name(channel)
    if launch.party == 'join':
      lowered = bro_worker._lower_join(launch, child_name, self._runtime_bundle, self._artifacts)
      workspace = Workspace.open(launch.parent)
      member = child_name
    else:
      lowered = bro_worker._lower_summon(
        launch, child_name, self._runtime_bundle, self._container_runtime, self._artifacts
      )
      workspace = Workspace.open(child_name)
      member = None
    return lowered, session_started(workspace, member)


def session_started(workspace: Workspace, member: str | None = None) -> WorkerStarted:
  return WorkerStarted(
    workspace.name,
    workspace.isolation,
    workspace.tree,
    workspace.path if member is None else party_member_dir(workspace.path, member),
    member=member,
    artifact_view=(
      PurePosixPath(CONTAINER_ARTIFACTS_ROOT) if workspace.isolation is Isolation.BOXED else None
    ),
  )
