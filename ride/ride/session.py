import contextlib
import dataclasses
import json
import os
import socket
import sys
import tempfile
from collections.abc import Collection, Generator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Optional, cast

from bro.authority.authority import Authority, Cap
from bro.authority.records import (
  dump_authority,
  dump_request,
  load_authority,
  load_request,
)
from bro.authority.rules import Mission, Request
from bro.base import credentials, log
from bro.base.credential_apply import atomic_file
from bro.broker.environment import BROKER_MISSION, BROKER_UPSTREAM, Talk
from bro.harness import harness_name
from bro.llm.llm import Recipe
from bro.llm.resolved import ResolvedRecipe
from bro.monitor import (
  SESSION_DIR_ENV,
  party_member_dir,
  trail_pointer,
  workspace_party_dir,
  workspace_session_dir,
)
from bro.summon import RUNTIME_ENV, summoned_child_env
from bro.trails.history import History
from bro.workspace.paths import (
  CONTAINER_PARTY_DIR,
  CONTAINER_SESSION_DIR,
  CONTAINER_TRAILS_ROOT,
  CONTAINER_TREE,
  ISOLATION_ENV,
  TRAILS_ROOT_ENV,
  ensure_runtime_root,
  ride_trails_dir,
  workspace_dir,
)
from ride import pending_launch, trail_resume
from ride.attachments import (
  Attachment,
  AttachmentRequest,
  ResolvedAttachment,
  apply_attachment_environment,
  get_attachment_type,
  resolve_attachment,
)
from ride.authority_launch import bind_request, credentials_for, hydrate, map_request, prepare_start
from ride.authority_scope import check_recorded_recipe
from ride.bro_worker import PendingBro, summoned_attachment
from ride.configuration_snapshot import ConfigurationSnapshot, SummonAllowance
from ride.do_ride import (
  CONTAINER_INSTALL_DIRECTORY,
  INSTALL_DIRECTORY_ENV,
  RESOLVED_RECIPE_ENV,
  command as do_ride_command,
  encode_resolved_recipe,
)
from ride.flags import Sources
from ride.harness import SessionHarness, get_harness
from ride.root import ProcessLaunch, run_manual_started_party, run_started_party
from ride.runtime_bundle import (
  RuntimeBundle,
  RuntimeBundleError,
  reexec_from_runtime,
  resolve_runtime_bundle,
)
from ride.scope import (
  LaunchScopeError,
  launch_scope_errors,
)
from ride.session_env import env_additions
from ride.trail_resume import TrailSource
from ride.trails import local_trails_mounts
from ride.workspace.containers import broker_enabled
from ride.workspace.docker import (
  CONTAINER_BROKER_HOST,
  MEMBER_BASELINE_ENV,
  ContainerRuntime,
  ContainerRuntimeResolver,
  Launch,
  MemberExec,
  find_container_id,
  member_install_dir,
)
from ride.workspace.metadata import Isolation
from ride.workspace.model import (
  AttachmentMismatch,
  IsolationMismatch,
  SessionBusy,
  Workspace,
  WorkspaceChanged,
)
from ride.workspace.store import ScopedSecrets, log_scoped_secrets, materialize_scoped_store

_SESSION_INPUT_FIELDS = frozenset(
  {
    'cred',
    'grant',
    'revoke',
    'limit',
    'llm',
    'mission',
    'export',
    'harness_set',
    'from_trail',
    'at',
  }
)


