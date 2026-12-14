"""Start root and summoned session workers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from bro.broker.spawn import LaunchSpec, Spawner
from bro.monitor import party_member_dir
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT, workspace_dir
from ride import bro_worker
from ride.bro_worker import Placement, SummonLaunchSpec, bro_facts, workspace_isolation
from ride.workspace.metadata import Isolation
from ride.workspace.spawn import DockerLaunchSpec, ExecLaunchSpec, ProcessLaunchSpec

if TYPE_CHECKING:
  from bro.broker.brotocol import Talk
  from bro.broker.spawn import ChildHandle
  from bro.broker.transport import Provisioned
  from ride.artifacts import ArtifactStore
  from ride.peer_facts import PeerFacts
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntimeResolver
  from ride.workspace.spawn import DockerSpawner, ExecSpawner, ProcessSpawner


@dataclass(frozen=True)
class SummonSession(LaunchSpec):
  spec: SummonLaunchSpec


class SessionSpawner(Spawner):
  """Lower a party start or join off-loop and dispatch its concrete launch."""

  def __init__(
    self,
    docker: DockerSpawner,
    process: ProcessSpawner,
    exec_spawner: ExecSpawner,
    runtime_bundle: RuntimeBundle,
    container_runtime: ContainerRuntimeResolver,
    facts: PeerFacts,
    artifacts: ArtifactStore,
  ):
    self._docker = docker
    self._process = process
    self._exec = exec_spawner
    self._runtime_bundle = runtime_bundle
    self._container_runtime = container_runtime
    self._facts = facts
    self._artifacts = artifacts

  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    if isinstance(launch, DockerLaunchSpec):
      return await self._docker.spawn(launch, channel, mission, talk)
    if isinstance(launch, ProcessLaunchSpec):
      return await self._process.spawn(launch, channel, mission, talk)
    if not isinstance(launch, SummonSession):
      raise TypeError(f'unsupported session launch {type(launch).__name__}')
    return await self._spawn_summoned(launch.spec, channel, mission, talk)

  async def _spawn_summoned(
    self, launch: SummonLaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    child_name = bro_worker._workspace_name(channel.channel)
    if launch.party == 'join':
      isolation = workspace_isolation(launch.parent)
      facts = self._facts.for_mission(mission)
      facts.extension = replace(
        bro_facts(facts), placement=Placement('join', isolation), member=child_name
      )
      self._facts.note_workspace(
        mission,
        launch.parent,
        records=party_member_dir(workspace_dir(launch.parent), child_name),
        artifact_view=(
          PurePosixPath(CONTAINER_ARTIFACTS_ROOT) if isolation is Isolation.BOXED else None
        ),
      )
      lowered = await asyncio.to_thread(
        bro_worker._lower_join,
        launch,
        child_name,
        self._runtime_bundle,
        self._artifacts,
      )
    else:
      self._facts.note_workspace(
        mission,
        child_name,
        artifact_view=(
          PurePosixPath(CONTAINER_ARTIFACTS_ROOT) if launch.isolation is Isolation.BOXED else None
        ),
      )
      lowered = await asyncio.to_thread(
        bro_worker._lower_summon,
        launch,
        child_name,
        self._runtime_bundle,
        self._container_runtime,
        self._artifacts,
      )
    if isinstance(lowered, DockerLaunchSpec):
      return await self._docker.spawn(lowered, channel, mission, talk)
    if isinstance(lowered, ExecLaunchSpec):
      return await self._exec.spawn(lowered, channel, mission, talk)
    return await self._process.spawn(lowered, channel, mission, talk)
