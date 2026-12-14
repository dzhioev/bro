"""Generic host control for the broker's ``launch`` request kind."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from bro.artifact import is_ref
from bro.authority.records import dump_authority, dump_request, dump_values, load_authority
from bro.authority.rules import Admission, Mission, Prepared, Request, Rules
from bro.authority.syntax import Syntax
from bro.base import credentials, log
from bro.base.lulid import lulid
from bro.broker.brotocol import TALK_RIGHTS, Talk
from bro.mission_types import (
  ArtifactDenied,
  Container,
  Expect,
  Job,
  LaunchDenied,
  LaunchRequest,
  MissionType,
  PeerDescription,
  Run,
  UnattributablePeer,
  type_name,
)
from bro.quest import BRO
from bro.workspace.paths import is_workspace_name
from ride import pending_launch
from ride.authority_launch import (
  LaunchPreparation,
  PreparedStart,
  PreparedSummon,
  bind_request,
  mission_view,
)
from ride.bro_worker import BroType, Session
from ride.configuration_snapshot import Installation, SummonAllowance
from ride.operator import MissionIndexUnavailable
from ride.peer_facts import WorkerFacts
from ride.session_worker import SummonSession
from ride.worker_container import WorkerContainerLaunch
from ride.workspace.spawn import SESSION_GRACE_PERIOD

if TYPE_CHECKING:
  from bro.broker.brotocol import Message
  from bro.broker.dispatcher import Dispatcher
  from bro.broker.journal import Event, Journal, Record
  from bro.broker.runtime import Peer
  from bro.broker.spawn import Spawner


def _json_object(value: Any, subject: str) -> dict[str, Any]:
  if not isinstance(value, Mapping):
    raise LaunchDenied(f'{subject} must be a JSON object')
  raw = dict(value)
  if not all(isinstance(key, str) for key in raw):
    raise LaunchDenied(f'{subject} must have string keys')
  try:
    rendered = json.loads(json.dumps(raw, ensure_ascii=False))
  except (TypeError, ValueError) as error:
    raise LaunchDenied(f'{subject} is not JSON-serializable: {error}') from error
  if not isinstance(rendered, dict):
    raise LaunchDenied(f'{subject} must be a JSON object')
  return rendered


class LaunchControl:
  """Validate common launch arguments and lower a type's selected run."""

  def __init__(
    self,
    *,
    ride: str,
    types: Mapping[str, MissionType],
    peers: Any,
    journal: Journal,
    audit_file: Path,
    runtime_bundle: Any,
    session_env: Mapping[str, str],
    worker_container_spawner: Spawner,
    session_spawner: Spawner,
    installation: Installation,
    launcher: LaunchPreparation,
  ):
    self._installation = installation
    self._syntax = Syntax(installation.declarations, installation.credential_kinds)
    self._rules = Rules(self._installation.declarations)
    self._launcher = launcher
    self._ride = ride
    self._types = dict(types)
    self._peers = peers
    self._journal = journal
    self._audit_file = audit_file
    self._runtime_bundle = runtime_bundle
    self._session_env = dict(session_env)
    self._worker_container_spawner = worker_container_spawner
    self._session_spawner = session_spawner
    self._prepared: dict[str, Prepared] = {}
    self._commits: dict[str, dict[str, Any]] = {}
    self._audit_passes: dict[str, tuple[str, ...]] = {}
    self._refusals: dict[str, dict[str, str]] = {}
    self._owners: dict[str, dict[str, Any]] = {}
    from ride.credential_overrides import CredentialOverrides

    self.credential_overrides = CredentialOverrides(
      peers, journal, self._installation, self._launcher
    )

  def handle(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    requested_type = message.args.get('type')
    raw_passes = message.args.get('pass', [])
    if isinstance(raw_passes, list) and all(isinstance(value, str) for value in raw_passes):
      self._audit_passes[message.request_id] = tuple(raw_passes)
    try:
      parent = self._peers.attributed_mission(context, peer)
    except UnattributablePeer as error:
      self._deny(context, peer, str(error), self._usable_type(requested_type), message.request_id)
      return
    try:
      if not context.accepting(parent):
        raise LaunchDenied('the owner is shutting down')
      worker_type, share, manual = self._launch_fields(message)
    except (LaunchDenied, ValueError) as error:
      self._deny(context, peer, str(error), self._usable_type(requested_type), message.request_id)
      return

    async def prepare() -> PreparedSummon | ValueError:
      try:
        return await self._launcher.prepare(
          worker_type,
          {key: value for key, value in message.args.items() if key != 'type'},
          parent,
          manual=manual,
        )
      except (ValueError, LaunchDenied, OSError, UnattributablePeer) as error:
        return error if isinstance(error, ValueError) else ValueError(str(error))

    context.continue_after(
      peer,
      prepare,
      lambda prepared: self._admit(context, peer, message, parent, worker_type, share, prepared),
      opening=worker_type.name,
    )

  def _admit(
    self,
    context: Dispatcher,
    peer: Peer,
    message: Message,
    parent: str,
    worker_type: MissionType,
    share: tuple[str, ...],
    prepared: PreparedSummon | ValueError,
  ) -> None:
    try:
      if not context.accepting(parent):
        raise LaunchDenied('the owner is shutting down')
      if isinstance(prepared, ValueError):
        raise prepared
      if prepared.parent is None or prepared.parent.owner.mission != parent:
        raise ValueError('starter check: prepared parent context does not match the request')
      self._owners[message.request_id] = prepared.parent.attribution
      description = prepared.parent.owner
      for ref in share:
        try:
          worker_type.host.artifacts.resolve(ref, description)
        except ArtifactDenied as error:
          raise LaunchDenied(f'cannot share artifact(s) the owner cannot reach: {ref}') from error
      current = self._peers.for_mission(parent).record
      owner = replace(description, mission_record=current if isinstance(current, Mission) else None)
      request = self._check_summon(message, owner, worker_type, share, prepared)
      talk = worker_type.talk(request)
      if isinstance(request.record, Prepared):
        self._prepared[request.id] = request.record
      facts = WorkerFacts(
        type=request.type,
        workspace=None,
        record=request.record,
        expected=request.manual,
        allowance=(
          self._allowance(owner.mission).child(prepared.options.allowance_cap)
          if isinstance(prepared.options, PreparedStart)
          else None
        ),
      )
      self._peers.add(request.id, facts)
      if request.type == BRO and isinstance(worker_type, BroType):
        run = self._launcher.lower_session(worker_type, request, prepared)
      else:
        run = worker_type.launch(request)
        if not isinstance(run, (Job, Container)):
          raise LaunchDenied(f'mission type {request.type!r} must declare a job or container')
      if request.passes and isinstance(run, Job):
        raise LaunchDenied(f"worker type {request.type!r} cannot honor 'pass' for this run")
      if request.share and isinstance(run, (Job, Expect)):
        raise LaunchDenied(f"worker type {request.type!r} cannot honor 'share' for this run")
      if isinstance(run, Job) and talk:
        raise LaunchDenied(f'worker type {request.type!r} selected a job with chat rights')
      if request.manual != isinstance(run, Expect):
        expectation = 'requires' if isinstance(run, Expect) else 'does not support'
        raise LaunchDenied(f'worker type {request.type!r} {expectation} a manual launch')
      if isinstance(run, Expect):
        run = replace(
          run,
          pending=_json_object(run.pending, 'an expected worker pending value'),
        )
      if run.extension is not None:
        _json_object(run.extension.view(), 'a worker extension view')
    except (LaunchDenied, ValueError, UnattributablePeer) as error:
      self._deny(context, peer, str(error), worker_type.name, message.request_id)
      return

    facts.extension = run.extension
    facts.expected = isinstance(run, Expect)
    self._audit_passes[request.id] = request.passes
    try:
      self._start(context, peer, request, run, talk)
    except MissionIndexUnavailable as error:
      self._deny(context, peer, str(error), request.type, request.id)

  def _start(
    self,
    context: Dispatcher,
    peer: Peer,
    request: LaunchRequest,
    run: Run | Session | Expect,
    talk: Talk,
  ) -> None:
    if isinstance(run, Session):
      context.spawn(
        SummonSession(run.launch),
        self._session_spawner,
        peer,
        type=request.type,
        talk=talk,
        timeout=request.timeout,
        grace_period=SESSION_GRACE_PERIOD,
      )
      return
    if isinstance(run, Job):
      context.job(
        run.command,
        peer,
        type=request.type,
        timeout=request.timeout,
        grace_period=run.grace_period,
      )
      return
    if isinstance(run, Container):
      context.spawn(
        WorkerContainerLaunch(
          type=request.type,
          spec=run.spec,
          owner_workspace=request.owner.workspace,
          passes=request.passes,
          share=request.share,
        ),
        self._worker_container_spawner,
        peer,
        type=request.type,
        talk=talk,
        timeout=request.timeout,
        grace_period=run.grace_period,
      )
      return
    context.expect(
      peer,
      type=request.type,
      talk=talk,
      ready=lambda provisioned: self._ready(request, run, talk, provisioned),
    )

  def _launch_fields(self, message: Message) -> tuple[MissionType, tuple[str, ...], bool]:
    args = message.args
    unknown_type = args.get('type')
    if not isinstance(unknown_type, str):
      raise LaunchDenied("launch needs a string 'type'")
    try:
      name = type_name(unknown_type)
    except ValueError as error:
      raise LaunchDenied(str(error)) from error
    worker_type = self._types.get(name)
    if worker_type is None:
      available = ', '.join(sorted(self._types)) or '(none)'
      raise LaunchDenied(f'unknown worker type {name!r}; installed types: {available}')
    share_value = args.get('share', [])
    if not isinstance(share_value, list) or not all(is_ref(value) for value in share_value):
      raise LaunchDenied("launch 'share' must be a list of artifact refs")
    talk_value = args.get('talk', [])
    if (
      not isinstance(talk_value, list)
      or not all(isinstance(right, str) and right in TALK_RIGHTS for right in talk_value)
      or len(talk_value) != len(set(talk_value))
    ):
      raise LaunchDenied("launch 'talk' must be a list of distinct talk rights")
    if 'talk' in args and not worker_type.widens_talk:
      raise LaunchDenied(f'worker type {name!r} does not accept talk widening')

    manual_value = args.get('manual', False)
    if not isinstance(manual_value, bool) or ('manual' in args and manual_value is not True):
      raise LaunchDenied("launch 'manual' must be true when present")
    if manual_value and not worker_type.manual:
      raise LaunchDenied(f'worker type {name!r} does not support manual launch')
    if manual_value:
      refused = [key for key in ('timeout', 'share') if key in args]
      if refused:
        raise LaunchDenied(
          f'a manual launch cannot name {", ".join(sorted(refused))}; drop the field(s)'
        )

    return worker_type, tuple(share_value), manual_value

  def _check_summon(
    self,
    message: Message,
    owner: PeerDescription,
    worker_type: MissionType,
    share: tuple[str, ...],
    prepared: PreparedSummon,
  ) -> LaunchRequest:
    if owner.mission_record is None:
      raise LaunchDenied('starter check: requesting mission has no authority record')
    starter = owner.mission_record.authority
    name = worker_type.name
    requested = bind_request(Request(name, prepared.values), prepared.layer, self._syntax, starter)
    options = prepared.options
    manual = not isinstance(options, PreparedStart)
    if isinstance(options, PreparedStart):
      record = self._rules.check_start(
        requested,
        options.descriptor,
        load_authority(options.base, self._syntax),
        starter,
        (Admission('summon allowance', self._allowance(owner.mission).check),),
      )
      if options.existence_fault is not None:
        raise LaunchDenied(options.existence_fault)
      values = record.descriptor.values
    else:
      record = self._rules.check_partial(requested, options, starter)
      values = requested.values
    timeout_value = values.get('timeout', 'none')
    passes = (
      tuple(
        credentials.storage_name(key.removeprefix('cred.'), cast(str, value))
        + ('+' if value == '' else '')
        for key, value in values.items()
        if key.startswith('cred.')
      )
      if name != 'bro'
      else ()
    )
    return LaunchRequest(
      id=message.request_id,
      type=name,
      args=dict(prepared.content),
      owner=owner,
      requested_talk=cast(Talk, values.get('talk', frozenset())),
      timeout=None if timeout_value == 'none' else cast(int, timeout_value),
      passes=passes,
      share=share,
      manual=manual,
      record=record,
    )

  def _allowance(self, mission: str) -> SummonAllowance:
    allowance = self._peers.for_mission(mission).allowance
    if allowance is None:
      raise ValueError('summon allowance check: requesting mission has no allowance record')
    return allowance

  def authority(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    try:
      owner = self._peers.resolve(context, peer)
      if message.args or owner.mission_record is None:
        raise ValueError('authority check: mission record required without arguments')
      context.reply(
        peer, {'outcome': 'ok', 'value': mission_view(owner.mission_record, self._installation)}
      )
    except (ValueError, UnattributablePeer) as error:
      context.reply(peer, {'outcome': 'denied', 'error': str(error)})

  def override(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    self.credential_overrides.handle(context, peer, message)

  def _pending_commit(self, context: Dispatcher, token: str) -> tuple[str, Prepared]:
    facts = self._peers.for_mission(token)
    prepared = self._prepared.get(token, facts.record)
    if not isinstance(prepared, Prepared):
      raise ValueError('commit check: token has no prepared request')
    journal_record = context.journal.records[token]
    if context.draining(token):
      raise ValueError('commit check: the starter is shutting down')
    if journal_record.state != 'accepted' or pending_launch.claimed_workspace(token) is not None:
      raise ValueError('commit check: token is not pending')
    if journal_record.parent is None:
      raise ValueError('commit check: starter mission missing')
    return journal_record.parent, prepared

  def commit(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    try:
      if set(message.args) != {'token', 'fields'}:
        raise ValueError('commit check: token and fields required')
      token = message.args['token']
      if not isinstance(token, str) or not isinstance(message.args['fields'], Mapping):
        raise ValueError('commit check: expected a token and a fields object')
      _, prepared = self._pending_commit(context, token)
      worker = type(self._types[prepared.request.type])
    except (ValueError, KeyError, UnattributablePeer) as error:
      context.reply(peer, {'outcome': 'denied', 'error': str(error)})
      return

    async def prepare() -> tuple[Request, frozenset[str], PreparedStart] | ValueError:
      try:
        return await self._launcher.commit(worker, prepared.request.values, message.args['fields'])
      except (ValueError, LaunchDenied, OSError) as error:
        return error if isinstance(error, ValueError) else ValueError(str(error))

    context.continue_after(peer, prepare, lambda result: self._commit(context, peer, token, result))

  def _commit(
    self,
    context: Dispatcher,
    peer: Peer,
    token: str,
    result: tuple[Request, frozenset[str], PreparedStart] | ValueError,
  ) -> None:
    try:
      parent, prepared = self._pending_commit(context, token)
      if not context.accepting(parent) or not context.accepting(token):
        raise ValueError('commit check: token or starter is ending')
      starter = self._peers.for_mission(parent).record
      if not isinstance(starter, Mission):
        raise ValueError('commit check: starter record missing')
      if isinstance(result, ValueError):
        raise result
      requested, operator_values, options = result
      requested = replace(prepared.request, values=requested.values)
      mission = self._rules.check_commit(
        requested,
        options.descriptor,
        load_authority(options.base, self._syntax),
        operator_values,
        starter.authority,
        load_authority(options.operator, self._syntax),
        (Admission('summon allowance', self._allowance(parent).check),),
      )
      if mission.descriptor.values['timeout'] != 'none':
        raise ValueError(
          'execution check: bro.timeout: finite manual deadlines require a supervised start'
        )
      if options.existence_fault is not None:
        raise ValueError(options.existence_fault)
      if options.recipe is None:
        raise ValueError('commit check: bro recipe missing')
      scoped = self._launcher.credentials(mission)
      value = {
        **mission_view(mission, self._installation),
        'request': dump_request(mission.request, mission.descriptor),
        'required': sorted(scoped.required),
        'optional': sorted(scoped.optional),
        'resolved_recipe': options.recipe.dump(),
        'attachable': options.attachable,
      }
      previous = self._commits.get(token)
      value['commit'] = (
        previous['commit']
        if previous is not None
        and {name: item for name, item in previous.items() if name != 'commit'} == value
        else lulid()
      )
      self._commits[token] = value
      facts = self._peers.for_mission(token)
      facts.record = mission
      facts.allowance = self._allowance(parent).child(options.allowance_cap)
      context.reply(peer, {'outcome': 'ok', 'value': value})
    except (ValueError, KeyError, UnattributablePeer, credentials.SecretNotFound) as error:
      context.reply(peer, {'outcome': 'denied', 'error': str(error)})

  def claim(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    try:
      if set(message.args) != {'token', 'commit', 'workspace'}:
        raise ValueError('claim check: token, commit, and workspace required')
      token, commit, workspace = (message.args[name] for name in ('token', 'commit', 'workspace'))
      if not isinstance(token, str) or token not in self._commits:
        raise ValueError('claim check: token: no successful commit')
      if commit != self._commits[token]['commit']:
        raise ValueError(f'claim check: {token}: commit was superseded')
      if not isinstance(workspace, str) or not is_workspace_name(workspace):
        raise ValueError('claim check: workspace: invalid name')
      if context.draining(token):
        raise ValueError('claim check: the starter is shutting down')
      if context.journal.records[token].state != 'accepted':
        raise ValueError(f'claim check: {token}: mission is not pending')
      facts = self._peers.for_mission(token)
      if not isinstance(facts.record, Mission):
        raise ValueError(f'claim check: {token}: admitted mission record missing')
      claimed = pending_launch.claimed_workspace(token)
      if claimed is None:
        pending_launch.claim(token, workspace=workspace)
        self._peers.for_mission(token).workspace = workspace
      elif claimed != workspace:
        raise ValueError(f'claim check: {token}: already claimed by {claimed}')
      context.journal.records[token].talk = cast(Talk, facts.record.descriptor.values['talk'])
      context.reply(peer, {'outcome': 'ok', 'value': {'commit': commit, 'workspace': workspace}})
    except (ValueError, KeyError, UnattributablePeer, pending_launch.UnknownToken) as error:
      context.reply(peer, {'outcome': 'denied', 'error': str(error)})

  def _ready(self, request: LaunchRequest, run: Expect, talk: Talk, provisioned: Any) -> None:
    pending_launch.write(
      pending_launch.PendingLaunch(
        token=request.id,
        runtime=self._runtime_bundle.reference,
        port=provisioned.host_endpoint.port,
        channel_token=provisioned.host_endpoint.token,
        type=request.type,
        talk=tuple(sorted(talk)),
        owner_tree=str(request.owner.tree),
        env=dict(self._session_env),
        extension=run.pending,
      )
    )

  def observe_journal(self, event: Event, record: Record) -> None:
    if event.transition == 'ended' and self._is_expected(event.mission):
      pending_launch.discard(event.mission)
    if event.transition in ('ended', 'denied'):
      self._audit_passes.pop(event.mission, None)
      self._owners.pop(event.mission, None)
      self._refusals.pop(event.mission, None)
      self._prepared.pop(event.mission, None)
      self._commits.pop(event.mission, None)

  def audit_event(self, event: Event, record: Record) -> None:
    entry: dict[str, Any] = {'ride': self._ride, **event.view()}
    if record.parent is not None:
      owner = self._owners.get(event.mission)
      if owner is None:
        parent = self._peers.for_mission(record.parent)
        owner = {'workspace': parent.workspace, 'type': parent.type}
        if parent.extension is not None:
          owner['extension'] = dict(parent.extension.view())
        parent_record = self._journal.records.get(record.parent)
        if parent_record is not None and parent_record.trail_id is not None:
          owner['trail_id'] = parent_record.trail_id
      entry['owner'] = owner
    entry['type'] = record.type
    entry['pass'] = list(self._audit_passes.get(event.mission, ()))
    entry['published_ports'] = []
    entry.update(self._refusals.get(event.mission, {}))
    try:
      facts = self._peers.for_mission(event.mission)
    except UnattributablePeer:
      facts = None
    if facts is not None:
      entry['published_ports'] = [list(pair) for pair in facts.published_ports]
      if facts.extension is not None:
        entry['extension'] = dict(facts.extension.view())
      if isinstance(facts.record, Mission):
        mission = facts.record
        entry['descriptor'] = {
          'type': mission.descriptor.type,
          'values': dump_values(mission.descriptor.values),
        }
        entry['gift'] = dump_authority(mission.request.gift, mission.descriptor)
        entry['cap'] = dump_authority(mission.request.cap, mission.descriptor)
    try:
      self._audit_file.parent.mkdir(parents=True, exist_ok=True)
      with self._audit_file.open('a') as audit:
        audit.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError as error:
      log.warning('could not append launch audit record to %s: %s', self._audit_file, error)

  def _is_expected(self, mission: str) -> bool:
    try:
      return self._peers.for_mission(mission).expected
    except UnattributablePeer:
      return False

  def _deny(
    self,
    context: Dispatcher,
    peer: Peer,
    reason: str,
    requested_type: str | None,
    request_id: str,
  ) -> None:
    rule = reason.partition(': ')[0]
    if not rule.endswith((' rule', ' check')):
      reason = f'request check: {requested_type or "launch"}: {reason}'
    rule, separator, remainder = reason.partition(': ')
    if separator:
      atom = remainder.partition(': ')[0]
      self._refusals[request_id] = {'rule': rule, 'atom': atom}
    error = f'launch denied: {reason}'
    log.warning('launch: %s: %s', self._ride, error)
    context.deny(peer, error, type=requested_type)

  @staticmethod
  def _usable_type(value: object) -> str | None:
    if not isinstance(value, str):
      return None
    try:
      return type_name(value)
    except ValueError:
      return None