@dataclass(frozen=True)
class SessionSpec:
  """the harness-neutral recipe recorded for one managed session."""

  name: str
  harness: str | None
  workspace_pinned: bool
  isolation: Isolation
  drop: bool
  no_trails: bool
  hold: str
  cred: list[str]
  grant: list[str]
  revoke: list[str]
  llm: Optional[str]
  resolved_recipe: dict
  solo: bool
  resume: bool
  into: Optional[str]
  bro: str
  prompt: Optional[str]
  subject: Optional[str]
  repo: Optional[str] = None
  tree: Optional[str] = None
  runtime_bundle: Optional[str] = None
  env: dict[str, str] = field(default_factory=dict)
  limit: list[str] = field(default_factory=list)
  export: bool = False
  harness_set: bool = True
  authority_request: dict = field(default_factory=dict)
  operator_gift: dict = field(default_factory=dict)
  operator_cap: dict = field(default_factory=dict)
  operator_values: list[str] = field(default_factory=list)
  override_operation: dict = field(default_factory=dict)
  mission: Mission | None = field(default=None, repr=False, compare=False)
  from_trail: Optional[str] = None
  at: Optional[int] = None
  cred_store: Optional[str] = None
  host_config: Optional[str] = None
  no_host_config: bool = False

  def __post_init__(self) -> None:
    if not isinstance(self.isolation, Isolation):
      raise TypeError('session isolation must be boxed or unboxed')
    # a recorded spec may carry a malformed choice, which constructing it refuses
    Sources(self.cred_store, self.host_config, self.no_host_config)
    if self.at is not None and self.from_trail is None:
      raise ValueError('--at requires --from-trail')
    if self.from_trail is not None and self.resume:
      raise ValueError('a resume continues its own records, not a trail')
    env_additions(self.env)
    if self.tree is not None:
      if self.repo is not None:
        raise ValueError('an external tree requires a detached session')
      if self.isolation is not Isolation.UNBOXED:
        raise ValueError('an external tree requires unboxed isolation')
      if not Path(self.tree).is_absolute():
        raise ValueError('external tree path must be absolute')
    if self.runtime_bundle is not None and self.runtime_bundle == '':
      raise ValueError('runtime bundle reference must not be empty')
    if self.harness is not None:
      harness_name(self.harness)

  @property
  def resolved_harness(self) -> str:
    if self.harness is None:
      raise ValueError('session has no resolved harness')
    return self.harness

  @property
  def sources(self) -> Sources:
    return Sources(self.cred_store, self.host_config, self.no_host_config)

  @property
  def recipe(self) -> Recipe:
    return ResolvedRecipe.from_dict(self.resolved_recipe).recipe

  @property
  def tty(self) -> bool:
    """whether the session runs on the launcher's terminal."""
    return not self.solo

  @property
  def continues_record(self) -> bool:
    """whether the session continues the workspace's newest record: a resume, or
    a trail resume once its history is restored."""
    return self.resume or self.from_trail is not None

  def to_command_argv(self, attachments: tuple[Attachment, ...] | None = None) -> list[str]:
    if self.resume:
      return ['ride', 'resume', *([] if self.llm is None else ['--llm', self.llm]), self.name]
    flags = {
      '--unboxed': self.isolation is Isolation.UNBOXED,
      '--no-trails': self.no_trails,
      '--export': self.export,
    }
    if not self.solo:
      flags['--drop'] = self.drop
    elif not self.workspace_pinned:
      flags['--keep'] = not self.drop
    verb = 'solo' if self.solo else 'along'
    parts = ['ride', verb, *(flag for flag, enabled in flags.items() if enabled)]
    if attachments is not None:
      for attachment in attachments:
        parts.extend(get_attachment_type(attachment.type).launch_arguments(attachment))
    elif self.repo is not None:
      parts.extend(['--repo', self.repo])
    if self.tree is not None:
      parts.extend(['--tree', self.tree])
    if self.runtime_bundle is not None and Path(self.runtime_bundle).is_absolute():
      parts.extend(['--runtime-bundle', self.runtime_bundle])
    if self.cred_store is not None:
      parts.extend(['--cred-store', self.cred_store])
    if self.host_config is not None:
      parts.extend(['--host-config', self.host_config])
    if self.no_host_config:
      parts.append('--no-host-config')
    parts.extend(['--hold', self.hold])
    if self.llm is not None:
      parts.extend(['--llm', self.llm])
    if self.harness_set:
      parts.extend(['--harness', self.resolved_harness])
    if self.workspace_pinned:
      parts.extend(['--workspace', self.name])
    for value in self.cred:
      parts.extend(['--cred', value])
    for value in self.grant:
      parts.extend(['--grant', value])
    for value in self.revoke:
      parts.extend(['--revoke', value])
    for value in self.limit:
      parts.extend(['--limit', value])
    if self.into is not None:
      parts.extend(['--into', self.into])
    if self.from_trail is not None:
      parts.extend(['--from-trail', self.from_trail])
    if self.at is not None:
      parts.extend(['--at', str(self.at)])
    for name, value in self.env.items():
      parts.extend(['--env', f'{name}={value}'])
    parts.append(self.bro)
    if self.prompt is not None:
      parts.append(self.prompt)
    return parts

  @property
  def ride_command(self) -> str:
    """the launch line the session runs under, as `RIDE_COMMAND` carries it."""
    return ' '.join(self.to_command_argv())

  def resume_variant(self) -> 'SessionSpec':
    return replace(
      self,
      drop=False,
      solo=False,
      resume=True,
      into=None,
      prompt=None,
      from_trail=None,
      at=None,
    )

  def with_scope_overrides(
    self, *, cred: list[str], grant: list[str], revoke: list[str]
  ) -> 'SessionSpec':
    return replace(self, cred=cred, grant=grant, revoke=revoke)

  def dump(self) -> dict:
    return {
      item.name: getattr(self, item.name)
      for item in dataclasses.fields(self)
      if item.name not in _SESSION_INPUT_FIELDS
    }

  @classmethod
  def load(cls, data: dict) -> 'SessionSpec':
    fields = {item.name for item in dataclasses.fields(cls)} - _SESSION_INPUT_FIELDS
    if data.keys() != fields or not data.get('authority_request'):
      raise ValueError(
        f'unreadable session record: unexpected fields {sorted(data.keys() ^ fields)}'
      )
    ResolvedRecipe.from_dict(data['resolved_recipe'])
    return cls(
      **{**data, 'isolation': Isolation(data['isolation'])},
      cred=[],
      grant=[],
      revoke=[],
      llm=None,
    )


@dataclass(frozen=True)
class ScopedLaunch:
  scoped: ScopedSecrets
  store: dict[str, bytes]
  hydrated_kinds: frozenset[str] = frozenset()
  mission: Mission | None = None
  root_allowance: SummonAllowance | None = None


@dataclass(frozen=True)
class RootScope:
  mission: Mission
  root_allowance: SummonAllowance


