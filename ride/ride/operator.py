"""Operator access to a running root through its private control record."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncGenerator, Generator
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bro.workspace.paths import ensure_runtime_root, is_workspace_name, runtime_base

if TYPE_CHECKING:
  from bro.broker.brotocol import Message
  from bro.broker.client import Client
  from bro.broker.dispatcher import Broker, Dispatcher, RequestHandler
  from bro.broker.runtime import Peer
  from ride.peer_facts import PeerFacts

MISSIONS = 'operator.missions'
ARTIFACT_SHARE = 'operator.artifact.share'
ARTIFACT_FETCH = 'operator.artifact.fetch'
ARTIFACT_LIST = 'operator.artifact.list'

_INDEX_SUFFIX = '.missions'
_REQUEST_TIMEOUT = 30


class OperatorUnavailable(RuntimeError):
  pass


class MissionIndexUnavailable(RuntimeError):
  pass


def _directory() -> Path:
  return runtime_base() / 'control'


def _path(root: str) -> Path:
  if not is_workspace_name(root):
    raise ValueError(f'not a usable root name: {root!r}')
  return _directory() / f'{root}.json'


@dataclass(frozen=True)
class ControlRecord:
  address: str
  runtime: str


def read_control(root: str) -> ControlRecord:
  try:
    data = json.loads(_path(root).read_text())
  except FileNotFoundError:
    raise ValueError(f'root {root!r} has no operator control file') from None
  if not isinstance(data, dict) or set(data) != {'address', 'runtime'}:
    raise ValueError(f'root {root!r} has an invalid operator control file')
  if not all(isinstance(value, str) and value for value in data.values()):
    raise ValueError(f'root {root!r} has an invalid operator control file')
  from bro.broker.transports.tcp import parse_address

  parse_address(data['address'])
  return ControlRecord(**data)


def _index_path(control: Path) -> Path:
  return control.with_suffix(_INDEX_SUFFIX)


def _mission_marker(index: Path, mission: str) -> Path:
  return index / sha256(mission.encode()).hexdigest()


def publish_mission(root: str, mission: str) -> None:
  index = _index_path(_path(root))
  try:
    _mission_marker(index, mission).touch(mode=0o600, exist_ok=False)
  except OSError as error:
    raise MissionIndexUnavailable(
      f'cannot index mission {mission!r} for root {root!r}: {error}'
    ) from error


def _remove_index(index: Path) -> None:
  try:
    index.lstat()
  except FileNotFoundError:
    return
  shutil.rmtree(index)


@contextlib.contextmanager
def _directory_lock(*, read_only: bool = False) -> Generator[None]:
  directory = _directory()
  if not read_only:
    ensure_runtime_root()
    directory.mkdir(mode=0o700, exist_ok=True)
  with (directory / '.lock').open('r' if read_only else 'a') as stream:
    fcntl.flock(stream, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
    yield


@contextlib.contextmanager
def _try_record_lock(path: Path, *, shared: bool = False) -> Generator[bool]:
  with path.open() as stream:
    try:
      operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
      fcntl.flock(stream, operation | fcntl.LOCK_NB)
    except BlockingIOError:
      yield False
    else:
      yield True


@contextlib.contextmanager
def publish_control(root: str, record: ControlRecord) -> Generator[None]:
  path = _path(root)
  with contextlib.ExitStack() as stack:
    with _directory_lock():
      if path.exists():
        with _try_record_lock(path) as unlocked:
          if not unlocked:
            raise RuntimeError(f'root {root!r} already has an active operator channel')
      descriptor, temporary_name = tempfile.mkstemp(dir=path.parent, prefix='.control-')
      temporary = Path(temporary_name)
      stack.callback(temporary.unlink, missing_ok=True)
      stream = stack.enter_context(os.fdopen(descriptor, 'w'))
      fcntl.flock(stream, fcntl.LOCK_EX)
      json.dump(asdict(record), stream)
      stream.flush()
      index = _index_path(path)
      _remove_index(index)
      index.mkdir(mode=0o700)
      os.replace(temporary, path)
    try:
      yield
    finally:
      with _directory_lock():
        path.unlink()
        _remove_index(index)


def clean_controls(*, dry_run: bool = False) -> tuple[int, int]:
  removed = active = 0
  with _directory_lock():
    paths = [*_directory().glob('*.json'), *_directory().glob('.control-*')]
    for path in sorted(paths):
      with _try_record_lock(path) as unlocked:
        if not unlocked:
          active += 1
        else:
          if not dry_run:
            path.unlink()
          removed += 1
    for index in sorted(_directory().glob(f'*{_INDEX_SUFFIX}')):
      if not index.with_suffix('.json').exists() and not dry_run:
        _remove_index(index)
  return removed, active


class OperatorControl:
  def __init__(self, broker: Broker, *, root: str, runtime: str, peers: PeerFacts):
    self._broker = broker
    self._root = root
    self._runtime = runtime
    self._peers = peers
    self._peer: Peer | None = None
    self.on(MISSIONS, self._missions)

  def on(self, kind: str, handler: RequestHandler) -> None:
    def operator_only(context: Dispatcher, peer: Peer, message: Message) -> None:
      if self._peer is None or peer != self._peer:
        context.reply(peer, {'outcome': 'denied', 'error': 'operator channel required'})
        return
      handler(context, peer, message)

    self._broker.on(kind, operator_only)

  @contextlib.asynccontextmanager
  async def lifetime(self, context: Dispatcher) -> AsyncGenerator[None]:
    from bro.broker.transports.tcp import LOCAL_HOST, Endpoint

    async with context.request_channel() as provisioned:
      endpoint = provisioned.host_endpoint
      if not isinstance(endpoint, Endpoint):
        raise TypeError('operator channel needs a TCP endpoint')
      self._peer = provisioned.channel
      try:
        with publish_control(
          self._root, ControlRecord(endpoint.address(LOCAL_HOST), self._runtime)
        ):
          yield
      finally:
        self._peer = None

  def _missions(self, context: Dispatcher, peer: Peer, message: Message) -> None:
    from bro.broker import brotocol

    missions = self._peers.missions()
    try:
      cursor = brotocol.index_cursor(message.args, len(missions))
      value = brotocol.frame_page(
        message.request_id, 'missions', missions[cursor:], lambda count: cursor + count
      )
    except ValueError as error:
      context.reply(peer, {'outcome': 'denied', 'error': f'mission listing denied: {error}'})
      return
    context.reply(peer, {'outcome': 'ok', 'value': value})


@contextlib.contextmanager
def _operator_client(root: str, kind: str) -> Generator[Client]:
  from bro.broker.client import Client
  from bro.broker.transport import connect

  record = read_control(root)
  try:
    with _directory_lock(), Client(connect(record.address)) as client:
      yield client
  except OSError as error:
    raise OperatorUnavailable(
      f'root {root!r} operator channel is unavailable for {kind}: {error}'
    ) from error


def _call(
  client: Client, kind: str, args: dict[str, Any], timeout: float = _REQUEST_TIMEOUT
) -> dict[str, Any]:
  result = client.call(kind, args, timeout=timeout).payload
  if result.get('outcome') != 'ok':
    raise ValueError(f'{kind} refused: {result.get("error", result)}')
  return result['value']


def list_missions(root: str) -> int:
  print(json.dumps(mission_rows(root), indent=2))
  return 0


def _request(
  root: str, kind: str, args: dict[str, Any], *, timeout: float = _REQUEST_TIMEOUT
) -> dict[str, Any]:
  with _operator_client(root, kind) as client:
    return _call(client, kind, args, timeout)


def commit_launch(root: str, token: str, spec: Any) -> dict[str, Any]:
  fields = {
    'placement': spec.isolation.value,
    **({'harness': spec.harness} if spec.harness_set else {}),
    'hold': spec.hold,
    'timeout': None,
    'pass': spec.cred,
    'grant': spec.grant,
    'revoke': spec.revoke,
  }
  if spec.export:
    fields['export'] = True
  if spec.llm is not None:
    fields['llm'] = spec.llm
  return _request(root, 'operator.commit', {'token': token, 'fields': fields})


def claim_launch(root: str, token: str, commit: str, workspace: str) -> None:
  _request(root, 'operator.claim', {'token': token, 'commit': commit, 'workspace': workspace})


def live_roots() -> list[str]:
  roots = []
  for path in sorted(_directory().glob('*.json')):
    try:
      mission_rows(path.stem)
    except OperatorUnavailable:
      continue
    roots.append(path.stem)
  return roots


def _control_paths() -> list[Path]:
  directory = _directory()
  try:
    return sorted(path for path in directory.iterdir() if path.suffix == '.json')
  except FileNotFoundError:
    return []
  except OSError as error:
    raise OperatorUnavailable(
      f'cannot read operator control directory {directory}: {error}'
    ) from error


def _lists_mission(path: Path, mission: str) -> bool:
  with _try_record_lock(path, shared=True) as unlocked:
    if unlocked:
      raise OperatorUnavailable('operator control record is stale; run ride clean')
    index = _index_path(path)
    try:
      mode = index.lstat().st_mode
    except FileNotFoundError:
      raise OperatorUnavailable('no mission index; restart the root') from None
    if not stat.S_ISDIR(mode):
      raise OperatorUnavailable(f'mission index is not a directory: {index}')
    marker = _mission_marker(index, mission)
    try:
      mode = marker.lstat().st_mode
    except FileNotFoundError:
      return False
    if not stat.S_ISREG(mode):
      raise OperatorUnavailable(f'mission marker is not a file: {marker}')
    return True


def find_root(mission: str) -> str:
  matches = []
  skipped = []
  paths = _control_paths()
  if paths:
    try:
      with _directory_lock(read_only=True):
        for path in paths:
          try:
            if _lists_mission(path, mission):
              matches.append(path.stem)
          except FileNotFoundError:
            continue
          except (OperatorUnavailable, OSError) as error:
            skipped.append(f'root {path.stem!r}: {error}')
    except OSError as error:
      raise OperatorUnavailable(
        f'cannot lock operator control directory {_directory()}: {error}'
      ) from error
  if len(matches) == 1:
    return matches[0]
  message = f'{len(matches)} roots listed mission {mission!r}'
  if matches:
    message += ': ' + ', '.join(map(repr, matches))
  if skipped:
    message += '; skipped ' + '; '.join(skipped)
  raise ValueError(message)


def mission_rows(root: str) -> list[dict[str, Any]]:
  rows = []
  args = {}
  with _operator_client(root, MISSIONS) as client:
    while True:
      value = _call(client, MISSIONS, args)
      rows.extend(value['missions'])
      if 'cursor' not in value:
        return rows
      args = {'cursor': value['cursor']}


def override(root: str, mission: str, changes: list[tuple[str, str]]) -> int:
  value = _request(root, 'operator.override', {'id': mission, 'changes': changes})
  print(json.dumps(value, indent=2))
  return 0


def register_applier(root: str, mission: str) -> dict[str, str]:
  return _request(root, 'operator.applier', {'token': mission})


def share_artifact(root: str, mission: str, subject: str, name: str | None) -> int:
  """share a host path, or an artifact ref the operator may read, with a live mission."""
  from bro.artifact import DEFAULT_TIMEOUT, is_ref

  args: dict[str, Any] = {'id': mission}
  if is_ref(subject):
    args['ref'] = subject
  else:
    args['path'] = str(Path(subject).expanduser().resolve())
  if name is not None:
    args['name'] = name
  value = _request(root, ARTIFACT_SHARE, args, timeout=DEFAULT_TIMEOUT)
  print(value['ref'])
  return 0


def fetch_artifact(root: str, ref: str, directory: Path) -> int:
  """copy an artifact the operator may read to `directory` and print where it landed."""
  from bro.artifact import DEFAULT_TIMEOUT

  value = _request(
    root,
    ARTIFACT_FETCH,
    {'ref': ref, 'to': str(directory.expanduser().resolve())},
    timeout=DEFAULT_TIMEOUT,
  )
  print(value['path'])
  return 0


def list_artifacts(root: str) -> int:
  """print every artifact ref the operator may read, one per line."""
  refs: list[str] = []
  args: dict[str, Any] = {}
  while True:
    value = _request(root, ARTIFACT_LIST, args)
    refs.extend(value['refs'])
    if 'cursor' not in value:
      break
    args = {'cursor': value['cursor']}
  for ref in refs:
    print(ref)
  return 0
