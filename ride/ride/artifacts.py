"""Broker-side artifact access, byte accounting, and request handling."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional

from bro.artifact import REF_FORM, compose_ref, is_ref, name_error, path_name, split_ref
from bro.base import log
from bro.mission_types import ArtifactDenied, PeerDescription, UnattributablePeer
from bro.workspace.paths import artifacts_dir
from ride.artifact_bytes import ArtifactBytes, MintEntry, StagedArtifact, TreeSource
from ride.peer_facts import PeerFacts

if TYPE_CHECKING:
  from bro.broker.brotocol import Message
  from bro.broker.dispatcher import Dispatcher
  from bro.broker.environment import Talk
  from bro.broker.runtime import Peer

MAX_STORE_BYTES = 32 << 30
_MINT_KEYS = frozenset({'path', 'entry', 'name'})
_FETCH_KEYS = frozenset({'ref', 'checked'})
_LOCATE_KEYS = frozenset({'ref'})
_SHARE_KEYS = frozenset({'id', 'ref'})
_EXPORT_KEYS = frozenset({'ref'})
# an owner's live share is announced to the worker where the owner may start a
# message, and refused where no talk move could carry the ref to it at all
_OWNER_STARTS: Talk = frozenset({'owner.say', 'owner.question'})
_REF_CARRIERS: Talk = frozenset({*_OWNER_STARTS, 'worker.question'})
JOB_RUN_NAME = 'run'  # the name a collected job run's ref carries


def audit_file(ride: str) -> Path:
  """The ride's artifact audit, beside the store it outlives."""
  return artifacts_dir() / f'{ride}.jsonl'


def _denial(ref: str) -> str:
  return f'artifact {ref} is not shared with this peer'


class _Reach:
  """the refs one reader may read, in the order they reached it, and the
  digests they name — the access check, since reach is to the content."""

  def __init__(self) -> None:
    self.refs: dict[str, None] = {}
    self.digests: set[str] = set()

  def add(self, ref: str) -> None:
    self.refs.setdefault(ref, None)
    self.digests.add(split_ref(ref)[0])