def record_resume_spec(workspace: Workspace, spec: SessionSpec) -> None:
  atomic_file(workspace.resume_file, json.dumps(spec.resume_variant().dump(), indent=2).encode())


def load_resume_spec(workspace: Workspace, *, for_resume: bool = False) -> Optional[SessionSpec]:
  data = resume_metadata(workspace)
  if data is None:
    return None
  if for_resume and 'resolved_recipe' not in data:
    raise ValueError(
      f'cannot resume workspace {workspace.name!r}: record predates resolved recipes; '
      'start a new session'
    )
  try:
    spec = SessionSpec.load(data)
    get_harness(spec.resolved_harness)
    return spec
  except (TypeError, ValueError) as error:
    log.warning('ignoring unreadable resume spec for %s: %s', workspace.name, error)
    return None


def recorded_runtime_reference(name: str) -> Optional[str]:
  """Read the runtime bootstrap field without loading the session record."""
  try:
    data = json.loads((workspace_dir(name) / 'resume.json').read_text())
  except (FileNotFoundError, json.JSONDecodeError):
    return None
  if not isinstance(data, dict) or data.get('runtime_bundle') is None:
    return None
  reference = data['runtime_bundle']
  if not isinstance(reference, str) or reference == '':
    raise ValueError(f'recorded runtime bundle reference is invalid for {name}')
  return reference


def resume_metadata(workspace: Workspace) -> dict | None:
  try:
    data = json.loads(workspace.resume_file.read_text())
  except FileNotFoundError:
    return None
  if not isinstance(data, dict):
    raise ValueError(f'unreadable session record for {workspace.name!r}: expected an object')
  return data


def harness_for_workspace(workspace: Workspace) -> SessionHarness | None:
  data = resume_metadata(workspace)
  if data is None or 'harness' not in data:
    return None
  try:
    return get_harness(data['harness'])
  except ValueError as error:
    log.warning('unavailable harness for %s: %s', workspace.name, error)
    return None


def _print_resume_hint(spec: SessionSpec, workspace: Workspace) -> None:
  if not sys.stderr.isatty() or not get_harness(spec.resolved_harness).session_exists(workspace):
    return
  print('resume this session with:', file=sys.stderr)
  print(f'  ride resume {workspace.name}', file=sys.stderr)


def _summoned_env(summoned: PendingBro, spec: SessionSpec, address: str) -> dict[str, str]:
  """the env that makes a launch the manual summon child the token names: the
  summoner's channel, the quest the child answers (its token), and the
  summoned-child facts."""
  from bro.broker.brotocol import encode_talk
  from bro.broker.environment import BROKER_TALK

  return {
    BROKER_UPSTREAM: address,
    BROKER_MISSION: summoned.token,
    BROKER_TALK: encode_talk(summoned.talk),
    'RIDE_WORKSPACE': spec.name,
    **summoned_child_env(summoned.summoner),
  }


def container_launch(
  harness: SessionHarness,
  spec: SessionSpec,
  workspace: Workspace,
  launch_scope: ScopedLaunch,
  container_runtime: ContainerRuntime,
  *,
  base_ref: Optional[str],
  env: Mapping[str, str],
  mounts: Collection[str],
) -> Launch:
  """one managed session's container launch, whichever surface spawns it: the
  neutral session env and mounts around the harness's extras, with the
  surface's own `env` and `mounts` on top, and the spec's `--env` additions as
  the container's own lowest layer."""
  scoped = launch_scope.scoped
  session_state = workspace_session_dir(workspace.path)
  party_dir = workspace_party_dir(workspace.path)
  # created before the container launch so the bind mounts find them and do not
  # materialize them root-owned
  session_state.mkdir(parents=True, exist_ok=True)
  party_dir.mkdir(parents=True, exist_ok=True)
  extras = harness.container_extras(spec, workspace, scoped)
  launch_env: dict[str, str] = {
    'RIDE_BRO': spec.bro,
    'RIDE_COMMAND': ' '.join(spec.to_command_argv(workspace.attachments)),
    ISOLATION_ENV: Isolation.BOXED.value,
    RESOLVED_RECIPE_ENV: encode_resolved_recipe(spec.resolved_recipe),
    INSTALL_DIRECTORY_ENV: CONTAINER_INSTALL_DIRECTORY,
    SESSION_DIR_ENV: str(CONTAINER_SESSION_DIR),
    **extras.env,
  }
  if spec.no_trails:
    # a run that records nothing binds no trails root
    launch_env['TRAILS_DISABLED'] = '1'
  else:
    launch_env[TRAILS_ROOT_ENV] = str(CONTAINER_TRAILS_ROOT)
  launch_env.update(env)
  trails_mounts = () if spec.no_trails else local_trails_mounts(scoped)
  return Launch(
    name=spec.name,
    command=do_ride_command(spec, workspace.attachments),
    env=launch_env,
    additions=dict(spec.env),
    secrets=scoped.required,
    optional_secrets=scoped.optional,
    credential_selection=scoped.selection,
    credential_store=launch_scope.store,
    hydrated_kinds=launch_scope.hydrated_kinds,
    tty=spec.tty,
    image=container_runtime.image,
    runtime_bundle_hash=container_runtime.bundle_hash,
    extra_mounts=(
      *extras.mounts,
      *trails_mounts,
      f'{session_state}:{CONTAINER_SESSION_DIR}',
      f'{party_dir}:{CONTAINER_PARTY_DIR}',
      *mounts,
    ),
    attachments=workspace.attachments,
    base_ref=base_ref,
  )


