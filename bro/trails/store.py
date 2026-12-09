"""The synchronous trail store contract."""

import base64
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, NotRequired, Self, TypedDict

from bro.base import credentials
from bro.trails import wire
from bro.trails.derivations import IndexReport
from bro.trails.model import (
  AppendConflict as AppendConflict,
  BuildStamp,
  Header,
  InvalidRequest as InvalidRequest,
  NoProjector as NoProjector,
  PermissionDenied as PermissionDenied,
  Row,
  RowEntry,
  StartRequest,
  StoredHeader,
  StoredRow,
  ToolNotFound as ToolNotFound,
  TrailCollision as TrailCollision,
  TrailHasForks as TrailHasForks,
  TrailNotFound as TrailNotFound,
  TransientUnavailable as TransientUnavailable,
  canonical_json_bytes,
  is_trail_id,
  record_sha256,
  tools_sha256,
  trail_sha256,
)
from bro.trails.projectors import MESSAGE_TYPES, IndexState, Message, MessageType
from bro.trails.search import SearchPage, SearchQuery
from bro.workspace import paths

LIST_PAGE_SIZE = 100
ROW_PAGE_SIZE = 100
MAX_LIST_PAGE_SIZE = 100
MAX_ROW_PAGE_SIZE = 500
POSTGRES_DEFAULT_PORT = 5432


class Started(TypedDict):
  id: str
  started_at: str
  extent: int
  created: bool


class Appended(TypedDict):
  extent: int
  appended: int
  duplicate: NotRequired[bool]


class TrailExtent(TypedDict):
  trail_id: str
  extent: int


class ImportStarted(TrailExtent):
  digest: str
  created: bool


class ImportSealed(TrailExtent):
  duplicate: NotRequired[bool]


class RebuildStamp(BuildStamp):
  current: bool
  refused: NotRequired[Literal[True]]


class Reindexed(TypedDict):
  trail_id: str
  index: RebuildStamp | None
  search: RebuildStamp | None


def rebuild_stamp(stamp: BuildStamp | None, *, state: IndexState) -> RebuildStamp | None:
  if stamp is None:
    return None
  outcome: RebuildStamp = {
    'by': stamp['by'],
    'through': stamp['through'],
    'build': stamp['build'],
    'current': state == 'current',
  }
  if 'failed' in stamp:
    outcome['failed'] = stamp['failed']
  if state == 'newer':
    outcome['refused'] = True
  return outcome


class Checked(TrailExtent):
  digest: str
  ok: bool


class TrailPage(TypedDict):
  trails: list[Header]
  next: str | None


class RowWindow(TypedDict):
  next: int | None
  last: int | None


class RowPage(RowWindow):
  rows: list[Row]


class MessagePage(RowWindow):
  messages: list[Message]


ExportSnapshot = tuple[StoredHeader, Iterator[StoredRow]]
IndexSnapshot = tuple[Header, Iterator[tuple[int, RowEntry | None]]]


