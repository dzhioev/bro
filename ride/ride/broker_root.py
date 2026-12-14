"""Broker-root composition over registered worker types."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from bro.artifact import EXPORT, FETCH, LIST, LOCATE, MINT, SHARE
from bro.authority.rules import Mission
from bro.broker.dispatcher import PING, Broker, ping_handler
from bro.broker.journal import Journal
from bro.broker.spawn import LaunchSpec
from bro.broker.transports.tcp import TcpServerTransport
from bro.mission_types import MissionType, installed_types
from bro.quest import BRO, LAUNCH
from bro.workspace.paths import launch_dir
from ride.artifacts import ArtifactAccess, ArtifactControl, JobArtifacts
from ride.authority_launch import LaunchPreparation
from ride.bro_worker import BroFacts, Placement
from ride.configuration_snapshot import ConfigurationSnapshot, SummonAllowance
from ride.launch_control import LaunchControl
from ride.launcher import InProcessLauncher, broker_bind_hosts, open_launcher, read_parent
from ride.operator import (
  ARTIFACT_FETCH,
  ARTIFACT_LIST,
  ARTIFACT_SHARE,
  OperatorControl,
  publish_mission,
)
from ride.peer_facts import PeerFacts, WorkerFacts
from ride.workspace.metadata import Isolation

if TYPE_CHECKING:
  from bro.broker.execution import ChannelStart, WorkerExecution
  from ride.launch_reports import WorkerStarted
  from ride.runtime_bundle import RuntimeBundle
  from ride.workspace.docker import ContainerRuntimeResolver
  from ride.workspace.model import Workspace


@dataclass
class RideHost:
  ride: str
  peers: PeerFacts
  artifacts: ArtifactControl
  session_env: dict[str, str]


def run_root_via_broker(
  launch: LaunchSpec | Callable[[], LaunchSpec],
  *,
  workspace: Workspace,
  bro: str,
  mission: Mission,
  session_env: Mapping[str, str] = MappingProxyType({}),
  container_runtime: ContainerRuntimeResolver,
  runtime_bundle: RuntimeBundle,
  types: Mapping[str, type[MissionType]] | None = None,
  root_allowance: SummonAllowance,
  continuable: Callable[[int], bool] | None = None,
) -> int:
  """Run a root peer and serve launch through the installed worker types."""
  reading = cast(ConfigurationSnapshot, mission.reading)
  facts = PeerFacts(
    WorkerFacts(
      type=BRO,
      workspace=None,
      record=replace(mission, reading=None),
      allowance=root_allowance,
      extension=BroFacts(
        bro=bro,
        placement=Placement('start', Isolation(cast(str, mission.descriptor.values['placement']))),
      ),
    )
  )

  def register_applier(mission_id, applier):
    facts.for_mission(mission_id).credential_applier = applier

  with open_launcher(
    workspace, runtime_bundle, container_runtime, reading, register_applier
  ) as launcher:
    return _run_broker(
      launcher.root(launch, continuable), launcher, facts, reading, mission, session_env, types
    )


def _run_broker(
  root: WorkerExecution[ChannelStart, WorkerStarted],
  launcher: InProcessLauncher,
  facts: PeerFacts,
  reading: ConfigurationSnapshot,
  mission: Mission,
  session_env: Mapping[str, str],
  types: Mapping[str, type[MissionType]] | None,
) -> int:
  ride = launcher.name
  artifacts = ArtifactAccess(ride, launcher.artifacts)
  artifact_control = ArtifactControl(artifacts, facts)
  facade = Broker(
    TcpServerTransport(broker_bind_hosts()),
    job_output=JobArtifacts(artifacts, facts, launcher.artifacts),
    journal=Journal(before_accept=partial(publish_mission, ride)),
  )
  operator = OperatorControl(facade, root=ride, runtime=launcher.runtime_reference, peers=facts)
  facts.bind_journal(facade.journal)
  host = RideHost(
    ride=ride,
    peers=facts,
    artifacts=artifact_control,
    session_env=dict(session_env),
  )
  classes = installed_types() if types is None else dict(types)
  for name, worker_type in classes.items():
    if worker_type.name != name:
      raise ValueError(f'worker type mapping key {name!r} names class {worker_type.name!r}')
  mission_types = {name: worker_type(host) for name, worker_type in classes.items()}

  def parent_context(mission: str):
    record = facade.journal.records[mission]
    return read_parent(
      facts.describe(mission),
      facts.records_directory(mission),
      facts.for_mission(mission).member,
      record.trail_id,
    )

  control = LaunchControl(
    ride=ride,
    types=mission_types,
    peers=facts,
    journal=facade.journal,
    audit_file=launch_dir() / f'{ride}.jsonl',
    runtime_reference=launcher.runtime_reference,
    session_env=session_env,
    workers=launcher,
    share_artifacts=artifacts.share,
    installation=reading.installation,
    launcher=LaunchPreparation(reading, parent_context),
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

  return facade.run_worker(
    root,
    type=BRO,
    end_on_sigterm=True,
    lifetime=lifetime,
    timeout=None
    if mission.descriptor.values['timeout'] == 'none'
    else cast(int, mission.descriptor.values['timeout']),
    on_started=facts.started,
  )