def boxed_member_launch(
  spec: SessionSpec,
  workspace: Workspace,
  member: str,
  launch_scope: ScopedLaunch,
  *,
  runtime_bundle: RuntimeBundle,
  env: Mapping[str, str],
) -> MemberExec:
  """one joined session exec'd into its boxed party's running container: the
  member-scoped session env around the harness's member extras, with the
  surface's own `env` on top."""
  scoped = launch_scope.scoped
  harness = get_harness(spec.resolved_harness)
  container_id = find_container_id(workspace.tree)
  if container_id is None:
    raise RuntimeError(f'party {workspace.name!r} has no running container to join')
  records = party_member_dir(workspace.path, member)
  member_root = CONTAINER_PARTY_DIR / member
  # created host-side before the exec so the record dirs exist under the party
  # mount when the member's wrapper writes its process record and its recorder
  # opens the local trails store
  workspace_session_dir(records).mkdir(parents=True, exist_ok=True)
  (records / 'trails').mkdir(parents=True, exist_ok=True)
  launch_env: dict[str, str] = {
    **spec.env,
    **MEMBER_BASELINE_ENV,
    'RIDE_BRO': spec.bro,
    'RIDE_WORKSPACE': workspace.name,
    'RIDE_HOST_TREE': str(workspace.tree),
    'RIDE_HOST': socket.gethostname(),
    'PWD': str(CONTAINER_TREE / workspace.start_directory.relative_to(workspace.tree)),
    ISOLATION_ENV: Isolation.BOXED.value,
    RESOLVED_RECIPE_ENV: encode_resolved_recipe(spec.resolved_recipe),
    INSTALL_DIRECTORY_ENV: str(member_install_dir(member)),
    SESSION_DIR_ENV: str(workspace_session_dir(member_root)),
    # a local-trails member records under its own party records rather than the
    # first session's /var/ride/trails bind, which its scope may not have
    TRAILS_ROOT_ENV: str(member_root / 'trails'),
    RUNTIME_ENV: str(runtime_bundle.host_root),
  }
  apply_attachment_environment(launch_env, workspace.attachments, workspace.tree)
  if spec.no_trails:
    launch_env['TRAILS_DISABLED'] = '1'
  harness.prepare_boxed_member_env(spec, records, member_root, launch_env)
  launch_env.update(env)
  return MemberExec(
    container=container_id,
    member=member,
    command=do_ride_command(spec, workspace.attachments),
    env=launch_env,
    secrets=scoped.required,
    optional_secrets=scoped.optional,
    credential_selection=scoped.selection,
    credential_store=launch_scope.store,
    hydrated_kinds=launch_scope.hydrated_kinds,
    cwd=str(CONTAINER_TREE / workspace.start_directory.relative_to(workspace.tree)),
  )


def prepared_unboxed_session_launch(
  spec: SessionSpec,
  workspace: Workspace,
  launch_scope: ScopedLaunch,
  *,
  runtime_bundle: RuntimeBundle,
  env: Mapping[str, str],
  credential_directory: Path,
  install_directory: Path,
  records_directory: Path,
) -> ProcessLaunch:
  """Describe a session process in an already-prepared unboxed workspace tree:
  the neutral session env around the harness's extras, with the surface's own
  `env` on top."""
  harness = get_harness(spec.resolved_harness)
  tree = workspace.tree
  session_command = do_ride_command(spec, workspace.attachments)
  command = [str(runtime_bundle.host_venv / 'bin' / session_command[0]), *session_command[1:]]
  runner_env = runtime_bundle.host_session_env(
    workspace.start_directory, tty=spec.tty, additions=spec.env
  )
  runner_env['RIDE_BRO'] = spec.bro
  runner_env['RIDE_COMMAND'] = ' '.join(spec.to_command_argv(workspace.attachments))
  runner_env[RUNTIME_ENV] = str(runtime_bundle.host_root)
  runner_env[ISOLATION_ENV] = Isolation.UNBOXED.value
  runner_env['RIDE_HOST'] = socket.gethostname()
  runner_env['RIDE_HOST_TREE'] = str(tree)
  apply_attachment_environment(runner_env, workspace.attachments, tree)
  store_directory = materialize_scoped_store(launch_scope.store, credential_directory)
  runner_env['BRO_STORE'] = str(store_directory)
  runner_env['BRO_INSTALL_KINDS'] = ' '.join(sorted(launch_scope.hydrated_kinds))
  runner_env[INSTALL_DIRECTORY_ENV] = str(install_directory)
  runner_env[RESOLVED_RECIPE_ENV] = encode_resolved_recipe(spec.resolved_recipe)
  runner_env[SESSION_DIR_ENV] = str(workspace_session_dir(records_directory))
  if spec.no_trails:
    runner_env['TRAILS_DISABLED'] = '1'
    runner_env.pop(TRAILS_ROOT_ENV, None)
  else:
    runner_env.pop('TRAILS_DISABLED', None)
    runner_env[TRAILS_ROOT_ENV] = str(ride_trails_dir())
  harness.prepare_unboxed_env(spec, records_directory, workspace.start_directory, runner_env)
  runner_env.update(env)
  return ProcessLaunch(
    command=command,
    cwd=str(workspace.start_directory),
    env=runner_env,
    interactive=spec.tty,
  )