class TrailsStore(ABC):
  @abstractmethod
  def start_trail(self, request: StartRequest) -> Started: ...

  @abstractmethod
  def append_records(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
  ) -> Appended: ...

  @abstractmethod
  def end_trail(self, trail_id: str, reason: str, detail: str | None = None) -> None: ...

  @abstractmethod
  def keepalive(self, trail_id: str) -> None: ...

  @abstractmethod
  def get_trail(self, trail_id: str) -> Header: ...

  @abstractmethod
  def list_trails(
    self,
    *,
    harness: str | None = None,
    bro: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    forked_from: str | None = None,
    start: str | None = None,
    end: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
  ) -> TrailPage: ...

  @abstractmethod
  def search(
    self, query: SearchQuery, cursor: str | None = None, limit: int | None = None
  ) -> SearchPage: ...

  @abstractmethod
  def get_rows(
    self, trail_id: str, *, after: int | None = None, limit: int | None = None
  ) -> RowPage: ...

  @abstractmethod
  def get_row(self, trail_id: str, step: int) -> Row: ...

  @abstractmethod
  def get_messages(
    self,
    trail_id: str,
    *,
    types: Iterable[MessageType] | None = None,
    after: int | None = None,
    limit: int | None = None,
  ) -> MessagePage: ...

  @abstractmethod
  def get_tool(self, digest: str) -> list: ...

  @abstractmethod
  def begin_import(self, header: StoredHeader, *, replace: bool = False) -> ImportStarted: ...

  @abstractmethod
  def import_rows(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
  ) -> Appended: ...

  @abstractmethod
  def seal_import(self, trail_id: str, digest: str) -> ImportSealed: ...

  @abstractmethod
  def delete_trail(self, trail_id: str) -> TrailExtent: ...

  @abstractmethod
  def index_report(self) -> IndexReport: ...

  @abstractmethod
  def reindex(self, trail_id: str) -> Reindexed: ...

  @abstractmethod
  def check(self, trail_id: str | None = None) -> list[Checked]: ...

  def iter_trails(self, **selectors: Any) -> Iterator[Header]:
    cursor = None
    while True:
      page = self.list_trails(cursor=cursor, **selectors)
      yield from page['trails']
      cursor = page['next']
      if cursor is None:
        return

  @abstractmethod
  def export_snapshot(self, trail_id: str) -> AbstractContextManager[ExportSnapshot]:
    """Read a stored header and its counted row prefix for export."""

  @contextmanager
  def index_snapshot(self, trail_id: str) -> Iterator[IndexSnapshot]:
    """Read a header and iterate entries up to its index's covered extent."""
    header = self.get_trail(trail_id)
    index = header['index']
    through = 0 if index is None else index['through']
    yield header, self._paged_index_entries(trail_id, through)

  def _paged_index_entries(
    self, trail_id: str, through: int
  ) -> Iterator[tuple[int, RowEntry | None]]:
    after = None
    remaining = through
    while remaining:
      limit = min(ROW_PAGE_SIZE, remaining)
      rows = self.get_rows(trail_id, after=after, limit=limit)['rows']
      if len(rows) > limit:
        raise ValueError(f'trail {trail_id} returned more than {limit} rows')
      if not rows:
        return
      for row in rows:
        yield row['step'], row['index']
      remaining -= len(rows)
      after = rows[-1]['step']

  def collect_rows(self, trail_id: str, *, extent: int, tail_from: int | None = None) -> list[Row]:
    def fetch(after: int | None, limit: int) -> tuple[list[Row], int | None]:
      page = self.get_rows(trail_id, after=after, limit=limit)
      return page['rows'], page['last']

    return _collect_windows(extent, fetch, tail_from=tail_from)

  def collect_messages(
    self,
    trail_id: str,
    *,
    extent: int,
    types: Iterable[MessageType] | None = None,
    tail_from: int | None = None,
  ) -> list[Message]:
    selected = message_types(types)

    def fetch(after: int | None, limit: int) -> tuple[list[Message], int | None]:
      page = self.get_messages(trail_id, types=selected, after=after, limit=limit)
      return page['messages'], page['last']

    return _collect_windows(extent, fetch, tail_from=tail_from)

  @abstractmethod
  def close(self) -> None: ...

  def __enter__(self) -> Self:
    return self

  def __exit__(
    self,
    exception_type: type[BaseException] | None,
    exception: BaseException | None,
    traceback: TracebackType | None,
  ) -> None:
    self.close()