class ArtifactAccess:
  def __init__(self, ride: str, content: ArtifactBytes):
    self.ride = ride
    self._content = content
    self._lock = threading.Lock()
    self._audit_lock = threading.Lock()
    self._reach: dict[str, _Reach] = {}
    self._host_reach = _Reach()
    self._admitted: dict[str, tuple[int, bool]] = {}
    self._bytes = 0
    self._audit_file = audit_file(ride)

  def mint(
    self,
    identity: PeerDescription,
    ancestors: Sequence[str],
    path: str,
    name: str | None = None,
  ) -> tuple[str, int]:
    try:
      name = path_name(path) if name is None else name
    except ValueError as error:
      raise ArtifactDenied(str(error)) from None
    return self._mint(
      TreeSource(identity.tree, identity.tree_view, path),
      name,
      identity.workspace,
      ancestors,
      event='mint',
      origin=path,
    )

  def mint_entry(
    self, identity: PeerDescription, ancestors: Sequence[str], entry: str, name: str
  ) -> tuple[str, int]:
    return self._mint(
      MintEntry(identity.workspace, entry),
      name,
      identity.workspace,
      ancestors,
      event='mint',
      origin=f'entry:{entry}',
    )

  def _mint(
    self,
    source: Path | TreeSource | MintEntry,
    name: str,
    workspace: str,
    ancestors: Sequence[str],
    *,
    event: str,
    origin: str,
  ) -> tuple[str, int]:
    staged = self._content.store(source)
    try:
      with contextlib.ExitStack() as refused:
        refused.callback(self._content.discard, staged)
        ref = compose_ref(staged.digest, name)
        self._admit(staged, origin)
        refused.pop_all()
      self._content.publish(staged)
    except (OSError, ValueError) as error:
      raise ArtifactDenied(str(error)) from None
    shared_with = {workspace, *ancestors}
    with self._lock:
      for reader in shared_with:
        self._reader(reader).add(ref)
    self.audit(
      event,
      {
        'peer': workspace,
        'path': origin,
        'ref': ref,
        'size': staged.size,
        'shared_with': sorted(shared_with),
      },
    )
    return ref, staged.size

  def _admit(self, staged: StagedArtifact, origin: str) -> None:
    shape = (staged.size, staged.directory)
    with self._lock:
      admitted = self._admitted.get(staged.digest)
      if admitted is not None:
        if admitted != shape:
          raise ArtifactDenied(f'artifact {staged.digest} has a different kind or size')
        return
      if self._bytes + staged.size > MAX_STORE_BYTES:
        raise ArtifactDenied(f'ingesting {origin!r} would exceed the store byte cap')
      self._admitted[staged.digest] = shape
      self._bytes += staged.size

  def _reader(self, workspace: str) -> _Reach:
    """the reach of the peer named `workspace`, created on first use; the
    caller holds the metadata lock."""
    reach = self._reach.get(workspace)
    if reach is None:
      reach = self._reach[workspace] = _Reach()
    return reach

  def reachable(self, ref: str, workspace: str) -> bool:
    """whether the peer named `workspace` may read `ref`'s content — one
    uniform check, identical whether or not the ref exists."""
    digest, _ = split_ref(ref)
    with self._lock:
      reach = self._reach.get(workspace)
      return reach is not None and digest in reach.digests

  def readable(self, workspace: str) -> list[str]:
    """the refs the peer named `workspace` may read, in the order they
    reached it."""
    with self._lock:
      reach = self._reach.get(workspace)
      return [] if reach is None else list(reach.refs)

  def resolve(self, ref: str, requester: str) -> Path:
    """the host path holding `ref`'s content, for the peer named `requester`;
    raises `ArtifactDenied` when it may not read it."""
    if not self.reachable(ref, requester):
      raise ArtifactDenied(_denial(ref))
    digest, _ = split_ref(ref)
    return self._content.object_path(digest)

  def share(self, refs: Sequence[str], *, to: str, by: str) -> None:
    """extend each ref's reach to the peer named `to`. The caller checked
    `by`'s own reach on the loop."""
    if len(refs) == 0:
      return
    with self._lock:
      reach = self._reader(to)
      for ref in refs:
        reach.add(ref)
    self.audit('share', {'by': by, 'to': to, 'refs': list(refs)})

  def _require_view(self, identity: PeerDescription, ref: str) -> None:
    if not self.reachable(ref, identity.workspace):
      raise ArtifactDenied(_denial(ref))
    if identity.expected:
      raise ArtifactDenied('no artifact view is mounted for a manually launched worker')

  def fetch(self, identity: PeerDescription, ref: str, *, checked: bool = False) -> str:
    self._require_view(identity, ref)
    path = self._content.materialize(
      identity.workspace, identity.artifact_view, ref, checked=checked
    )
    with self._lock:
      self._reader(identity.workspace).add(ref)
    self.audit('fetch', {'peer': identity.workspace, 'ref': ref, 'checked': checked})
    return path

  def locate(self, identity: PeerDescription, ref: str) -> str:
    self._require_view(identity, ref)
    path = self._content.locate(identity.workspace, identity.artifact_view, ref)
    if path is None:
      raise ArtifactDenied(f'artifact {ref} is not fetched yet; fetch it first')
    return path

  def export(self, ref: str, *, by: str) -> None:
    """extend `ref`'s reach to the operator. The caller checked `by`'s own reach
    and export right on the loop."""
    with self._lock:
      self._host_reach.add(ref)
    self.audit('export', {'by': by, 'ref': ref})

  def host_readable(self) -> list[str]:
    """the refs the operator may read, in the order they reached it."""
    with self._lock:
      return list(self._host_reach.refs)

  def _host_reads(self, ref: str) -> bool:
    digest, _ = split_ref(ref)
    with self._lock:
      return digest in self._host_reach.digests

  def share_from_host(self, source: Path, name: str, *, to: str) -> tuple[str, int]:
    """ingest the host path `source` as `name` and share it with the peer named
    `to`; the operator may read it afterwards. Heavy, called off-loop."""
    ref, size = self._mint(source, name, to, (), event='operator-share', origin=str(source))
    with self._lock:
      self._host_reach.add(ref)
    return ref, size

  def share_to_peer(self, ref: str, *, to: str) -> None:
    """share a ref the operator may read with the peer named `to`."""
    if not self._host_reads(ref):
      raise ArtifactDenied(f'artifact {ref} is not available to the operator')
    self.share((ref,), to=to, by='operator')

  def copy_to_host(self, ref: str, directory: Path) -> Path:
    if not self._host_reads(ref):
      raise ArtifactDenied(f'artifact {ref} is not available to the operator')
    destination = self._content.copy_to_host(ref, directory)
    self.audit('host-fetch', {'ref': ref, 'path': str(destination)})
    return destination

  def audit(self, event: str, entry: dict[str, Any]) -> None:
    """append one entry to the ride's artifact audit."""
    entry = {
      'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
      'event': event,
      'ride': self.ride,
      **entry,
    }
    try:
      self._audit_file.parent.mkdir(parents=True, exist_ok=True)
      with self._audit_lock, self._audit_file.open('a') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError as e:
      log.warning('could not append artifact audit record to %s: %s', self._audit_file, e)