def started_party_launch(
  spec: SessionSpec,
  workspace: Workspace,
  base_ref: Optional[str],
  launch_scope: ScopedLaunch,
  *,
  runtime_bundle: RuntimeBundle,
  container_runtime: ContainerRuntimeResolver,
  env: Mapping[str, str],
  mounts: Collection[str] = (),
  credential_directory: Path,
  install_directory: Path,
) -> Launch | ProcessLaunch:
  """Prepare one started party and describe its first session for supervision."""
  harness = get_harness(spec.resolved_harness)
  if workspace.isolation is Isolation.BOXED:
    if find_container_id(workspace.tree) is not None:
      raise RuntimeError(
        f'session already active in the container for workspace {spec.name!r}; '
        'refusing to start a second'
      )
    return container_launch(
      harness,
      spec,
      workspace,
      launch_scope,
      container_runtime.resolve(),
      base_ref=base_ref,
      env={RUNTIME_ENV: str(runtime_bundle.host_root), **env},
      mounts=mounts,
    )

  if len(mounts) > 0:
    raise ValueError('an unboxed started party cannot carry container mounts')
  workspace.prepare(base_ref)
  return prepared_unboxed_session_launch(
    spec,
    workspace,
    launch_scope,
    runtime_bundle=runtime_bundle,
    env=env,
    credential_directory=credential_directory,
    install_directory=install_directory,
    records_directory=workspace.path,
  )


@contextlib.contextmanager
def _session_secret_directories(workspace: Workspace) -> Generator[tuple[Path, Path]]:
  if workspace.isolation is Isolation.BOXED:
    yield workspace.path / 'credentials', workspace.path / 'environment'
    return
  with tempfile.TemporaryDirectory(prefix=f'ride-{workspace.name}-secrets-') as directory:
    root = Path(directory)
    yield root / 'store', root / 'environment'


def _launch_session(
  spec: SessionSpec,
  workspace: Workspace,
  base_ref: Optional[str],
  launch_scope: RootScope | ScopedLaunch,
  *,
  runtime_bundle: RuntimeBundle,
  container_runtime: ContainerRuntimeResolver,
  summoned: Optional[PendingBro] = None,
  commit_id: str | None = None,
) -> int:
  harness = get_harness(spec.resolved_harness)
  if workspace.isolation is Isolation.BOXED and find_container_id(workspace.tree) is not None:
    log.error(
      'session already active in the container for workspace %r; refusing to start a second',
      spec.name,
    )
    return 1
  if spec.continues_record and not harness.session_exists(workspace):
    log.error('%s', harness.missing_session_error(workspace))
    return 1
  summoned_env: Mapping[str, str] = {}
  if summoned is not None:
    host = CONTAINER_BROKER_HOST if workspace.isolation is Isolation.BOXED else None
    summoned_env = _summoned_env(summoned, spec, summoned.address(host))

  @contextlib.contextmanager
  def prepare() -> Generator[Launch | ProcessLaunch]:
    with contextlib.ExitStack() as resources:
      try:
        scope = launch_scope
        if isinstance(scope, RootScope):
          scoped = credentials_for(scope.mission, recording=not spec.no_trails)
          files, kinds = hydrate(scoped)
          _preflight_auth(spec, scoped)
          scope = ScopedLaunch(scoped, files, kinds, scope.mission, scope.root_allowance)
        if summoned is None:
          log_scoped_secrets(workspace.name, scope.scoped.required, scope.scoped.optional)
        credential_directory, install_directory = resources.enter_context(
          _session_secret_directories(workspace)
        )
        launch = started_party_launch(
          spec,
          workspace,
          base_ref,
          scope,
          runtime_bundle=runtime_bundle,
          container_runtime=container_runtime,
          env=summoned_env,
          credential_directory=credential_directory,
          install_directory=install_directory,
        )
        if isinstance(launch_scope, RootScope) and spec.from_trail is None:
          record_resume_spec(workspace, spec)
        if not spec.continues_record:
          trail_pointer.clear(trail_pointer.session_pointer(workspace.path))
      except (LaunchScopeError, credentials.SecretNotFound, ValueError, RuntimeError) as error:
        raise PartyPreparationFailed(str(error)) from error
      yield launch

  if summoned is not None:
    if not isinstance(launch_scope, ScopedLaunch) or commit_id is None:
      raise ValueError('claim check: a manual launch needs a committed scope')
    from ride.operator import claim_launch

    try:
      with prepare() as launch:
        return run_manual_started_party(
          launch,
          workspace,
          credential_scope=launch_scope.scoped,
          claim=lambda: claim_launch(summoned.root, summoned.token, commit_id, spec.name),
          applier_root=summoned.root,
          applier_mission=summoned.token,
        )
    except (pending_launch.UnknownToken, ValueError, RuntimeError) as error:
      log.error('%s', error)
      return 1

  if launch_scope.mission is None or launch_scope.root_allowance is None:
    raise ValueError('launch scope has no prepared root authority')
  try:
    return run_started_party(
      prepare,
      workspace,
      mission=launch_scope.mission,
      root_allowance=launch_scope.root_allowance,
      session_env=spec.env,
      container_runtime=container_runtime,
      runtime_bundle=runtime_bundle,
      continuable=partial(_can_continue, spec, workspace),
    )
  except PartyPreparationFailed as error:
    log.error('%s', error)
    return 1