def _collect_windows[Item](
  extent: int,
  fetch: Callable[[int | None, int], tuple[list[Item], int | None]],
  *,
  tail_from: int | None,
) -> list[Item]:
  require_ordinal(extent, 'extent')

  def collect(start: int, stop: int, page_size: int) -> list[Item]:
    items: list[Item] = []
    while start < stop:
      limit = min(page_size, stop - start)
      page, last = fetch(None if start == 0 else start - 1, limit)
      if last is None or not start <= last < start + limit:
        raise ValueError(
          f'page ended at {last}, expected a step from {start} to {start + limit - 1}'
        )
      items.extend(page)
      start = last + 1
    return items

  if tail_from is not None:
    require_ordinal(tail_from, 'tail start')
    if tail_from > extent:
      raise InvalidRequest('tail start is past the requested extent')
    return collect(tail_from, extent, MAX_ROW_PAGE_SIZE)

  def window(start: int) -> list[Item]:
    return collect(start, min(start + ROW_PAGE_SIZE, extent), ROW_PAGE_SIZE)

  with ThreadPoolExecutor(max_workers=8) as executor:
    return [
      item for items in executor.map(window, range(0, extent, ROW_PAGE_SIZE)) for item in items
    ]


def require_trail_id(trail_id: str) -> None:
  if not is_trail_id(trail_id):
    raise InvalidRequest('invalid trail id')


def require_ordinal(value: int, name: str) -> None:
  if type(value) is not int or value < 0:
    raise InvalidRequest(f'{name} must be a non-negative integer')


def page_size(limit: int | None, *, default: int, maximum: int) -> int:
  if limit is None:
    return default
  if type(limit) is not int or not 1 <= limit <= maximum:
    raise InvalidRequest(f'limit must be between 1 and {maximum}')
  return limit


def row_bounds(after: int | None, limit: int | None) -> tuple[int, int]:
  if after is not None:
    require_ordinal(after, 'after')
  start = 0 if after is None else after + 1
  return start, start + page_size(limit, default=ROW_PAGE_SIZE, maximum=MAX_ROW_PAGE_SIZE)


def row_window(start: int, stop: int, extent: int) -> RowWindow:
  end = min(stop, extent)
  last = end - 1 if start < end else None
  return {'last': last, 'next': last if end < extent else None}


def list_cursor(key: tuple[str, str]) -> str:
  return base64.urlsafe_b64encode(canonical_json_bytes(key)).decode('ascii')


def decode_list_cursor(cursor: str) -> tuple[str, str]:
  try:
    value = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
  except ValueError as error:
    raise InvalidRequest('invalid trails cursor') from error
  if (
    not isinstance(value, list)
    or len(value) != 2
    or not isinstance(value[0], str)
    or not is_trail_id(value[1])
  ):
    raise InvalidRequest('invalid trails cursor')
  return value[0], value[1]


def message_types(types: Iterable[MessageType] | None) -> frozenset[MessageType] | None:
  if types is None:
    return None
  selected = frozenset(types)
  if not selected <= MESSAGE_TYPES:
    raise InvalidRequest('unknown message type')
  return selected


def prepare_append(
  trail_id: str, offset: int, records: list[str], tools: dict[str, list] | None
) -> tuple[list[StoredRow], dict[str, list]]:
  require_trail_id(trail_id)
  require_ordinal(offset, 'offset')
  if not isinstance(records, list):
    raise InvalidRequest('records must be an array')
  if tools is None:
    tools = {}
  elif not isinstance(tools, dict):
    raise InvalidRequest('tools must be an object')
  for digest, tool_list in tools.items():
    if tools_sha256(tool_list) != digest:
      raise InvalidRequest(f'tool list does not match digest {digest!r}')
  rows = [
    StoredRow(trail_id=trail_id, step=step, sha256=record_sha256(record), record=record)
    for step, record in enumerate(records, offset)
  ]
  return rows, tools


def appended(extent: int, count: int) -> Appended:
  return {'extent': extent, 'appended': count}


def duplicate_append(
  offset: int, extent: int, rows: list[StoredRow], stored_digests: Callable[[int], Iterable[str]]
) -> Appended:
  if (
    rows
    and offset + len(rows) == extent
    and all(
      sent['sha256'] == digest for sent, digest in zip(rows, stored_digests(offset), strict=True)
    )
  ):
    return {'extent': extent, 'appended': 0, 'duplicate': True}
  raise AppendConflict(offset, extent)


