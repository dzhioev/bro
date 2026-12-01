"""The registered bro worker type and its summon lowering.

`SummonSpawner` lowers starts and joins off-loop, then delegates the resulting Docker, process, or exec launch to its workspace spawner.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Optional, Protocol, cast

from bro.authority.patterns import Descriptor
from bro.authority.records import dump_request
from bro.authority.rules import Mission, Prepared
from bro.base import log
from bro.monitor import party_member_dir
from bro.quest import BRO
from bro.summon import (
  DEFAULT_TALK,
  DEFAULT_TIMEOUT,
  PARTY_MEMBER_ENV,
  summoned_child_env,
)
from bro.worker_types import (
  Expect,
  Extension,
  LaunchDenied,
  LaunchRequest,
  Spawn,
  UnattributablePeer,
  WorkerType,
)
from bro.workspace.paths import (
  CONTAINER_ARTIFACTS_ROOT,
  CONTAINER_MINT_DIR,
  MINT_DIR_ENV,
  workspace_dir,
)
from ride.attachments import (
  Attachment,
  AttachmentRequest,
  ResolvedAttachment,
  inherited_attachment,
  resolve_attachment,
)
from ride.workspace.metadata import Isolation

if TYPE_CHECKING:
  from bro.broker.brotocol import Talk
  from bro.broker.journal import Event, Record
  from bro.broker.spawn import ChildHandle
  from bro.broker.transport import Provisioned
  from ride.artifacts import ArtifactStore
  from ride.authority_reading import Reading
  from ride.peer_facts import PeerFacts, WorkerFacts
  from ride.runtime_bundle import RuntimeBundle
  from ride.session import ScopedLaunch, SessionSpec
  from ride.workspace.docker import ContainerRuntimeResolver
  from ride.workspace.spawn import (
    DockerLaunchSpec,
    DockerSpawner,
    ExecLaunchSpec,
    ExecSpawner,
    ProcessLaunchSpec,
    ProcessSpawner,
  )
  from ride.workspace.store import ScopedSecrets


def get_harness(name: str):
  from ride.harness import get_harness as resolve

  return resolve(name)


def default_hold(*, solo: bool, isolation: Isolation) -> str:
  from ride.flags import default_hold as resolve

  return resolve(solo=solo, isolation=isolation)


def record_resume_spec(*args, **kwargs):
  from ride.session import record_resume_spec as lower

  return lower(*args, **kwargs)


def started_party_launch(*args, **kwargs):
  from ride.session import started_party_launch as lower

  return lower(*args, **kwargs)


def boxed_member_launch(*args, **kwargs):
  from ride.session import boxed_member_launch as lower

  return lower(*args, **kwargs)


def prepared_unboxed_session_launch(*args, **kwargs):
  from ride.session import prepared_unboxed_session_launch as lower

  return lower(*args, **kwargs)


def workspace_isolation(name: str) -> Isolation:
  from ride.workspace.model import Workspace

  return Workspace.open(name).isolation


def workspace_attachments(name: str) -> tuple[Attachment, ...]:
  from ride.workspace.model import Workspace

  return Workspace.open(name).attachments


def summoned_attachment(
  target: str,
  attachable: bool,
  attachments: Sequence[Attachment],
  tree: Path,
  into: str | None,
) -> AttachmentRequest | None:
  """The attachment a summoned child of `target` starts with, from its summoner's
  `attachments` in `tree`, once its start is admitted."""
  if attachable:
    return inherited_attachment(attachments, tree, into)
  if into is not None:
    raise ValueError(f'content check: bro.into: {target} is not attachable')
  return None


class BroHost(Protocol):
  peers: Any
  reading: Reading
  workspace: Any
  journal: Any
  session_env: dict[str, str]
  summon_spawner: Any


@dataclass(frozen=True)
class SummonLaunchSpec:
  record: Mission
  prompt: str
  parent: str
  parent_tree: Path
  summoner: dict[str, Any] | None
  llm: str | None = None
  attachment: AttachmentRequest | None = None
  into: str | None = None
  share: tuple[str, ...] = ()
  env: dict[str, str] = field(default_factory=dict)

  @property
  def target(self) -> str:
    return cast(str, self.record.descriptor.values['target'])

  @property
  def harness(self) -> str:
    return cast(str, self.record.descriptor.values['harness'])

  @property
  def hold(self) -> str:
    return cast(str, self.record.descriptor.values['hold'])

  @property
  def party(self) -> Literal['start', 'join']:
    return 'join' if self.record.descriptor.values['placement'] == 'join' else 'start'

  @property
  def isolation(self) -> Isolation | None:
    placement = self.record.descriptor.values['placement']
    return None if placement == 'join' else Isolation(cast(str, placement))


def _workspace_name(channel: str) -> str:
  return f'broker-{channel}'


def _child_session_spec(
  launch: SummonLaunchSpec,
  workspace_name: str,
  runtime_reference: Optional[str],
  *,
  isolation: Optional[Isolation] = None,
) -> SessionSpec:
  """The summoned child as an unpinned solo `SessionSpec` on its admitted recipe.

  A started party records its resume variant;
  a joined member uses the spec only to build its `do-ride` argv and environment."""
  from ride.authority_scope import checked_recipe
  from ride.session import SessionSpec

  harness = get_harness(launch.harness)
  resolved_isolation = launch.isolation if isolation is None else isolation
  if resolved_isolation is None:
    raise ValueError('summoned session isolation is unresolved')
  spec = checked_recipe(
    launch.record.descriptor,
    cast('Reading', launch.record.reading),
    None if launch.llm is None else (launch.llm, 'summon llm'),
  )
  return SessionSpec(
    name=workspace_name,
    repo=None,
    harness=harness.name,
    workspace_pinned=False,
    isolation=resolved_isolation,
    drop=True,
    no_trails=False,
    hold=launch.hold
    if launch.hold is not None
    else default_hold(solo=True, isolation=resolved_isolation),
    cred=[],
    grant=[],
    revoke=[],
    llm=None,
    resolved_recipe=spec.dump(),
    authority_request=dump_request(launch.record.request, launch.record.descriptor),
    mission=launch.record,
    operator_values=sorted(launch.record.operator_values),
    solo=True,
    resume=False,
    into=launch.into,
    bro=launch.target,
    prompt=launch.prompt,
    subject=launch.prompt,
    runtime_bundle=runtime_reference,
    env=dict(launch.env),
  )


def _child_launch_scope(
  launch: SummonLaunchSpec,
) -> tuple[ScopedLaunch, ScopedSecrets]:
  from ride.authority_launch import credentials_for, hydrate
  from ride.session import ScopedLaunch

  scoped = credentials_for(launch.record)
  files, kinds = hydrate(scoped)
  return ScopedLaunch(
    scoped=scoped, store=files, hydrated_kinds=kinds, mission=launch.record
  ), scoped


def _lower_summon(
  launch: SummonLaunchSpec,
  workspace_name: str,
  runtime_bundle: RuntimeBundle,
  container_runtime: ContainerRuntimeResolver,
  artifacts: ArtifactStore,
) -> DockerLaunchSpec | ProcessLaunchSpec:
  """Prepare a summoned started party in its requested isolation."""

  if launch.party != 'start' or launch.isolation is None:
    raise ValueError('started-party lowering needs a start request with an isolation')
  with resolve_attachment(launch.attachment, workspace_name) as resolved:
    return _lower_resolved_summon(
      launch, workspace_name, runtime_bundle, container_runtime, artifacts, resolved
    )


def _lower_resolved_summon(
  launch: SummonLaunchSpec,
  workspace_name: str,
  runtime_bundle: RuntimeBundle,
  container_runtime: ContainerRuntimeResolver,
  artifacts: ArtifactStore,
  resolved: ResolvedAttachment | None,
) -> DockerLaunchSpec | ProcessLaunchSpec:
  from ride.artifacts import mint_mount, view_mount
  from ride.root import ProcessLaunch
  from ride.workspace.model import Workspace
  from ride.workspace.spawn import DockerLaunchSpec, ProcessLaunchSpec
  from ride.workspace.store import log_scoped_secrets

  if launch.isolation is None:
    raise ValueError('started party has no isolation')
  base_ref = None if resolved is None else resolved.base
  attachments = () if resolved is None else (resolved.attachment,)
  spec = _child_session_spec(launch, workspace_name, runtime_bundle.recorded_reference)
  launch_scope, scoped = _child_launch_scope(launch)
  if launch.isolation is Isolation.BOXED:
    container_runtime.resolve()
  workspace = Workspace.ensure(workspace_name, attachments, launch.isolation, throwaway=True)
  record_resume_spec(workspace, spec)
  mint_directory = artifacts.provision_mint(workspace_name)
  session_env = summoned_child_env(launch.summoner)
  session_env[MINT_DIR_ENV] = str(
    CONTAINER_MINT_DIR if launch.isolation is Isolation.BOXED else mint_directory
  )
  mounts: tuple[str, ...] = ()
  temporary_store: Optional[Path] = None
  if launch.isolation is Isolation.BOXED:
    artifacts.view(workspace_name)
    mounts = (
      view_mount(
        artifacts.ride,
        workspace_name,
        PurePosixPath(CONTAINER_ARTIFACTS_ROOT),
      ),
      mint_mount(artifacts.ride, workspace_name),
    )
  else:
    temporary_store = Path(tempfile.mkdtemp(prefix=f'ride-{workspace_name}-store-'))
  with contextlib.ExitStack() as cleanup:
    if temporary_store is not None:
      cleanup.callback(shutil.rmtree, temporary_store)
    artifacts.share(launch.share, to=workspace_name, by=launch.parent)
    prepared = started_party_launch(
      spec,
      workspace,
      base_ref,
      launch_scope,
      runtime_bundle=runtime_bundle,
      container_runtime=container_runtime,
      env=session_env,
      mounts=mounts,
      credential_directory=(
        workspace.path / 'credentials' if temporary_store is None else temporary_store / 'store'
      ),
      install_directory=(
        workspace.path / 'environment'
        if temporary_store is None
        else temporary_store / 'environment'
      ),
    )
    log_scoped_secrets(f'summoned {launch.target}', scoped.required, scoped.optional)
    if not isinstance(prepared, ProcessLaunch):
      return DockerLaunchSpec(prepared)
    if temporary_store is None:
      raise ValueError('an unboxed summon has no private credential store')
    lowered = ProcessLaunchSpec(
      command=prepared.command,
      cwd=prepared.cwd,
      env=prepared.env,
      interactive=False,
      capture_output=True,
      workspace=workspace.name,
      cleanup_directory=str(temporary_store),
    )
    cleanup.pop_all()
    return lowered


def _joined_ride_command(launch: SummonLaunchSpec) -> str:
  import shlex

  from bro.authority.authority import Entry, Pair, partition
  from bro.authority.syntax import render_entry, render_permission

  parts = ['summon', '--join', '--hold', launch.hold, '--harness', launch.harness]
  requested = launch.record.request
  if launch.llm is not None:
    parts.extend(['--llm', launch.llm])
  reading = cast('Reading', launch.record.reading)
  types = tuple(reading.installation.declarations)
  for flag, authority in (('--grant', requested.gift), ('--limit', requested.cap)):
    for region in partition(authority.permissions()):
      pair = authority.evaluate_region(region, launch.record.descriptor, types)
      if pair.is_empty:
        if flag == '--limit':
          parts.extend(['--revoke', render_permission(region)])
      elif flag == '--grant' or pair != Pair.top(region.type, types):
        parts.extend([flag, render_entry(Entry(region, pair), types)])
  for name, value in requested.values.items():
    if name.startswith('cred.'):
      kind = name.removeprefix('cred.')
      parts.extend(['--pass', f'{kind}+{value}'])
    elif name == 'export' and value is True:
      parts.append('--export')
    elif name in ('add', 'drop'):
      for kind in sorted(cast(frozenset[str], value)):
        parts.extend(['--grant' if name == 'add' else '--revoke', kind])
  for ref in launch.share:
    parts.extend(['--share', ref])
  parts.extend([launch.target, launch.prompt])
  return shlex.join(parts)


def _lower_join(
  launch: SummonLaunchSpec,
  member: str,
  runtime_bundle: RuntimeBundle,
  artifacts: ArtifactStore,
) -> ProcessLaunchSpec | ExecLaunchSpec:
  """Prepare a member beside its summoner: a process in an unboxed party's
  tree, an exec into a boxed party's running container."""
  from ride.workspace.model import Workspace
  from ride.workspace.spawn import ExecLaunchSpec, ProcessLaunchSpec
  from ride.workspace.store import log_scoped_secrets

  workspace = Workspace.open(launch.parent)
  spec = _child_session_spec(
    launch,
    workspace.name,
    runtime_bundle.recorded_reference,
    isolation=workspace.isolation,
  )
  launch_scope, scoped = _child_launch_scope(launch)
  records = party_member_dir(workspace.path, member)
  records.mkdir(parents=True)
  ride_command = _joined_ride_command(launch)
  member_env = {
    'RIDE_COMMAND': ride_command,
    PARTY_MEMBER_ENV: member,
    **summoned_child_env(launch.summoner),
  }

  mint_directory = artifacts.mint_directory(workspace.name)
  if mint_directory is not None:
    member_env[MINT_DIR_ENV] = str(
      CONTAINER_MINT_DIR if workspace.isolation is Isolation.BOXED else mint_directory
    )

  if workspace.isolation is Isolation.BOXED:
    prepared_exec = boxed_member_launch(
      spec,
      workspace,
      member,
      launch_scope,
      runtime_bundle=runtime_bundle,
      env=member_env,
    )
    artifacts.share(launch.share, to=workspace.name, by=launch.parent)
    log_scoped_secrets(f'summoned {launch.target}', scoped.required, scoped.optional)
    return ExecLaunchSpec(
      launch=prepared_exec,
      party_workspace=workspace.name,
      records_directory=str(records),
    )

  temporary_store = Path(tempfile.mkdtemp(prefix=f'ride-{member}-store-'))
  with contextlib.ExitStack() as cleanup:
    cleanup.callback(shutil.rmtree, temporary_store)
    artifacts.share(launch.share, to=workspace.name, by=launch.parent)
    prepared = prepared_unboxed_session_launch(
      spec,
      workspace,
      launch_scope,
      runtime_bundle=runtime_bundle,
      env=member_env,
      credential_directory=temporary_store / 'store',
      install_directory=temporary_store / 'environment',
      records_directory=records,
    )
    log_scoped_secrets(f'summoned {launch.target}', scoped.required, scoped.optional)
    lowered = ProcessLaunchSpec(
      command=prepared.command,
      cwd=prepared.cwd,
      env=prepared.env,
      interactive=False,
      capture_output=True,
      party_workspace=workspace.name,
      records_directory=str(records),
      cleanup_directory=str(temporary_store),
    )
    cleanup.pop_all()
    return lowered