def _validate_mint(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - _MINT_KEYS)
  if len(unknown) > 0:
    return f'unknown artifact.mint field(s): {", ".join(unknown)}'
  if ('path' in args) == ('entry' in args):
    return "artifact.mint needs exactly one of 'path' and 'entry'"
  if 'entry' in args:
    entry = args['entry']
    if not isinstance(entry, str):
      return "artifact.mint 'entry' must be a string"
    error = name_error(entry)
    if error is not None:
      return error
    if 'name' not in args:
      return "artifact.mint with 'entry' needs 'name'"
  else:
    path = args['path']
    if not isinstance(path, str) or len(path) == 0:
      return "artifact.mint needs a non-empty string 'path'"
  if 'name' in args:
    name = args['name']
    if not isinstance(name, str):
      return "artifact.mint 'name' must be a string"
    return name_error(name)
  return None


def _validate_fetch(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - _FETCH_KEYS)
  if len(unknown) > 0:
    return f'unknown artifact.fetch field(s): {", ".join(unknown)}'
  if not is_ref(args.get('ref')):
    return f"artifact.fetch needs a well-formed 'ref' ({REF_FORM})"
  if not isinstance(args.get('checked', False), bool):
    return "artifact.fetch 'checked' must be a boolean"
  return None


def _validate_locate(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - _LOCATE_KEYS)
  if len(unknown) > 0:
    return f'unknown artifact.locate field(s): {", ".join(unknown)}'
  if not is_ref(args.get('ref')):
    return f"artifact.locate needs a well-formed 'ref' ({REF_FORM})"
  return None


def _validate_share(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - _SHARE_KEYS)
  if len(unknown) > 0:
    return f'unknown artifact.share field(s): {", ".join(unknown)}'
  mission_id = args.get('id')
  if not isinstance(mission_id, str) or len(mission_id) == 0:
    return "artifact.share needs a non-empty string 'id'"
  if not is_ref(args.get('ref')):
    return f"artifact.share needs a well-formed 'ref' ({REF_FORM})"
  return None


def _validate_export(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - _EXPORT_KEYS)
  if len(unknown) > 0:
    return f'unknown artifact.export field(s): {", ".join(unknown)}'
  if not is_ref(args.get('ref')):
    return f"artifact.export needs a well-formed 'ref' ({REF_FORM})"
  return None


