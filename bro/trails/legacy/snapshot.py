"""Copy the served legacy store into its on-disk layout."""

import fcntl
import json
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from bro.trails.directory import open_directory
from bro.trails.legacy.model import canonical_json_bytes, is_sha256
from bro.trails.legacy.network import NetworkStore
from bro.trails.legacy.store import InvalidRequest
from bro.trails.model import timestamp

_METADATA = 'snapshot.json'


def snapshot(client: NetworkStore, root: Path, *, jobs: int) -> int:
  if jobs < 1:
    raise InvalidRequest('jobs must be positive')
  with _snapshot_root(root):
    taken_at = timestamp(datetime.now(UTC))
    trail_ids = _inventory(client)
    trails = root / 'trails'
    (trails / 'tools').mkdir(mode=0o700, parents=True, exist_ok=True)
    inventory = root / 'inventory.json'
    inventory.unlink(missing_ok=True)
    with _staging(root) as staging:
      with ThreadPoolExecutor(max_workers=jobs) as executor:
        for _ in executor.map(
          lambda trail_id: _copy_trail(client, trails, staging, trail_id), trail_ids
        ):
          pass
      retired = staging / 'retired'
      retired.mkdir()
      for trail in trails.iterdir():
        if trail.name != 'tools' and trail.name not in trail_ids and trail.is_dir():
          trail.replace(retired / trail.name)
      metadata = staging / _METADATA
      metadata.write_bytes(canonical_json_bytes({'taken_at': taken_at}))
      metadata.replace(root / _METADATA)
      staged_inventory = staging / inventory.name
      staged_inventory.write_bytes(_json_bytes(sorted(trail_ids)))
      staged_inventory.replace(inventory)
    return len(trail_ids)


def capture_time(root: Path) -> datetime:
  metadata = json.loads((root / _METADATA).read_bytes())
  if not isinstance(metadata, dict) or metadata.keys() != {'taken_at'}:
    raise ValueError('snapshot metadata must contain taken_at')
  value = metadata['taken_at']
  if not isinstance(value, str):
    raise ValueError('snapshot taken_at must be a utc timestamp')
  moment = datetime.fromisoformat(value)
  if timestamp(moment) != value:
    raise ValueError('snapshot taken_at must be a utc timestamp with microseconds')
  return moment


@contextmanager
def locked(root: Path, *, exclusive: bool) -> Iterator[None]:
  with open_directory(root) as descriptor:
    fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
    yield


@contextmanager
def _snapshot_root(root: Path) -> Iterator[None]:
  root.mkdir(mode=0o700, parents=True, exist_ok=True)
  with locked(root, exclusive=True):
    marker = root / '.trails-snapshot'
    if marker.is_symlink() or not marker.is_file():
      if any(root.iterdir()):
        raise InvalidRequest(f'snapshot destination is not empty and not a snapshot: {root}')
      marker.touch(mode=0o600, exist_ok=False)
    yield


@contextmanager
def _staging(root: Path) -> Iterator[Path]:
  path = root / '.snapshot-staging'
  if path.exists():
    shutil.rmtree(path)
  path.mkdir(mode=0o700)
  try:
    yield path
  finally:
    shutil.rmtree(path)


def _inventory(client: NetworkStore) -> set[str]:
  trail_ids: set[str] = set()
  cursor = None
  while True:
    page = client.inventory(cursor=cursor)
    for trail_id in page['ids']:
      if (
        not isinstance(trail_id, str)
        or trail_id in ('', '.', '..', 'tools')
        or '/' in trail_id
        or '\0' in trail_id
      ):
        raise InvalidRequest(f'invalid inventory trail id: {trail_id!r}')
      trail_ids.add(trail_id)
    cursor = page['next']
    if cursor is None:
      return trail_ids


def _copy_trail(client: NetworkStore, trails: Path, staging: Path, trail_id: str) -> None:
  header = client.served_header(trail_id)
  destination = trails / trail_id
  header_path = destination / 'header.json'
  rows_path = destination / 'steps.jsonl'
  if (
    not destination.is_symlink()
    and rows_path.is_file()
    and header_path.is_file()
    and header_path.read_bytes() == header
  ):
    return
  extent = json.loads(header)['extent']
  if type(extent) is not int or extent < 0:
    raise InvalidRequest(f'trail {trail_id} has an invalid extent')
  with TemporaryDirectory(dir=staging) as temporary:
    work = Path(temporary)
    copy = work / 'trail'
    copy.mkdir(mode=0o700)
    staged_rows = copy / rows_path.name
    with staged_rows.open('wb') as stream:
      for row in _counted_rows(client, trail_id, extent):
        stream.write(_json_bytes(row) + b'\n')
        digest = row.get('tools_sha256')
        if digest is not None:
          _copy_tool(client, trails / 'tools', work, digest)
    (copy / header_path.name).write_bytes(header)
    if destination.exists() or destination.is_symlink():
      destination.replace(work / 'previous')
    copy.replace(destination)


def _counted_rows(client: NetworkStore, trail_id: str, extent: int) -> Iterator[dict]:
  copied = 0
  after = None
  while copied < extent:
    page = client.served_steps(trail_id, after=after, limit=min(100, extent - copied))
    for row in page['steps']:
      if row['step_id'] >= extent:
        raise InvalidRequest(f'trail {trail_id}: expected {extent} rows, found {copied}')
      yield row
      copied += 1
    after = page['next']
    if after is None:
      break
  if copied != extent:
    raise InvalidRequest(f'trail {trail_id}: expected {extent} rows, found {copied}')


def _copy_tool(client: NetworkStore, tools: Path, staging: Path, digest: str) -> None:
  if not is_sha256(digest):
    raise InvalidRequest(f'invalid tool digest: {digest!r}')
  destination = tools / f'{digest}.json'
  if not destination.is_file():
    source = staging / destination.name
    source.write_bytes(canonical_json_bytes(client.get_tool(digest)))
    source.replace(destination)


def _json_bytes(value: object) -> bytes:
  return json.dumps(value, separators=(',', ':')).encode('ascii')