class SummonSpawner:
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

  async def spawn(self, launch: Any, channel: Provisioned, mission: str, talk: Talk) -> ChildHandle:
    from ride.workspace.spawn import DockerLaunchSpec, ExecLaunchSpec

    assert isinstance(launch, SummonLaunchSpec)
    child_name = _workspace_name(channel.channel)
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
        _lower_join,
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
        _lower_summon,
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


@dataclass(frozen=True)
class Placement:
  party: Literal['start', 'join']
  isolation: Isolation | None


@dataclass(frozen=True)
class BroFacts(Extension):
  bro: str
  placement: Placement = Placement('start', Isolation.BOXED)
  member: str | None = None

  def view(self) -> Mapping[str, Any]:
    return {
      'isolation': None if self.placement.isolation is None else self.placement.isolation.value,
      'member': self.member,
    }


def bro_facts(facts: WorkerFacts) -> BroFacts:
  if not isinstance(facts.extension, BroFacts):
    raise TypeError('bro launch facts are missing')
  return facts.extension


class BroType(WorkerType):
  host: BroHost
  name = BRO
  default_timeout = DEFAULT_TIMEOUT
  widens_talk = True
  manual = True

  @classmethod
  def authority_declaration(cls, credential_kinds: frozenset[str]):
    from ride.authority_scope import declaration

    return declaration(credential_kinds)

  @classmethod
  def option_values(cls, fields: Mapping[str, Any], reading: object):
    from ride.authority_scope import option_values

    return option_values(fields, reading)

  def __init__(self, host: BroHost):
    super().__init__(cast(Any, host))

  def talk(self, request: LaunchRequest) -> Talk:
    return cast('Talk', DEFAULT_TALK | request.requested_talk)

  def launch(self, request: LaunchRequest) -> Spawn | Expect:
    args = request.args
    record = request.record
    if record is None:
      raise ValueError('bro start requires an admitted record')
    values = record.request.values if isinstance(record, Prepared) else record.descriptor.values
    target = values.get('target')
    if not isinstance(target, str) or not target:
      raise LaunchDenied('preparation check: bro.target: target must be set')
    prompt = args.get('prompt')
    if not isinstance(prompt, str) or not prompt:
      raise LaunchDenied('content check: bro.prompt must be a non-empty string')
    attribution = self.host.peers.attribution_for_mission(self.host.journal, request.owner.mission)
    summoned_by = self._summoned_by(attribution, args)
    into = args.get('into')
    attachments = workspace_attachments(request.owner.workspace)
    if isinstance(record, Prepared):
      return Expect(
        {
          'target': target,
          'prompt': prompt,
          'request': dump_request(record.request, Descriptor('bro', {})),
          'summoner': summoned_by,
          'attachments': [attachment.dump() for attachment in attachments],
          'into': into,
          'root': self.host.workspace.name,
        },
        BroFacts(bro=target, placement=Placement('start', None)),
      )
    placement_value = values['placement']
    placement = (
      Placement('join', None)
      if placement_value == 'join'
      else Placement('start', Isolation(cast(str, placement_value)))
    )
    return Spawn(
      SummonLaunchSpec(
        prompt=prompt,
        llm=args.get('llm'),
        parent=request.owner.workspace,
        parent_tree=request.owner.tree,
        attachment=summoned_attachment(
          target,
          cast('Reading', record.reading).installation.bro(target).attachable,
          attachments,
          request.owner.tree,
          into,
        ),
        summoner=summoned_by,
        record=record,
        into=into,
        share=request.share,
        env=dict(self.host.session_env),
      ),
      self.host.summon_spawner,
      BroFacts(bro=target, placement=placement),
    )

  @staticmethod
  def _summoned_by(attribution: dict[str, Any], args: dict[str, Any]) -> dict[str, Any] | None:
    trail_id = attribution.get('trail_id')
    if trail_id is None:
      return None
    value: dict[str, Any] = {'trail_id': trail_id}
    step_id = args.get('step_id')
    if step_id is not None:
      value['step_id'] = step_id
      if args.get('index') is not None:
        value['index'] = args['index']
    return value

  def subscribers(self) -> Sequence[Callable[[Event, Record], None]]:
    return (self._observe_journal,)

  def _observe_journal(self, event: Event, record: Record) -> None:
    if record.kind == 'root':
      if event.transition == 'trail':
        log.info('root run trail %s', record.trail_id)
      elif event.transition == 'ended':
        reason = event.payload.get('reason')
        if reason == 'raised':
          log.warning('root run raised: %s', record.result)
        else:
          log.info('root run ended: %s', event.payload.get('outcome'))
      return
    if record.kind != 'launch' or record.type != self.name:
      return
    try:
      facts = self.host.peers.for_mission(event.mission).extension
    except UnattributablePeer:
      return
    if not isinstance(facts, BroFacts):
      return
    if event.transition == 'accepted':
      action = (
        'expecting a manual launch'
        if self.host.peers.for_mission(event.mission).expected
        else 'spawning'
      )
      log.info(
        'summon: %s %s %s (quest %s)',
        self.host.workspace.name,
        action,
        facts.bro,
        event.mission,
      )
    elif event.transition == 'trail':
      log.info('summon: %s trail %s', facts.bro, record.trail_id)
    elif event.transition == 'ended':
      outcome = str(event.payload.get('outcome'))
      reason = event.payload.get('reason')
      if outcome == 'failed' and reason is not None:
        outcome = f'{outcome}:{reason}'
      log.info('summon: %s ended: %s (trail %s)', facts.bro, outcome, record.trail_id)