def _validate_host_share(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - {'id', 'ref', 'path', 'name'})
  if len(unknown) > 0:
    return f'unknown operator.artifact.share field(s): {", ".join(unknown)}'
  if not isinstance(args.get('id'), str) or len(args['id']) == 0:
    return "operator.artifact.share needs a non-empty string 'id'"
  if ('ref' in args) == ('path' in args):
    return "operator.artifact.share needs exactly one of 'ref' and 'path'"
  if 'ref' in args:
    if 'name' in args:
      return "operator.artifact.share takes 'name' only with 'path'"
    if not is_ref(args['ref']):
      return f"operator.artifact.share needs a well-formed 'ref' ({REF_FORM})"
    return None
  path = args['path']
  if not isinstance(path, str) or not os.path.isabs(path):
    return "operator.artifact.share needs an absolute string 'path'"
  if 'name' in args:
    name = args['name']
    if not isinstance(name, str):
      return "operator.artifact.share 'name' must be a string"
    return name_error(name)
  return None


def _validate_host_fetch(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - {'ref', 'to'})
  if len(unknown) > 0:
    return f'unknown operator.artifact.fetch field(s): {", ".join(unknown)}'
  if not is_ref(args.get('ref')):
    return f"operator.artifact.fetch needs a well-formed 'ref' ({REF_FORM})"
  if not isinstance(args.get('to'), str) or not os.path.isabs(args['to']):
    return "operator.artifact.fetch needs an absolute string 'to' directory"
  return None


class JobArtifacts:
  """`bro.broker.dispatcher.JobOutput` over one store: a broker job's run is
  collected in the store and answered with its ref, reaching the requesting
  peer and its owners exactly as that peer's own mint would."""

  def __init__(self, access: ArtifactAccess, facts: PeerFacts, content: ArtifactBytes):
    self._access = access
    self._facts = facts
    self._content = content

  def open(self) -> Path:
    return self._content.job_run()

  async def record_status(self, directory: Path, status: dict[str, Any]) -> None:
    await asyncio.to_thread(self._content.record_job_status, directory, status)

  async def remove(self, directory: Path) -> None:
    await asyncio.to_thread(self._content.remove_job_run, directory)

  async def collect(self, directory: Path, context: Dispatcher, requester: Peer) -> dict:
    identity = self._facts.resolve(context, requester)
    ancestors = self._facts.ancestors(context, requester)
    ref, size = await asyncio.to_thread(
      self._access._mint,
      directory,
      JOB_RUN_NAME,
      identity.workspace,
      ancestors,
      event='job',
      origin=str(directory),
    )
    return {'ref': ref, 'size': size}