class PartyPreparationFailed(ValueError):
  pass


def _preflight_auth(spec: SessionSpec, scoped: ScopedSecrets) -> None:
  with launch_scope_errors():
    error = get_harness(spec.resolved_harness).preflight_auth(spec, scoped)
  if error is not None:
    raise ValueError(error)


def _can_continue(spec: SessionSpec, workspace: Workspace, code: int) -> bool:
  if spec.solo or (spec.drop and code == 0):
    return False
  try:
    recorded = load_resume_spec(workspace)
    return recorded is not None and get_harness(spec.resolved_harness).session_exists(workspace)
  except (OSError, ValueError) as error:
    log.warning('cannot continue session in %s: %s', workspace.name, error)
    return False


def _finish_session(spec: SessionSpec, workspace: Workspace, code: int) -> int:
  if spec.drop:
    if code == 0:
      try:
        workspace.remove()
        log.info('removed workspace %s', workspace.name)
      except (RuntimeError, OSError) as error:
        log.warning('could not fully remove workspace %s: %s', workspace.name, error)
    else:
      log.info('session exited with code %d; keeping workspace %s', code, workspace.name)
  elif code == 0:
    _print_resume_hint(spec, workspace)
  return code


def start_session(
  spec: SessionSpec,
  summoned: Optional[PendingBro] = None,
  reexec_argv: Optional[list[str]] = None,
) -> int:
  try:
    runtime_context = (
      resolve_runtime_bundle()
      if spec.runtime_bundle is None
      else resolve_runtime_bundle(spec.runtime_bundle)
    )
    with runtime_context as runtime_bundle:
      runtime_bundle.materialize_host()
      reexec_from_runtime(
        runtime_bundle.reference,
        spec.to_command_argv() if reexec_argv is None else reexec_argv,
      )
      return _start_session(spec, runtime_bundle, summoned)
  except RuntimeBundleError as error:
    log.error('%s', error)
    return 1


@dataclass(frozen=True)
class PreparedSession:
  spec: SessionSpec
  workspace: Workspace
  base_ref: str | None
  scope: RootScope | ScopedLaunch
  container_runtime: ContainerRuntimeResolver
  commit_id: str | None = None
  summoned: PendingBro | None = None


def _start_session(
  spec: SessionSpec,
  runtime_bundle: RuntimeBundle,
  summoned: PendingBro | None = None,
) -> int:
  ensure_runtime_root()
  if summoned is not None and not broker_enabled():
    log.error("a manual summon child needs the summoner's broker channel")
    return 1
  if spec.repo is None and spec.into is not None and summoned is None:
    log.error('--into requires --repo')
    return 1
  with contextlib.ExitStack() as session_lock:
    try:
      prepared = _recorded_session(spec, runtime_bundle, summoned, session_lock)
      if isinstance(prepared, int):
        return prepared
      spec, workspace = prepared.spec, prepared.workspace
      code = _launch_session(
        spec,
        workspace,
        prepared.base_ref,
        prepared.scope,
        runtime_bundle=runtime_bundle,
        container_runtime=prepared.container_runtime,
        summoned=prepared.summoned,
        commit_id=prepared.commit_id,
      )
      return _finish_session(spec, workspace, code)
    except (SessionBusy, WorkspaceChanged) as error:
      log.error('%s', error)
      return 1


def _recorded_session(
  spec: SessionSpec,
  runtime_bundle: RuntimeBundle,
  summoned: PendingBro | None,
  session_lock: contextlib.ExitStack,
) -> PreparedSession | int:
  """Hold the workspace lock through launch and restore any trail history."""
  result = _prepare_session(spec, runtime_bundle, summoned, session_lock)
  if isinstance(result, int):
    return result
  prepared, history = result
  if history is None:
    session_lock.enter_context(prepared.workspace.hold_session_lock())
    if isinstance(prepared.scope, ScopedLaunch):
      record_resume_spec(prepared.workspace, prepared.spec)
  elif not _restore_history(prepared, history):
    return 1
  return prepared


def _restore_history(prepared: PreparedSession, history: History) -> bool:
  """Bring a trail resume's tree and history into the workspace it created, then
  record its session spec; a failure removes the workspace and fails the launch."""
  spec, workspace = prepared.spec, prepared.workspace
  try:
    with trail_resume.removed_on_failure(workspace):
      trail_resume.restore(
        workspace, prepared.base_ref, get_harness(spec.resolved_harness), history
      )
      record_resume_spec(workspace, spec)
  except (OSError, RuntimeError, ValueError) as error:
    log.error(
      'cannot continue trail %s in workspace %s: %s', spec.from_trail, workspace.name, error
    )
    return False
  return True