@dataclass(frozen=True)
class PendingBro:
  launch: Any
  target: str
  prompt: str
  request: dict[str, Any]
  root: str
  summoner: dict[str, Any] | None
  attachments: tuple[Attachment, ...]
  into: str | None

  @property
  def token(self) -> str:
    return self.launch.token

  @property
  def runtime(self) -> str:
    return self.launch.runtime

  @property
  def talk(self) -> tuple[str, ...]:
    return self.launch.talk

  @property
  def owner_tree(self) -> str:
    return self.launch.owner_tree

  @property
  def env(self) -> dict[str, str]:
    return self.launch.env

  def address(self, host: str | None = None) -> str:
    return self.launch.address(host)


def pending_bro(launch: Any) -> PendingBro:
  if launch.type != BRO:
    raise ValueError(f'the launch token names worker type {launch.type!r}, not bro')
  data = launch.extension
  expected = {'target', 'prompt', 'request', 'root', 'summoner', 'attachments', 'into'}
  if set(data) != expected:
    raise ValueError('pending bro launch carries an invalid extension shape')
  for key in ('target', 'prompt', 'root'):
    if not isinstance(data[key], str) or not data[key]:
      raise ValueError(f'pending bro launch carries invalid {key}')
  if not isinstance(data['attachments'], list):
    raise ValueError('pending bro launch carries invalid attachments')
  if data['into'] is not None and (not isinstance(data['into'], str) or not data['into']):
    raise ValueError('pending bro launch carries invalid into')
  return PendingBro(
    launch,
    data['target'],
    data['prompt'],
    data['request'],
    data['root'],
    data['summoner'],
    tuple(Attachment.load(attachment) for attachment in data['attachments']),
    data['into'],
  )