class ArtifactControl:
  """The artifact kinds and worker-type resolver over one store.

  `mint`, `fetch`, `locate`, `listing`, `share`, and `export` register as the broker's artifact request handlers,
  and `host_share`, `host_fetch`, and `host_listing` as the operator channel's.
  Everything here runs on the broker loop, with store content work threaded.
  """

  def __init__(self, access: ArtifactAccess, facts: PeerFacts):
    self._access = access
    self._facts = facts

  def mint(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    try:
      identity = self._facts.resolve(context, peer)
      ancestors = self._facts.ancestors(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact mint denied: {reason}')
      return
    error = _validate_mint(args)
    if error is not None:
      self._deny(context, peer, message, identity, error)
      return
    self._answer_off_loop(
      context, peer, message.request_id, lambda: self._minted(identity, ancestors, args)
    )

  def _minted(
    self, identity: PeerDescription, ancestors: Sequence[str], args: dict[str, Any]
  ) -> dict[str, Any]:
    if 'entry' in args:
      ref, size = self._access.mint_entry(identity, ancestors, args['entry'], args['name'])
    else:
      ref, size = self._access.mint(identity, ancestors, args['path'], args.get('name'))
    return {'ref': ref, 'size': size}

  def fetch(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    try:
      identity = self._facts.resolve(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact fetch denied: {reason}')
      return
    error = _validate_fetch(args)
    if error is not None:
      self._deny(context, peer, message, identity, error)
      return
    ref, checked = args['ref'], args.get('checked', False)
    self._answer_off_loop(
      context,
      peer,
      message.request_id,
      lambda: {'path': self._access.fetch(identity, ref, checked=checked)},
    )

  def locate(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    try:
      identity = self._facts.resolve(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact locate denied: {reason}')
      return
    error = _validate_locate(args)
    if error is not None:
      self._deny(context, peer, message, identity, error)
      return
    ref = args['ref']
    self._answer_off_loop(
      context, peer, message.request_id, lambda: {'path': self._access.locate(identity, ref)}
    )

  def listing(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    try:
      identity = self._facts.resolve(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact list denied: {reason}')
      return
    self._page(context, peer, message, identity, self._access.readable(identity.workspace))

  def host_listing(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    self._page(context, peer, message, None, self._access.host_readable())

  def _page(
    self,
    context: Dispatcher,
    peer: Peer,
    message: Message,
    identity: Optional[PeerDescription],
    refs: Sequence[str],
  ) -> None:
    from bro.broker import brotocol

    try:
      cursor = brotocol.index_cursor(message.args, len(refs))
      value = brotocol.frame_page(
        message.request_id, 'refs', refs[cursor:], lambda count: cursor + count
      )
    except ValueError as error:
      self._deny(context, peer, message, identity, f'artifact list denied: {error}')
      return
    context.reply(peer, {'outcome': 'ok', 'value': value})

  def share(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    try:
      owner = self._facts.resolve(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact share denied: {reason}')
      return
    error = _validate_share(args)
    if error is not None:
      self._deny(context, peer, message, owner, error)
      return
    mission_id = args['id']
    record = context.journal.records.get(mission_id)
    if record is None or record.terminal or record.owner != peer:
      self._deny(
        context,
        peer,
        message,
        owner,
        f'no live mission {mission_id!r} owned by this peer',
      )
      return
    if record.talk.isdisjoint(_REF_CARRIERS):
      self._deny(
        context,
        peer,
        message,
        owner,
        f'artifact share denied: the talk of mission {mission_id!r} carries no ref to its '
        f'worker; it needs one of {", ".join(sorted(_REF_CARRIERS))}',
      )
      return
    ref = args['ref']
    try:
      self._access.resolve(ref, owner.workspace)
    except ArtifactDenied:
      self._deny(
        context,
        peer,
        message,
        owner,
        f'cannot share artifact the owner cannot reach: {ref}',
      )
      return
    try:
      worker = self._worker_workspace(mission_id)
    except ArtifactDenied as reason:
      self._deny(context, peer, message, owner, str(reason))
      return
    announced = not record.talk.isdisjoint(_OWNER_STARTS)
    self._answer_off_loop(
      context,
      peer,
      message.request_id,
      lambda: self._shared(ref, owner=owner.workspace, worker=worker),
      then=(lambda _: self._announce(context, mission_id, ref, 'owner')) if announced else None,
    )

  def _worker_workspace(self, mission_id: str) -> str:
    """the workspace whose view an artifact share into `mission_id` extends;
    raises `ArtifactDenied` when that mission has none."""
    try:
      if self._facts.for_mission(mission_id).expected:
        raise ArtifactDenied(
          'artifact share denied: no artifact view is mounted for a manually launched worker'
        )
      return self._facts.describe(mission_id).workspace
    except UnattributablePeer:
      raise ArtifactDenied(
        f'artifact share denied: mission {mission_id!r} has no available artifact workspace'
      ) from None

  def export(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    try:
      identity = self._facts.resolve(context, peer)
    except UnattributablePeer as reason:
      self._deny(context, peer, message, None, f'artifact export denied: {reason}')
      return
    error = _validate_export(message.args)
    if error is not None:
      self._deny(context, peer, message, identity, error)
      return
    record = identity.mission_record
    if record is None or record.descriptor.values.get('export') is not True:
      self._deny(
        context,
        peer,
        message,
        identity,
        'artifact export denied: this session was not started with bro.export',
      )
      return
    ref = message.args['ref']
    if not self._access.reachable(ref, identity.workspace):
      self._deny(context, peer, message, identity, _denial(ref))
      return
    self._answer_off_loop(
      context, peer, message.request_id, lambda: self._exported(ref, identity.workspace)
    )

  def _exported(self, ref: str, workspace: str) -> dict[str, Any]:
    self._access.export(ref, by=workspace)
    return {}

  def host_share(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    error = _validate_host_share(args)
    if error is not None:
      self._deny(context, peer, message, None, error)
      return
    mission_id = args['id']
    record = context.journal.records.get(mission_id)
    if record is None or record.terminal:
      self._deny(context, peer, message, None, f'no live mission {mission_id!r}')
      return
    try:
      worker = self._worker_workspace(mission_id)
    except ArtifactDenied as reason:
      self._deny(context, peer, message, None, str(reason))
      return

    def announce(value: dict[str, Any]) -> None:
      self._announce(context, mission_id, value['ref'], 'operator')

    if 'ref' in args:
      ref = args['ref']
      self._answer_off_loop(
        context,
        peer,
        message.request_id,
        lambda: self._host_shared_ref(ref, worker),
        then=announce,
      )
      return
    source = Path(args['path'])
    try:
      name = args['name'] if 'name' in args else path_name(str(source))
    except ValueError as reason:
      self._deny(context, peer, message, None, str(reason))
      return
    self._answer_off_loop(
      context,
      peer,
      message.request_id,
      lambda: self._host_shared_path(source, name, worker),
      then=announce,
    )

  def _host_shared_ref(self, ref: str, worker: str) -> dict[str, Any]:
    self._access.share_to_peer(ref, to=worker)
    return {'ref': ref}

  def _host_shared_path(self, source: Path, name: str, worker: str) -> dict[str, Any]:
    ref, size = self._access.share_from_host(source, name, to=worker)
    return {'ref': ref, 'size': size}

  def host_fetch(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    args = message.args
    error = _validate_host_fetch(args)
    if error is not None:
      self._deny(context, peer, message, None, error)
      return
    ref, directory = args['ref'], Path(args['to'])
    self._answer_off_loop(
      context,
      peer,
      message.request_id,
      lambda: {'path': str(self._access.copy_to_host(ref, directory))},
    )

  def _shared(self, ref: str, *, owner: str, worker: str) -> dict[str, Any]:
    self._access.share((ref,), to=worker, by=owner)
    return {}

  def _announce(
    self, context: Dispatcher, mission_id: str, ref: str, sharer: Literal['owner', 'operator']
  ) -> None:
    record = context.journal.records.get(mission_id)
    if record is not None and not record.terminal:
      context.journal.share(record, ref, sharer)

  def resolve(self, ref: str, peer: PeerDescription) -> Path:
    return self._access.resolve(ref, peer.workspace)

  def _answer_off_loop(
    self,
    context: Dispatcher,
    peer: Peer,
    request_id: str,
    work: Callable[[], dict[str, Any]],
    *,
    then: Optional[Callable[[dict[str, Any]], None]] = None,
  ) -> None:
    from bro.broker import brotocol

    async def answer() -> dict[str, Any]:
      value = await asyncio.to_thread(work)
      if then is not None:
        then(value)
      return value

    task = asyncio.ensure_future(answer())

    def _answered(finished: asyncio.Task) -> None:
      if finished.cancelled():
        return
      error = finished.exception()
      if error is None:
        result = brotocol.result(request_id, 'ok', value=finished.result())
      elif isinstance(error, ArtifactDenied):
        log.warning('artifact: %s', error)
        self._access.audit('deny', {'request_id': request_id, 'reason': str(error)})
        result = brotocol.result(request_id, 'denied', error=str(error))
      else:
        log.warning('artifact request %s failed: %r', request_id, error)
        result = brotocol.result(request_id, 'failed', error=str(error), detail={'reason': 'error'})
      context.deliver(peer, result)

    task.add_done_callback(_answered)

  def _deny(
    self,
    context: Dispatcher,
    peer: Peer,
    message: Message,
    identity: Optional[PeerDescription],
    error: str,
  ) -> None:
    log.warning('artifact: %s', error)
    context.reply(peer, {'outcome': 'denied', 'error': error})
    entry: dict[str, Any] = {'request_id': message.id, 'reason': error}
    if identity is not None:
      entry['peer'] = identity.workspace
    self._access.audit('deny', entry)
