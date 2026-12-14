"""Broker-root composition over registered worker types."""

from __future__ import annotations

import contextlib
import socket
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, cast

from bro.artifact import EXPORT, FETCH, LIST, LOCATE, MINT, SHARE
from bro.authority.rules import Mission
from bro.base import log
from bro.broker.dispatcher import PING, Broker, ping_handler
from bro.broker.journal import Journal
from bro.broker.spawn import LaunchSpec
from bro.broker.transports.tcp import LOCAL_HOST, TcpServerTransport
from bro.mission_types import MissionType, installed_types
from bro.quest import BRO, LAUNCH
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT, launch_dir
from ride.artifacts import ArtifactControl, ArtifactStore, JobArtifacts
from ride.authority_launch import LaunchPreparation
from ride.bro_worker import BroFacts, Placement
from ride.configuration_snapshot import ConfigurationSnapshot, SummonAllowance
from ride.launch_control import LaunchControl
from ride.operator import (
  ARTIFACT_FETCH,
  ARTIFACT_LIST,
  ARTIFACT_SHARE,
  OperatorControl,
  publish_mission,
)
from ride.peer_facts import PeerFacts, WorkerFacts
from ride.runtime_bundle import RuntimeBundle
from ride.session_worker import SessionSpawner
from ride.worker_container import WorkerContainerSpawner
from ride.workspace.docker import ContainerRuntimeResolver, bridge_gateway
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


@dataclass
class RideHost:
  workspace: Workspace
  peers: PeerFacts
  artifacts: ArtifactControl
  journal: Any
  session_env: dict[str, str]
  runtime_bundle: RuntimeBundle


def broker_bind_hosts() -> list[str]:
  """Every address a session's channels must answer on."""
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


def run_root_via_broker(
  launch: LaunchSpec,
  *,
  workspace: Workspace,
  bro: str,
  mission: Mission,
  session_env: Mapping[str, str] = MappingProxyType({}),
  container_runtime: ContainerRuntimeResolver,
  runtime_bundle: RuntimeBundle,
  types: Mapping[str, type[MissionType]] | None = None,
  root_allowance: SummonAllowance,
) -> int:
  """Run a root peer and serve launch through the installed worker types."""
  reading = cast(ConfigurationSnapshot, mission.reading)
  party_members = PartyMembers()

  def register_applier(mission_id, applier):
    facts.for_mission(mission_id).credential_applier = applier

  docker_spawner = DockerSpawner(
    host_log=workspace.host_log, party_members=party_members, credentials=register_applier
  )
  process_spawner = ProcessSpawner(
    host_log=workspace.host_log, party_members=party_members, credentials=register_applier
  )
  exec_spawner = ExecSpawner(party_members, credentials=register_applier)
  root_extension = BroFacts(
    bro=bro,
    placement=Placement('start', workspace.isolation),
  )
  facts = PeerFacts(
    WorkerFacts(
      type=BRO,
      workspace=workspace.name,
      tree=workspace.tree,
      record=replace(mission, reading=None),
      allowance=root_allowance,
      artifact_view=(
        PurePosixPath(CONTAINER_ARTIFACTS_ROOT) if isinstance(launch, DockerLaunchSpec) else None
      ),
      extension=root_extension,
    ),
    root_tree=workspace.tree,
    root_path=workspace.path,
  )
  artifacts = ArtifactStore(workspace, root_boxed=isinstance(launch, DockerLaunchSpec))
  if not isinstance(launch, (DockerLaunchSpec, ProcessLaunchSpec)):
    raise TypeError(f'unsupported root launch {type(launch).__name__}')
  session_spawner = SessionSpawner(
    docker_spawner,
    process_spawner,
    exec_spawner,
    runtime_bundle,
    container_runtime,
    facts,
    artifacts,
  )
  worker_container_spawner = WorkerContainerSpawner(
    docker_spawner,
    container_runtime,
    facts,
    artifacts,
  )
  artifact_control = ArtifactControl(artifacts, facts)
  facade = Broker(
    TcpServerTransport(broker_bind_hosts()),
    job_output=JobArtifacts(artifacts, facts),
    journal=Journal(before_accept=partial(publish_mission, workspace.name)),
  )
  operator = OperatorControl(
    facade, root=workspace.name, runtime=runtime_bundle.reference, peers=facts
  )
  facts.bind_journal(facade.journal)
  host = RideHost(
    workspace=workspace,
    peers=facts,
    artifacts=artifact_control,
    journal=facade.journal,
    session_env=dict(session_env),
    runtime_bundle=runtime_bundle,
  )
  classes = installed_types() if types is None else dict(types)
  for name, worker_type in classes.items():
    if worker_type.name != name:
      raise ValueError(f'worker type mapping key {name!r} names class {worker_type.name!r}')
  mission_types = {name: worker_type(host) for name, worker_type in classes.items()}
  control = LaunchControl(
    ride=workspace.name,
    types=mission_types,
    peers=facts,
    journal=facade.journal,
    audit_file=launch_dir() / f'{workspace.name}.jsonl',
    runtime_bundle=runtime_bundle,
    session_env=session_env,
    worker_container_spawner=worker_container_spawner,
    session_spawner=session_spawner,
    installation=reading.installation,
    launcher=LaunchPreparation(reading, facts.launch_parent),
  )
  facade.on(PING, ping_handler)
  facade.on(LAUNCH, control.handle)
  facade.on('authority', control.authority)
  operator.on('operator.commit', control.commit)
  operator.on('operator.claim', control.claim)
  operator.on('operator.override', control.override)
  operator.on('operator.applier', control.credential_overrides.register)
  facade.on('credentials.attach', control.credential_overrides.attach)
  facade.on('credentials.work', control.credential_overrides.work)
  facade.on('credentials.acknowledge', control.credential_overrides.acknowledge)
  facade.on('credentials.close', control.credential_overrides.close)
  facade.subscribe(control.credential_overrides.observe)
  facade.on(MINT, artifact_control.mint)
  facade.on(FETCH, artifact_control.fetch)
  facade.on(LOCATE, artifact_control.locate)
  facade.on(LIST, artifact_control.listing)
  facade.on(SHARE, artifact_control.share)
  facade.on(EXPORT, artifact_control.export)
  operator.on(ARTIFACT_SHARE, artifact_control.host_share)
  operator.on(ARTIFACT_FETCH, artifact_control.host_fetch)
  operator.on(ARTIFACT_LIST, artifact_control.host_listing)
  facade.subscribe(facts.observe_journal)
  facade.subscribe(control.audit_event)
  facade.subscribe(control.observe_journal)
  for worker_type in mission_types.values():
    for subscriber in worker_type.subscribers():
      facade.subscribe(subscriber)

  @contextlib.asynccontextmanager
  async def lifetime(context):
    async with operator.lifetime(context), control.credential_overrides.lifetime():
      yield

  with contextlib.closing(artifacts):
    return facade.run(
      launch,
      session_spawner,
      type=BRO,
      grace_period=SESSION_GRACE_PERIOD,
      end_on_sigterm=True,
      lifetime=lifetime,
      timeout=None
      if mission.descriptor.values['timeout'] == 'none'
      else cast(int, mission.descriptor.values['timeout']),
    )