def _session_attachment(
  spec: SessionSpec, request: AttachmentRequest | None
) -> contextlib.AbstractContextManager[ResolvedAttachment | None]:
  if spec.resume:
    existing = Workspace.open(spec.name)
    return contextlib.nullcontext(
      ResolvedAttachment(existing.attachments[0]) if existing.attachments else None
    )
  return resolve_attachment(request, spec.name)


def _prepare_session(
  spec: SessionSpec,
  runtime_bundle: RuntimeBundle,
  summoned: PendingBro | None,
  session_lock: contextlib.ExitStack,
) -> tuple[PreparedSession, History | None] | int:
  """Resolve the launch and its workspace, with a trail resume's history; a trail
  resume's workspace is created with its session lock held on `session_lock`."""
  os.environ['RIDE_COMMAND'] = spec.ride_command
  os.environ['RIDE_WORKSPACE'] = spec.name
  os.environ[ISOLATION_ENV] = spec.isolation.value

  commit_id = None
  root_allowance = None
  trail: TrailSource | None = None
  history: History | None = None
  try:
    if summoned is None:
      reading = ConfigurationSnapshot.take()
      resolved = None
      layer = None
      explicit = None if spec.llm is None else (spec.llm, '--llm')
      if spec.authority_request:
        requested = load_request(spec.authority_request, reading.syntax)
        resolved = resume_recipe(spec, reading)
        values = {
          name: value
          for name, value in requested.values.items()
          if name not in {'provider', 'model', 'passthrough'}
        }
        from ride.authority_scope import recipe_values

        requested = replace(
          requested,
          values={**values, **recipe_values(resolved.recipe), 'harness': spec.resolved_harness},
        )
        if spec.cred or spec.grant or spec.revoke or spec.limit:
          from ride.authority_launch import resume_request

          requested, operator_gift, operator_cap = resume_request(requested, spec, reading)
        else:
          operator_gift = (
            load_authority(spec.operator_gift, reading.syntax)
            if spec.operator_gift
            else Authority()
          )
          operator_cap = (
            load_authority(spec.operator_cap, reading.syntax) if spec.operator_cap else Cap()
          )
      else:
        from ride.bro_worker import BroType

        selected_harness = spec.harness if spec.harness_set else None
        if spec.from_trail is not None:
          trail = TrailSource.read_header(spec.from_trail)
          selected_harness = trail.harness(reading, selected_harness)
          trail.check_bro(spec.bro)
          if explicit is None:
            explicit = trail.recipe(reading, selected_harness, spec.at)
        fields = {
          'target': spec.bro,
          'harness': reading.resolve_harness(selected_harness, target=spec.bro),
          'hold': spec.hold,
          'placement': spec.isolation.value,
          'timeout': None,
          'pass': spec.cred,
          'grant': spec.grant,
          'revoke': spec.revoke,
          'limit': spec.limit,
        }
        if spec.export:
          fields['export'] = True
        if explicit is not None:
          fields['llm'] = explicit[0]
        mapped, layer = map_request(BroType, fields, reading)
        requested = Request(BroType.name, mapped.values)
        operator_gift, operator_cap = Authority(), Cap()
      prepared = prepare_start(reading, requested, explicit=explicit, recipe=resolved, root=True)
      root_allowance = prepared.root_allowance
      operator = load_authority(prepared.operator, reading.syntax)
      if layer is not None:
        requested = bind_request(requested, layer, reading.syntax, operator, forward=False)
      mission = reading.rules.check_start(
        requested, prepared.descriptor, load_authority(prepared.base, reading.syntax), operator
      )
      reading.rules.gift(operator, operator_gift, mission.descriptor)
      mission = replace(
        mission,
        reading=reading,
        authority=mission.authority.join(operator_gift).meet(operator_cap),
        operator_values=frozenset(requested.values),
        operator_gift=operator_gift,
        operator_cap=operator_cap,
      )
      values = mission.descriptor.values
      spec = replace(
        spec,
        bro=cast(str, values['target']),
        harness=cast(str, values['harness']),
        hold=cast(str, values['hold']),
        isolation=Isolation(cast(str, values['placement'])),
      )
      if prepared.existence_fault is not None:
        raise ValueError(prepared.existence_fault)
      resolved = prepared.recipe
      if resolved is None:
        raise ValueError('preparation check: bro recipe missing')
      attachment = None
      if spec.repo is not None and not spec.resume:
        if not prepared.attachable:
          raise ValueError(f'{spec.bro} is not attachable; drop --repo')
        attachment = AttachmentRequest('repo', {'repo': spec.repo, 'into': spec.into})
      if trail is not None:
        scoped = credentials_for(mission, recording=not spec.no_trails, check_presence=False)
        history = trail.checked_history(
          get_harness(spec.resolved_harness),
          resolved.recipe,
          at=spec.at,
          recording=None if spec.no_trails else scoped,
          isolation=spec.isolation,
        )
        trail_resume.check_new_workspace(spec.name)
      if root_allowance is None:
        raise ValueError('launch scope has no prepared root allowance')
      launch_scope = RootScope(mission, root_allowance)
      spec = replace(
        spec,
        mission=mission,
        harness_set=True,
        operator_values=sorted(mission.operator_values),
        authority_request=dump_request(requested, mission.descriptor),
        operator_gift=dump_authority(operator_gift, mission.descriptor),
        operator_cap=dump_authority(operator_cap, mission.descriptor),
        resolved_recipe=resolved.dump(),
      )
    else:
      from bro.authority.records import load_values
      from ride.operator import commit_launch

      committed = commit_launch(summoned.root, summoned.token, spec)
      commit_id = committed['commit']
      values = load_values(committed['descriptor']['values'])
      summoned = replace(
        summoned, launch=replace(summoned.launch, talk=tuple(sorted(cast(Talk, values['talk']))))
      )
      selection = {
        name.removeprefix('cred.'): cast(str, value)
        for name, value in values.items()
        if name.startswith('cred.')
      }
      scoped = ScopedSecrets(set(committed['required']), set(committed['optional']), selection)
      sources = Sources(**committed['sources'])
      sources.select_store()
      files, kinds = hydrate(scoped)
      launch_scope = ScopedLaunch(scoped, files, kinds)
      spec = replace(
        spec,
        bro=cast(str, values['target']),
        isolation=Isolation(cast(str, values['placement'])),
        harness=cast(str, values['harness']),
        harness_set=True,
        hold=cast(str, values['hold']),
        resolved_recipe=committed['resolved_recipe'],
        authority_request=committed['request'],
        operator_values=committed['operator_values'],
        runtime_bundle=None,
        **dataclasses.asdict(sources),
      )
      attachment = summoned_attachment(
        spec.bro,
        committed['attachable'],
        summoned.attachments,
        Path(summoned.owner_tree),
        summoned.into,
      )
      _preflight_auth(spec, scoped)
  except (LaunchScopeError, ValueError, credentials.SecretNotFound, RuntimeError) as error:
    log.error('%s', error)
    return 1

  if spec.isolation is Isolation.BOXED:
    try:
      runtime_bundle.require_frozen_manifest()
    except RuntimeBundleError as error:
      log.error('%s', error)
      return 1
  try:
    container_runtime = ContainerRuntimeResolver(runtime_bundle)
    with _session_attachment(spec, attachment) as resolved_attachment:
      base_ref = None if resolved_attachment is None else resolved_attachment.base
      attachments = () if resolved_attachment is None else (resolved_attachment.attachment,)
      tree = None if spec.tree is None else Path(spec.tree)
      if history is None:
        workspace = Workspace.ensure(spec.name, attachments, spec.isolation, tree=tree)
      else:
        workspace = trail_resume.create_workspace(
          session_lock, spec.name, attachments, spec.isolation, tree
        )
  except (AttachmentMismatch, IsolationMismatch, RuntimeError, ValueError) as error:
    log.error('%s', error)
    return 1
  return (
    PreparedSession(
      spec, workspace, base_ref, launch_scope, container_runtime, commit_id, summoned
    ),
    history,
  )