def check_rows(trail_id: str, extent: int, rows: Iterable[StoredRow]) -> Checked:
  count = 0
  ok = True

  def digests() -> Iterator[str]:
    nonlocal count, ok
    for row in rows:
      if (
        row['trail_id'] != trail_id
        or row['step'] != count
        or row['sha256'] != record_sha256(row['record'])
      ):
        ok = False
      count += 1
      yield row['sha256']

  digest = trail_sha256(digests())
  return {'trail_id': trail_id, 'extent': extent, 'digest': digest, 'ok': ok and extent == count}


def local_root(trails_root: Path | None = None) -> Path:
  """The local store's root under `trails_root`, by default the trails root this process resolves."""
  return (paths.trails_dir() if trails_root is None else trails_root) / 'store'


def resolve_config(store: credentials.Store) -> dict[str, Any]:
  if not store.available('trails'):
    return {'backend': 'local'}
  return store.get_json('trails')


type _StoreLocation = (
  tuple[Literal['local'], Path]
  | tuple[Literal['service'], str]
  | tuple[Literal['postgres'], str, str | None, str, str]
)


def _backend(config: dict[str, Any]) -> Literal['local', 'service', 'postgres']:
  backend = config.get('backend', 'service')
  if backend == 'local' or backend == 'service' or backend == 'postgres':
    return backend
  raise InvalidRequest(f'unknown trails backend {backend!r}; known: local, postgres, service')


def _store_location(config: dict[str, Any], local_root: Path) -> _StoreLocation:
  match _backend(config):
    case 'local':
      return 'local', local_root
    case 'service':
      base_url = config['base_url']
      wire.parse_service_base_url(base_url)
      return 'service', base_url
    case 'postgres':
      connection = config['connection']
      return (
        'postgres',
        connection['host'],
        connection.get('hostaddr'),
        str(connection.get('port', POSTGRES_DEFAULT_PORT)),
        connection['dbname'],
      )


def same_store(
  first: dict[str, Any],
  second: dict[str, Any],
  *,
  first_local_root: Path,
  second_local_root: Path,
) -> bool:
  """Compare configured locations without opening either store."""
  first_location = _store_location(first, first_local_root)
  second_location = _store_location(second, second_local_root)
  if first_location[0] == second_location[0] == 'local':
    first_path = first_local_root.resolve()
    second_path = second_local_root.resolve()
    if first_path == second_path:
      return True
    try:
      return first_path.samefile(second_path)
    except FileNotFoundError:
      return False
  return first_location == second_location


def describe_store(config: dict[str, Any], *, local_root: Path) -> str:
  match _store_location(config, local_root):
    case ('local', root):
      return f'the local store at {root}'
    case ('service', base_url):
      return f'service {base_url}'
    case ('postgres', host, hostaddr, port, dbname):
      suffix = '' if hostaddr is None else f' hostaddr {hostaddr}'
      return f'postgres {host}:{port}/{dbname}{suffix}'


def build_store(config: dict[str, Any]) -> TrailsStore:
  backend = _backend(config)
  if backend == 'local':
    from bro.trails.local import LocalStore

    if config.keys() != {'backend'}:
      raise InvalidRequest('local trails config takes no other members')
    return LocalStore(local_root())
  if backend == 'postgres':
    from bro.trails.server.postgres import PostgresStore

    return PostgresStore.from_config(config)
  if backend == 'service':
    from bro.trails.network import NetworkStore

    if config.keys() - {'backend'} != {'base_url', 'token'}:
      raise InvalidRequest('trails service config requires base_url and token')
    base_url, token = config['base_url'], config['token']
    if not all(isinstance(value, str) and value for value in (base_url, token)):
      raise InvalidRequest('trails service base_url and token must be non-empty strings')
    return NetworkStore(base_url, token)
  raise AssertionError(f'unhandled trails backend {backend!r}')


def selects_local_storage(store: credentials.Store) -> bool:
  return resolve_config(store).get('backend') == 'local'


def default_store() -> TrailsStore:
  return build_store(resolve_config(credentials.default_store()))


def configured_store() -> TrailsStore:
  """Open the store named by the required trails credential."""
  return build_store(credentials.get_json('trails'))