def resume_recipe(spec: SessionSpec, reading: ConfigurationSnapshot) -> ResolvedRecipe:
  from ride.authority_scope import resolve_recipe

  recorded = ResolvedRecipe.from_dict(spec.resolved_recipe)
  if spec.llm is None:
    check_recorded_recipe(recorded.recipe, reading, spec.resolved_harness)
    return recorded
  replacement = resolve_recipe(reading, spec.bro, spec.resolved_harness, (spec.llm, '--llm'))
  if spec.resolved_harness == 'bro' and replacement.recipe.WIRE != recorded.recipe.WIRE:
    raise ValueError(
      f'cannot resume wire {recorded.recipe.WIRE!r} with target wire {replacement.recipe.WIRE!r}; '
      f'select a recipe on recorded wire {recorded.recipe.WIRE!r}'
    )
  return replacement


def _resume_argv(
  name: str,
  *,
  cred: list[str],
  grant: list[str],
  revoke: list[str],
  limit: list[str],
  llm: str | None,
) -> list[str]:
  parts = ['ride', 'resume', *([] if llm is None else ['--llm', llm])]
  for flag, values in (
    ('--cred', cred),
    ('--grant', grant),
    ('--revoke', revoke),
    ('--limit', limit),
  ):
    for value in values:
      parts.extend([flag, value])
  parts.append(name)
  return parts


def resume_session(
  name: str,
  *,
  cred: list[str],
  grant: list[str],
  revoke: list[str],
  limit: list[str] | None = None,
  llm: str | None = None,
) -> int:
  limit = [] if limit is None else limit
  reexec_argv = _resume_argv(name, cred=cred, grant=grant, revoke=revoke, limit=limit, llm=llm)
  try:
    workspace = Workspace.open(name)
  except ValueError as error:
    log.error('%s', error)
    return 1
  from ride.override_files import settle_resume

  try:
    with workspace.hold_session_lock():
      settle_resume(workspace.path)
      spec = load_resume_spec(workspace, for_resume=True)
  except (RuntimeError, ValueError, OSError) as error:
    log.error('%s', error)
    return 1
  if spec is None:
    log.error('no session recorded for %s; start a new one instead', name)
    return 1
  try:
    spec = replace(
      spec.with_scope_overrides(cred=cred, grant=grant, revoke=revoke), limit=limit, llm=llm
    )
    spec.sources.select()
  except ValueError as error:
    log.error('%s', error)
    return 1
  return start_session(spec, reexec_argv=reexec_argv)
