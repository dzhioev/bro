"""The PostgreSQL trail store."""

import json
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import Any, Literal, LiteralString, Self, cast

import psycopg
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Json
from psycopg_pool import ConnectionPool, PoolTimeout

from bro.base import log
from bro.trails import importing
from bro.trails.derivations import (
  BUILD_CHUNK_BYTES,
  BUILD_CHUNK_ROWS,
  Derivation,
  IndexReport,
  ProjectionError,
  count_coverage,
  derivation_state,
  empty_report,
  register_revisions,
  should_build,
  stamp_state,
)
from bro.trails.model import (
  SCHEMA,
  BuildStamp,
  End,
  Fold,
  Header,
  Index,
  InvalidRequest,
  NoProjector,
  Record,
  Row,
  StartRequest,
  StoredHeader,
  StoredRow,
  ToolNotFound,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  TransientUnavailable,
  canonical_json_bytes,
  make_end,
  serve_header,
  timestamp,
  tools_sha256,
  validate_fold_index,
  validate_index,
  validate_row_entry,
  validate_search_stamp,
  validate_start,
  validate_stored_header,
)
from bro.trails.projectors import (
  MessageType,
  Projector,
  empty_fold,
  fold_summary,
  index_state,
  registry,
  stamp_index,
)
from bro.trails.search import Search, SearchPage, SearchQuery, Walk
from bro.trails.search_text import derive_entries, failure_active, search_by
from bro.trails.selectors import TimeRange, TrailSelectors
from bro.trails.server import postgres_search, reindexer
from bro.trails.server.postgres_schema import SCHEMA_DIRECTORY, apply_revisions, read_revisions
from bro.trails.store import (
  LIST_PAGE_SIZE,
  MAX_LIST_PAGE_SIZE,
  POSTGRES_DEFAULT_PORT,
  Appended,
  Checked,
  ExportSnapshot,
  ImportSealed,
  ImportStarted,
  IndexSnapshot,
  MessagePage,
  Reindexed,
  RowPage,
  Started,
  TrailExtent,
  TrailPage,
  TrailsStore,
  appended,
  check_rows,
  decode_list_cursor,
  duplicate_append,
  list_cursor,
  message_types,
  page_size,
  prepare_append,
  rebuild_stamp,
  require_ordinal,
  require_trail_id,
  row_bounds,
  row_window,
)

type WriteKind = Literal['recording', 'administration']
type DerivedParameters = tuple[str, int, *tuple[Any, ...]]

_STAMP_TABLE: dict[Derivation, sql.Identifier] = {
  'index': sql.Identifier('trail_index'),
  'search': sql.Identifier('search_stamps'),
}

DEFAULT_STORE_WORKERS = 8
_STATEMENT_TIMEOUT_MS = 20_000
_LOCK_TIMEOUT_MS = 10_000
_INDEX_TIMEOUT_SECONDS = 15
_BATCH_SIZE = 256
_DERIVED_DATA_ERRORS = (
  psycopg.DataError,
  psycopg.IntegrityError,
  psycopg.errors.ProgramLimitExceeded,
)
_TRANSIENT_STATES = frozenset(
  {
    '57P01',
    '57P02',
    '57P03',
    '25006',
    '40001',
    '40P01',
    '55P03',
    '57014',
  }
)

_HEADER_SELECT = sql.SQL("""
  SELECT t.id, t.record_format, t.record_version, t.record_id, t.forked_from, t.summoned_by,
    t.run, t.started_at, t.last_alive_at, t."end", t.extent, t.importing, i.by, i.through, i.summary,
    i.build::text AS build, i.failed, s.by AS search_by, s.through AS search_through,
    s.build::text AS search_build, s.failed AS search_failed,
    ARRAY(SELECT digest FROM trail_tools WHERE trail_id = t.id ORDER BY position) AS tools
  FROM trails AS t LEFT JOIN trail_index AS i ON i.trail_id = t.id
  LEFT JOIN search_stamps AS s ON s.trail_id = t.id
""")


_INVENTORY_SELECT = sql.SQL("""
  SELECT t.id, t.record_format, t.record_version, t.record_id, t.extent,
    i.by, i.through, i.build::text AS build, i.failed,
    s.by AS search_by, s.through AS search_through, s.build::text AS search_build,
    s.failed AS search_failed, {}
  FROM trails AS t LEFT JOIN trail_index AS i ON i.trail_id = t.id
  LEFT JOIN search_stamps AS s ON s.trail_id = t.id
  ORDER BY t.started_at DESC, t.id DESC
""")
_EARLIER_SEARCH_ENTRIES = sql.SQL("""
  s.through < t.extent AND EXISTS (
    SELECT 1 FROM search_entries AS e WHERE e.trail_id = t.id AND e.step >= s.through
  ) AS earlier_search_entries
""")


def _inventory_stamp(row: DictRow, derivation: Derivation) -> BuildStamp | None:
  prefix = '' if derivation == 'index' else 'search_'
  return None if row[prefix + 'by'] is None else _stamp(row, prefix)


class _IndexDeadline(TimeoutError):
  pass


def _remaining(deadline: float) -> float:
  remaining = deadline - monotonic()
  if remaining <= 0:
    raise _IndexDeadline('trail index deadline elapsed')
  return remaining


def _encode_json(value: object) -> str:
  text = json.dumps(value, ensure_ascii=False, allow_nan=False)
  text.encode('utf-8')
  return text


def _json(value: object) -> Json | None:
  return None if value is None else Json(value, dumps=_encode_json)


def _header_and_stamps(row: DictRow) -> tuple[StoredHeader, Index | None, BuildStamp | None]:
  header = validate_stored_header(
    {
      'id': row['id'],
      'schema': SCHEMA,
      'record': {
        'format': row['record_format'],
        'version': int(row['record_version']),
        'id': row['record_id'].decode('utf-8'),
      },
      **{
        name: row[name] for name in ('run', 'started_at', 'last_alive_at', 'end', 'extent', 'tools')
      },
      **{
        name: row[name]
        for name in ('forked_from', 'summoned_by', 'importing')
        if row[name] is not None
      },
    }
  )
  index = search = None
  if row['by'] is not None:
    index = validate_index(
      {**row['summary'], **_stamp(row, '')},
      extent=header['extent'],
      format=header['record']['format'],
    )
  if row['search_by'] is not None:
    search = validate_search_stamp(
      _stamp(row, 'search_'), extent=header['extent'], format=header['record']['format']
    )
  return header, index, search


def _stamp(row: DictRow, prefix: str) -> BuildStamp:
  stamp: BuildStamp = {
    'by': row[prefix + 'by'],
    'through': row[prefix + 'through'],
    'build': row[prefix + 'build'],
  }
  if (failure := row[prefix + 'failed']) is not None:
    stamp['failed'] = failure
  return stamp


def _stored_row(row: DictRow) -> StoredRow:
  return {
    'trail_id': row['trail_id'],
    'step': row['step'],
    'sha256': row['sha256'].hex(),
    'record': row['record'].decode('utf-8'),
  }


def _project_batch(
  projector: Projector,
  state: Fold,
  rows: Iterable[StoredRow],
) -> tuple[Fold, list[tuple[int, str]]]:
  entries = []
  for row in rows:
    step = row['step']
    try:
      state, entry = projector.fold(state, step, row['record'])
      entries.append((step, _encode_json(validate_row_entry(entry))))
    except Exception as error:
      raise ProjectionError(step, error) from error
  return state, entries


def _project_summary(projector: Projector, state: Fold, through: int) -> str:
  try:
    fold = validate_fold_index(
      stamp_index(projector, state, through), extent=through, format=projector.format
    )
    return _encode_json(fold_summary(fold))
  except Exception as error:
    raise ProjectionError(through - 1, error) from error


class _ProjectionWorkers:
  def __init__(self, workers: int) -> None:
    self._available = BoundedSemaphore(workers)

  def fold(
    self,
    projector: Projector,
    state: Fold,
    rows: tuple[StoredRow, ...],
    deadline: float,
  ) -> tuple[Fold, list[tuple[int, str]]]:
    _remaining(deadline)
    if not self._available.acquire(blocking=False):
      raise _IndexDeadline('trail index projector workers are busy')
    result: Future[tuple[Fold, list[tuple[int, str]]]] = Future()

    def project() -> None:
      with ExitStack() as cleanup:
        cleanup.callback(self._available.release)
        try:
          batch = _project_batch(projector, state, rows)
        except BaseException as error:
          result.set_exception(error)
          return
      result.set_result(batch)

    # A timed-out plug-in owns no database state and must not block process shutdown.
    try:
      Thread(target=project, name='trail-index-fold', daemon=True).start()
    except BaseException:
      self._available.release()
      raise
    try:
      return result.result(timeout=_remaining(deadline))
    except TimeoutError as error:
      raise _IndexDeadline('trail index deadline elapsed') from error


def _transient(error: psycopg.Error) -> bool:
  state = error.sqlstate
  if state is None:
    return isinstance(error, psycopg.OperationalError)
  return state.startswith(('08', '53')) or state in _TRANSIENT_STATES


@contextmanager
def _derived_write(step: int) -> Iterator[None]:
  try:
    yield
  except _DERIVED_DATA_ERRORS as error:
    raise ProjectionError(step, error) from error


def _configure(connection: Connection[DictRow]) -> None:
  connection.execute('SET search_path = public')
  connection.execute(
    "SELECT set_config('statement_timeout', %s, false), set_config('lock_timeout', %s, false)",
    (str(_STATEMENT_TIMEOUT_MS), str(_LOCK_TIMEOUT_MS)),
  )


def _check_connection(connection: Connection[DictRow]) -> None:
  connection.execute('SELECT 1')


def _login(connection: Mapping[str, str | int], iam_region: str | None) -> Callable[[], str]:
  if not all(
    isinstance(connection.get(name), str) and connection[name]
    for name in ('host', 'dbname', 'user')
  ):
    raise InvalidRequest('postgres connection requires host, dbname and user')
  if any(type(value) not in {str, int} for value in connection.values()):
    raise InvalidRequest('postgres connection keywords take text or integer values')
  if 'conninfo' in connection:
    raise InvalidRequest('invalid postgres connection keyword: conninfo')
  try:
    conninfo = make_conninfo(**cast(Mapping[str, Any], connection))
  except (psycopg.ProgrammingError, ValueError) as error:
    raise InvalidRequest('invalid postgres connection keywords') from error
  if iam_region is None:
    return lambda: conninfo
  if not isinstance(iam_region, str) or not iam_region:
    raise InvalidRequest('postgres iam_region must be non-empty text')
  if connection.get('sslmode') != 'verify-full' or 'password' in connection:
    raise InvalidRequest('postgres IAM requires sslmode verify-full and no password')
  host = str(connection['host'])
  try:
    port = int(connection.get('port', POSTGRES_DEFAULT_PORT))
  except ValueError as error:
    raise InvalidRequest('postgres IAM port must be a single port number') from error
  if host.startswith(('/', '@')) or ',' in host or not 1 <= port <= 65535:
    raise InvalidRequest('postgres IAM requires one TCP host and port')

  import boto3

  user = str(connection['user'])
  client = boto3.client('rds', region_name=iam_region)

  def authenticated() -> str:
    token = client.generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user)
    return make_conninfo(conninfo, password=token)

  return authenticated


class PostgresStore(TrailsStore):
  def __init__(
    self,
    connection: Mapping[str, str | int],
    *,
    iam_region: str | None = None,
    workers: int = DEFAULT_STORE_WORKERS,
    projector_for: Callable[[Record], Projector | None] = registry.get,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
  ):
    self._projector_for = projector_for
    self._reindexer = ExitStack()
    self._reindexer_started = False
    self._projection_workers = _ProjectionWorkers(workers)
    self._clock = clock
    self.workers = workers
    self._search_slots = BoundedSemaphore(max(1, workers // 2))
    self.lock_timeout_seconds = _LOCK_TIMEOUT_MS / 1000
    self._conninfo = _login(connection, iam_region)
    self._pool = ConnectionPool[Connection[DictRow]](
      self._conninfo,
      kwargs={'row_factory': dict_row, 'autocommit': True},
      min_size=workers,
      max_size=workers,
      timeout=self.lock_timeout_seconds,
      open=False,
      configure=_configure,
      check=_check_connection,
    )
    with ExitStack() as cleanup:
      cleanup.callback(self.close)
      try:
        self._pool.open(wait=True, timeout=self.lock_timeout_seconds)
      except PoolTimeout as error:
        raise TransientUnavailable('could not connect to postgres') from error
      with self._transaction(unbounded=True) as database:
        apply_revisions(database, read_revisions(SCHEMA_DIRECTORY))
        self._check_ready(database)
      cleanup.pop_all()

  @classmethod
  def from_config(cls, config: dict[str, Any]) -> Self:
    unknown = config.keys() - {'backend', 'connection', 'iam_region'}
    if unknown:
      raise InvalidRequest(f'unknown postgres config members: {", ".join(sorted(unknown))}')
    connection = config.get('connection')
    if not isinstance(connection, dict):
      raise InvalidRequest('postgres connection must be an object')
    if 'iam_region' in config and config['iam_region'] is None:
      raise InvalidRequest('postgres iam_region must be non-empty text')
    return cls(connection, iam_region=config.get('iam_region'))

  def start_reindexer(self) -> None:
    if self._reindexer_started:
      raise RuntimeError('the trails reindexer is already started')
    self._reindexer.enter_context(
      reindexer.running(lambda: self._connection(timeout=None, dedicated=True), self._scan_reindex)
    )
    self._reindexer_started = True

  def close(self) -> None:
    with ExitStack() as cleanup:
      cleanup.callback(self._pool.close)
      self._reindexer.close()

  @contextmanager
  def _transaction(
    self,
    *,
    read: bool = False,
    unbounded: bool = False,
    dedicated: bool = False,
    write: WriteKind | None = None,
    deadline: float | None = None,
    connection: Connection[DictRow] | None = None,
  ) -> Iterator[Connection[DictRow]]:
    timeout = None if deadline is None else min(_remaining(deadline), self.lock_timeout_seconds)
    try:
      context = (
        self._connection(timeout=timeout, dedicated=dedicated)
        if connection is None
        else nullcontext(connection)
      )
      with context as database:
        try:
          with database.transaction():
            database.execute(
              'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'
              if read
              else 'SET TRANSACTION ISOLATION LEVEL READ COMMITTED'
            )
            if unbounded:
              database.execute('SET LOCAL statement_timeout = 0')
            if deadline is not None:
              self._bound_index(database, deadline, lock=True)
            if write is not None:
              self._admit_write(database, write)
            yield database
        except psycopg.Error as error:
          if connection is None and _transient(error):
            database.close()
          raise
    except PoolTimeout as error:
      raise TransientUnavailable('could not acquire a postgres connection') from error
    except psycopg.Error as error:
      if not _transient(error):
        raise
      raise TransientUnavailable('postgres is temporarily unavailable') from error

  @contextmanager
  def _connection(self, *, timeout: float | None, dedicated: bool) -> Iterator[Connection[DictRow]]:
    if dedicated:
      with Connection[DictRow].connect(
        self._conninfo(), row_factory=dict_row, autocommit=True
      ) as database:
        _configure(database)
        yield database
    else:
      with self._pool.connection(timeout=timeout) as database:
        yield database

  def _check_ready(self, database: Connection[DictRow]) -> None:
    pass

  def _admit_write(self, database: Connection[DictRow], write: WriteKind) -> None:
    pass

  @staticmethod
  def _bound_index(database: Connection[DictRow], deadline: float, *, lock: bool = False) -> None:
    milliseconds = max(1, int(_remaining(deadline) * 1000))
    database.execute("SELECT set_config('statement_timeout', %s, true)", (str(milliseconds),))
    if lock:
      database.execute(
        "SELECT set_config('lock_timeout', %s, true)", (str(min(milliseconds, _LOCK_TIMEOUT_MS)),)
      )

  @staticmethod
  def _lock(database: Connection[DictRow], trail_id: str) -> None:
    require_trail_id(trail_id)
    if (
      database.execute('SELECT id FROM trails WHERE id = %s FOR UPDATE', (trail_id,)).fetchone()
      is None
    ):
      raise TrailNotFound(trail_id)

  @staticmethod
  def _header(
    database: Connection[DictRow], trail_id: str
  ) -> tuple[StoredHeader, Index | None, BuildStamp | None]:
    require_trail_id(trail_id)
    row = database.execute(_HEADER_SELECT + sql.SQL('WHERE t.id = %s'), (trail_id,)).fetchone()
    if row is None:
      raise TrailNotFound(trail_id)
    return _header_and_stamps(row)

  def _insert(self, database: Connection[DictRow], header: StoredHeader) -> bool:
    record = header['record']
    fork = header.get('forked_from')
    run = header['run']
    result = database.execute(
      """
      INSERT INTO trails (id, record_format, record_version, record_id, forked_from_id,
        forked_from, summoned_by, harness, bro, run, started_at, last_alive_at, "end", extent, importing)
      VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
      ON CONFLICT (id) DO NOTHING RETURNING id
    """,
      (
        header['id'],
        record['format'],
        record['version'],
        record['id'].encode('utf-8'),
        None if fork is None else fork['trail_id'],
        _json(fork),
        _json(header.get('summoned_by')),
        run['harness'].encode('utf-8'),
        run['bro'].encode('utf-8') if 'bro' in run else None,
        _json(run),
        header['started_at'],
        header['last_alive_at'],
        _json(header['end']),
        header['extent'],
        _json(header.get('importing')),
      ),
    )
    if result.fetchone() is None:
      return False
    projector = self._projector_for(record)
    if projector is not None:
      for derivation in _STAMP_TABLE:
        self._start_build(database, header['id'], derivation, projector, replace=False)
    return True

  def _new_header(self, request: StartRequest) -> StoredHeader:
    now = timestamp(self._clock())
    return {
      **request,
      'schema': SCHEMA,
      'started_at': now,
      'last_alive_at': now,
      'end': None,
      'extent': 0,
      'tools': [],
    }

  def start_trail(self, request: StartRequest) -> Started:
    header = self._new_header(validate_start(request))
    trail_id = header['id']
    with self._transaction(write='recording') as database:
      if self._insert(database, header):
        return self._started(header, created=True)
      try:
        stored, _, _ = self._header(database, trail_id)
      except TrailNotFound as error:
        raise TransientUnavailable('trail was deleted during start') from error
      if 'importing' in stored or not importing.same_declaration(stored, header):
        raise TrailCollision(trail_id)
      return self._started(stored, created=False)

  @staticmethod
  def _started(header: StoredHeader, *, created: bool) -> Started:
    return {
      'id': header['id'],
      'started_at': header['started_at'],
      'extent': header['extent'],
      'created': created,
    }

  @staticmethod
  def _rows(
    database: Connection[DictRow],
    trail_id: str,
    start: int,
    stop: int,
  ) -> Generator[StoredRow, None, None]:
    with database.cursor('trail_rows') as cursor:
      cursor.execute(
        """
        SELECT trail_id, step, sha256, record FROM rows
        WHERE trail_id = %s AND step >= %s AND step < %s ORDER BY step
      """,
        (trail_id, start, stop),
      )
      for offset in range(start, stop, _BATCH_SIZE):
        batch = cursor.fetchmany(min(_BATCH_SIZE, stop - offset))
        if len(batch) != min(_BATCH_SIZE, stop - offset):
          raise ValueError(f'row count does not match extent for {trail_id}')
        for step, row in enumerate(batch, offset):
          if row['step'] != step:
            raise ValueError(f'invalid row position for {trail_id}/{step}')
          yield _stored_row(row)

  def append_records(
    self,
    trail_id: str,
    offset: int,
    records: list[str],
    *,
    tools: dict[str, list] | None = None,
  ) -> Appended:
    return self._append(trail_id, offset, records, tools, importing_rows=False)

  def import_rows(
    self,
    trail_id: str,
    offset: int,
    records: list[str],
    *,
    tools: dict[str, list] | None = None,
  ) -> Appended:
    return self._append(trail_id, offset, records, tools, importing_rows=True)

  def _append(
    self,
    trail_id: str,
    offset: int,
    records: list[str],
    tools: dict[str, list] | None,
    *,
    importing_rows: bool,
  ) -> Appended:
    rows, tool_lists = prepare_append(trail_id, offset, records, tools)
    with self._transaction(write='administration' if importing_rows else 'recording') as database:
      self._lock(database, trail_id)
      header, index, search = self._header(database, trail_id)
      return self._append_locked(
        database, header, index, search, offset, rows, tool_lists, importing_rows=importing_rows
      )

  def _append_locked(
    self,
    database: Connection[DictRow],
    header: StoredHeader,
    index: Index | None,
    search: BuildStamp | None,
    offset: int,
    rows: list[StoredRow],
    tool_lists: dict[str, list],
    *,
    importing_rows: bool = False,
  ) -> Appended:
    trail_id = header['id']
    extent = header['extent']

    def stored_digests(start: int) -> Iterator[str]:
      return (
        row['sha256'].hex()
        for row in database.execute(
          'SELECT sha256 FROM rows WHERE trail_id = %s AND step >= %s ORDER BY step',
          (trail_id, start),
        )
      )

    if importing_rows:
      duplicate = importing.import_append(header, offset, rows, stored_digests)
      if duplicate is not None:
        return duplicate
    elif 'importing' in header:
      raise TrailCollision(trail_id)
    elif offset != extent:
      return duplicate_append(offset, extent, rows, stored_digests)

    with database.cursor() as cursor:
      cursor.executemany(
        'INSERT INTO rows (trail_id, step, sha256, record) VALUES (%s, %s, %s, %s)',
        (
          (trail_id, row['step'], bytes.fromhex(row['sha256']), row['record'].encode('utf-8'))
          for row in rows
        ),
      )
    for digest in sorted(tool_lists):
      database.execute(
        'INSERT INTO tools (digest, list) VALUES (%s, %s) ON CONFLICT DO NOTHING',
        (digest, canonical_json_bytes(tool_lists[digest]).decode('utf-8')),
      )
    attached = set(header['tools'])
    for position, digest in enumerate(
      (key for key in tool_lists if key not in attached), len(attached)
    ):
      database.execute(
        'INSERT INTO trail_tools (trail_id, position, digest) VALUES (%s, %s, %s)',
        (trail_id, position, digest),
      )
    new_extent = extent + len(rows)
    if rows:
      now = header['last_alive_at'] if importing_rows else timestamp(self._clock())
      database.execute(
        'UPDATE trails SET extent = %s, last_alive_at = %s WHERE id = %s',
        (new_extent, now, trail_id),
      )
      projector = self._projector_for(header['record'])
      indexed = self._advance_on_append(database, header, projector, 'index', index, search, rows)
      searched = self._advance_on_append(database, header, projector, 'search', index, search, rows)
      if not indexed or not searched:
        database.execute('SELECT pg_notify(%s, %s)', (reindexer.REINDEX_CHANNEL, trail_id))
    return appended(new_extent, len(rows))

  def _advance_on_append(
    self,
    database: Connection[DictRow],
    header: StoredHeader,
    projector: Projector | None,
    derivation: Derivation,
    index: Index | None,
    search: BuildStamp | None,
    rows: list[StoredRow],
  ) -> bool:
    stamp = index if derivation == 'index' else search
    if (
      projector is None
      or stamp is None
      or 'failed' in stamp
      or derivation_state(header, projector, derivation, index, search) != 'current'
    ):
      return False
    try:
      with database.transaction():
        self._advance(database, header['id'], projector, derivation, index, rows, rebuilding=False)
    except (ProjectionError, psycopg.Error):
      log.exception('could not advance trail %s for %s', derivation, header['id'])
      return False
    return True

  @staticmethod
  def _start_build(
    database: Connection[DictRow],
    trail_id: str,
    derivation: Derivation,
    projector: Projector,
    *,
    replace: bool,
  ) -> str:
    if replace:
      database.execute(
        sql.SQL('DELETE FROM {} WHERE trail_id = %s').format(_STAMP_TABLE[derivation]),
        (trail_id,),
      )
    if derivation == 'index':
      result = database.execute(
        'INSERT INTO trail_index (trail_id, by, through, summary) VALUES (%s, %s, 0, %s) RETURNING build::text AS build',
        (trail_id, projector.by, _json(empty_fold())),
      )
    else:
      result = database.execute(
        'INSERT INTO search_stamps (trail_id, by, through) VALUES (%s, %s, 0) RETURNING build::text AS build',
        (trail_id, search_by(projector)),
      )
    row = result.fetchone()
    assert row is not None
    return row['build']

  def _advance(
    self,
    database: Connection[DictRow],
    trail_id: str,
    projector: Projector,
    derivation: Derivation,
    index: Index | None,
    rows: Iterable[StoredRow],
    *,
    rebuilding: bool,
    deadline: float | None = None,
  ) -> None:
    batch = tuple(rows)
    start, stop = batch[0]['step'], batch[-1]['step'] + 1
    if derivation == 'index':
      assert index is not None
      previous = fold_summary(index)
      if deadline is None:
        state, entries = _project_batch(projector, previous, batch)
      else:
        state, entries = self._projection_workers.fold(projector, previous, batch, deadline)
        self._bound_index(database, deadline)
      summary = _project_summary(projector, state, stop)
      self._insert_derived(
        database,
        'INSERT INTO row_index (trail_id, step, entry) VALUES (%s, %s, %s::json)',
        [(trail_id, step, entry) for step, entry in entries],
        rebuilding=rebuilding,
        deadline=deadline,
      )
      if deadline is not None:
        self._bound_index(database, deadline)
      with _derived_write(stop - 1):
        database.execute(
          'UPDATE trail_index SET through = %s, summary = %s::json, failed = NULL WHERE trail_id = %s',
          (stop, summary, trail_id),
        )
    else:
      if rebuilding:
        database.execute(
          'DELETE FROM search_entries WHERE trail_id = %s AND step >= %s AND step < %s',
          (trail_id, start, stop),
        )
      self._insert_derived(
        database,
        """
        INSERT INTO search_entries (trail_id, step, position, type, tool_name, call_id, event, ts, text)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        list(self._search_parameters(projector, batch)),
        rebuilding=rebuilding,
        deadline=deadline,
      )
      with _derived_write(stop - 1):
        database.execute(
          """
          UPDATE search_stamps SET through = %s,
            failed = CASE WHEN (failed ->> 'step')::integer < %s THEN NULL ELSE failed END
          WHERE trail_id = %s
          """,
          (stop, stop, trail_id),
        )
    if deadline is not None:
      _remaining(deadline)

  @staticmethod
  def _search_parameters(
    projector: Projector, rows: Iterable[StoredRow]
  ) -> Iterator[DerivedParameters]:
    for row in rows:
      step = row['step']
      try:
        for entry in derive_entries(row['trail_id'], step, projector.messages(step, row['record'])):
          text = entry['text']
          text.encode('utf-8')
          yield (
            entry['trail_id'],
            step,
            entry['position'],
            entry['type'],
            *(
              value.encode('utf-8') if (value := entry.get(key)) is not None else None
              for key in ('tool_name', 'call_id', 'event')
            ),
            entry.get('ts'),
            text,
          )
      except Exception as error:
        raise ProjectionError(step, error) from error

  @staticmethod
  def _insert_derived(
    database: Connection[DictRow],
    statement: LiteralString,
    values: list[DerivedParameters],
    *,
    rebuilding: bool,
    deadline: float | None,
  ) -> None:
    try:
      with database.transaction() if rebuilding else nullcontext(), database.cursor() as cursor:
        cursor.executemany(statement, values)
    except _DERIVED_DATA_ERRORS:
      if rebuilding:
        # The pipeline error does not identify its parameters. Diagnose inside the chunk savepoint.
        for parameters in values:
          if deadline is not None:
            PostgresStore._bound_index(database, deadline)
          with _derived_write(parameters[1]):
            database.execute(statement, parameters)
      raise

  def end_trail(self, trail_id: str, reason: str, detail: str | None = None) -> None:
    with self._transaction(write='recording') as database:
      self._lock(database, trail_id)
      now = timestamp(self._clock())
      self._update_liveness(database, trail_id, now, end=make_end(now, reason, detail))

  def keepalive(self, trail_id: str) -> None:
    with self._transaction(write='recording') as database:
      self._lock(database, trail_id)
      self._update_liveness(database, trail_id, timestamp(self._clock()))

  @staticmethod
  def _update_liveness(
    database: Connection[DictRow], trail_id: str, now: str, *, end: End | None = None
  ) -> None:
    if end is None:
      database.execute('UPDATE trails SET last_alive_at = %s WHERE id = %s', (now, trail_id))
    else:
      database.execute(
        'UPDATE trails SET "end" = %s, last_alive_at = %s WHERE id = %s',
        (_json(end), now, trail_id),
      )

  @staticmethod
  def _chunk_rows(
    database: Connection[DictRow], trail_id: str, start: int, extent: int
  ) -> list[StoredRow]:
    stop = min(extent, start + BUILD_CHUNK_ROWS)
    batch = database.execute(
      """
      WITH sizes AS (
        SELECT step, sum(octet_length(record)) OVER (ORDER BY step) AS bytes
        FROM rows WHERE trail_id = %s AND step >= %s AND step < %s
      )
      SELECT r.trail_id, r.step, r.sha256, r.record
      FROM sizes JOIN rows AS r USING (step)
      WHERE r.trail_id = %s AND (sizes.step = %s OR sizes.bytes <= %s)
      ORDER BY r.step
      """,
      (trail_id, start, stop, trail_id, start, BUILD_CHUNK_BYTES),
    ).fetchall()
    if not batch:
      raise ValueError(f'row count does not match extent for {trail_id}')
    for step, row in enumerate(batch, start):
      if row['step'] != step:
        raise ValueError(f'invalid row position for {trail_id}/{step}')
    return [_stored_row(row) for row in batch]

  def _prepare_build(
    self,
    trail_id: str,
    derivation: Derivation,
    *,
    force: bool,
    deadline: float | None,
    connection: Connection[DictRow] | None,
  ) -> str | None:
    with self._transaction(
      write='administration', deadline=deadline, connection=connection
    ) as database:
      self._lock(database, trail_id)
      if deadline is not None:
        self._bound_index(database, deadline)
      header, index, search = self._header(database, trail_id)
      record = header['record']
      projector = self._projector_for(record)
      if projector is None:
        if force and index is None and search is None:
          raise NoProjector(record['format'], record['version'])
        return None
      state = derivation_state(header, projector, derivation, index, search)
      if state == 'newer':
        return None
      stamp = index if derivation == 'index' else search
      if force or state in ('older', 'absent'):
        return self._start_build(
          database, trail_id, derivation, projector, replace=stamp is not None
        )
      assert stamp is not None
      return stamp['build'] if should_build(state, stamp) else None

  def _build_chunk(
    self,
    trail_id: str,
    derivation: Derivation,
    build: str,
    deadline: float | None,
    connection: Connection[DictRow] | None,
  ) -> tuple[int, bool] | None:
    with self._transaction(
      write='administration', deadline=deadline, connection=connection
    ) as database:
      self._lock(database, trail_id)
      if deadline is not None:
        self._bound_index(database, deadline)
      header, index, search = self._header(database, trail_id)
      stamp = index if derivation == 'index' else search
      if stamp is None or stamp['build'] != build:
        return None
      projector = self._projector_for(header['record'])
      state = derivation_state(header, projector, derivation, index, search)
      if projector is None or failure_active(stamp):
        return None
      if state == 'current':
        return 0, True
      if state != 'behind':
        return None
      start = stamp['through']
      rows = self._chunk_rows(database, trail_id, start, header['extent'])
      try:
        with database.transaction():
          self._advance(
            database,
            trail_id,
            projector,
            derivation,
            index,
            rows,
            rebuilding=True,
            deadline=deadline,
          )
      except ProjectionError as error:
        self._fail_build(database, trail_id, derivation, error)
        return None
      return len(rows), rows[-1]['step'] + 1 == header['extent']

  @staticmethod
  def _fail_build(
    database: Connection[DictRow],
    trail_id: str,
    derivation: Derivation,
    error: ProjectionError,
  ) -> None:
    database.execute(
      sql.SQL('UPDATE {} SET failed = %s WHERE trail_id = %s').format(_STAMP_TABLE[derivation]),
      (_json(error.failure()), trail_id),
    )

  def _build(
    self,
    trail_id: str,
    derivation: Derivation,
    *,
    force: bool = False,
    deadline: float | None = None,
    session: reindexer.ReindexSession | None = None,
  ) -> bool:
    connection = None if session is None else session.database
    build = self._prepare_build(
      trail_id, derivation, force=force, deadline=deadline, connection=connection
    )
    if build is None:
      return False
    while session is None or session.scanning():
      chunk = self._build_chunk(trail_id, derivation, build, deadline, connection)
      if chunk is None:
        return False
      rows, current = chunk
      if session is not None:
        session.rows_processed += rows
      if current:
        return True
    return False

  def _refresh_index(self, trail_id: str, deadline: float) -> None:
    self._build(trail_id, 'index', deadline=deadline)

  @contextmanager
  def _read(
    self, trail_id: str
  ) -> Iterator[tuple[Connection[DictRow], StoredHeader, Index | None, BuildStamp | None]]:
    deadline = monotonic() + _INDEX_TIMEOUT_SECONDS
    attempted = False
    while True:
      with self._transaction(read=True) as database:
        header, stamp, search = self._header(database, trail_id)
        projector = self._projector_for(header['record'])
        state = index_state(stamp, header['extent'], projector)
        if (
          projector is None
          or attempted
          or state in ('current', 'newer')
          or (state == 'behind' and stamp is not None and failure_active(stamp))
        ):
          yield database, header, stamp, search
          return
      try:
        self._refresh_index(trail_id, deadline)
      except (_IndexDeadline, TransientUnavailable):
        log.exception('could not bring trail index current for %s', trail_id)
      attempted = True

  def get_trail(self, trail_id: str) -> Header:
    with self._read(trail_id) as (_, header, stamp, search):
      return serve_header(header, stamp, search, now=self._clock())

  @staticmethod
  def _page(database: Connection[DictRow], header: StoredHeader, start: int, stop: int) -> RowPage:
    extent = header['extent']
    end = min(stop, extent)
    rows: list[Row] = []
    if start < end:
      result = database.execute(
        """
        SELECT r.trail_id, r.step, r.sha256, r.record, i.entry FROM rows AS r LEFT JOIN row_index AS i USING (trail_id, step)
        WHERE r.trail_id = %s AND r.step >= %s AND r.step < %s ORDER BY r.step
      """,
        (header['id'], start, end),
      )
      for step, row in enumerate(result, start):
        if row['step'] != step:
          raise ValueError(f'invalid row position for {header["id"]}/{step}')
        rows.append({**_stored_row(row), 'index': row['entry']})
      if len(rows) != end - start:
        raise ValueError(f'row count does not match extent for {header["id"]}')
    return {'rows': rows, **row_window(start, stop, extent)}

  def get_rows(
    self, trail_id: str, *, after: int | None = None, limit: int | None = None
  ) -> RowPage:
    start, stop = row_bounds(after, limit)
    with self._read(trail_id) as (database, header, _, _):
      return self._page(database, header, start, stop)

  def get_row(self, trail_id: str, step: int) -> Row:
    require_ordinal(step, 'step')
    with self._read(trail_id) as (database, header, _, _):
      page = self._page(database, header, step, step + 1)
      if not page['rows']:
        raise TrailNotFound(f'{trail_id}/{step}')
      return page['rows'][0]

  def get_messages(
    self,
    trail_id: str,
    *,
    types: Iterable[MessageType] | None = None,
    after: int | None = None,
    limit: int | None = None,
  ) -> MessagePage:
    start, stop = row_bounds(after, limit)
    selected = message_types(types)
    require_trail_id(trail_id)
    with self._transaction(read=True) as database:
      trail = database.execute(
        'SELECT record_format, record_version, record_id, extent FROM trails WHERE id = %s',
        (trail_id,),
      ).fetchone()
      if trail is None:
        raise TrailNotFound(trail_id)
      record: Record = {
        'format': trail['record_format'],
        'version': int(trail['record_version']),
        'id': trail['record_id'].decode('utf-8'),
      }
      projector = self._projector_for(record)
      if projector is None:
        raise NoProjector(record['format'], record['version'])
      extent = trail['extent']
      with closing(self._rows(database, trail_id, start, min(stop, extent))) as rows:
        messages = [
          event
          for row in rows
          for event in projector.messages(row['step'], row['record'])
          if selected is None or event['type'] in selected
        ]
      return {'messages': messages, **row_window(start, stop, extent)}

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
  ) -> TrailPage:
    size = page_size(limit, default=LIST_PAGE_SIZE, maximum=MAX_LIST_PAGE_SIZE)
    selectors = TrailSelectors.parse(harness=harness, bro=bro, provider=provider, model=model)
    time_range = TimeRange.parse(start, end)
    if forked_from is not None:
      require_trail_id(forked_from)
    filters: list[sql.SQL | sql.Composed] = []
    parameters: list[str | list[bytes]] = []
    for column, selector in (('harness', selectors.harness), ('bro', selectors.bro)):
      if selector is not None and (names := selector.literals) is not None:
        filters.append(sql.SQL('sha256(t.{}) = ANY(%s)').format(sql.Identifier(column)))
        parameters.append([sha256(name.encode('utf-8')).digest() for name in names])
    for condition, value in (
      (sql.SQL('t.forked_from_id = %s'), forked_from),
      (sql.SQL('t.started_at < %s'), time_range.end),
    ):
      if value is not None:
        filters.append(condition)
        parameters.append(value)
    if cursor is not None:
      filters.append(sql.SQL('(t.started_at, t.id) < (%s, %s)'))
      parameters.extend(decode_list_cursor(cursor))
    query: sql.SQL | sql.Composed = _HEADER_SELECT
    if filters:
      query += sql.SQL(' WHERE ') + sql.SQL(' AND ').join(filters)
    query += sql.SQL(' ORDER BY t.started_at DESC, t.id DESC')
    now = self._clock()
    matches: list[Header] = []
    with self._transaction(read=True) as database, database.cursor('trail_list') as candidates:
      candidates.itersize = LIST_PAGE_SIZE
      candidates.execute(query, parameters)
      for row in candidates:
        if not selectors.matches(row['run']):
          continue
        header = serve_header(*_header_and_stamps(row), now=now)
        effective_end = header['end']
        if time_range.overlaps(
          header['started_at'], None if effective_end is None else effective_end['at']
        ):
          if len(matches) == size:
            last = matches[-1]
            return {'trails': matches, 'next': list_cursor((last['started_at'], last['id']))}
          matches.append(header)
    return {'trails': matches, 'next': None}

  @contextmanager
  def _search_worker(self) -> Iterator[None]:
    if not self._search_slots.acquire(blocking=False):
      raise TransientUnavailable('all postgres search workers are busy')
    try:
      yield
    finally:
      self._search_slots.release()

  def search(
    self, query: SearchQuery, cursor: str | None = None, limit: int | None = None
  ) -> SearchPage:
    walk = Walk(Search(query), cursor, limit)
    try:
      with (
        self._search_worker(),
        self._connection(timeout=self.lock_timeout_seconds, dedicated=False) as database,
      ):
        return postgres_search.search(
          database, walk, self._projector_for, timeout_ms=_STATEMENT_TIMEOUT_MS
        )
    except PoolTimeout as error:
      raise TransientUnavailable('could not acquire a postgres connection') from error
    except psycopg.Error as error:
      if not _transient(error):
        raise
      raise TransientUnavailable('postgres is temporarily unavailable') from error

  def get_tool(self, digest: str) -> list:
    importing.require_digest(digest)
    with self._transaction(read=True) as database:
      row = database.execute('SELECT list FROM tools WHERE digest = %s', (digest,)).fetchone()
      if row is None:
        raise ToolNotFound(digest)
      tools = json.loads(row['list'])
      if not isinstance(tools, list) or tools_sha256(tools) != digest:
        raise ValueError(f'invalid tool list for {digest}')
      return tools

  @contextmanager
  def index_snapshot(self, trail_id: str) -> Iterator[IndexSnapshot]:
    with self._read(trail_id) as (database, header, stamp, search):
      served = serve_header(header, stamp, search, now=self._clock())
      if stamp is None or stamp['through'] == 0:
        yield served, iter(())
        return
      with database.cursor('trail_index_entries') as cursor:
        cursor.execute(
          'SELECT step, entry FROM row_index WHERE trail_id = %s AND step < %s ORDER BY step',
          (trail_id, stamp['through']),
        )
        yield served, ((row['step'], row['entry']) for row in cursor)

  @contextmanager
  def export_snapshot(self, trail_id: str) -> Iterator[ExportSnapshot]:
    with self._transaction(read=True) as database:
      header, _, _ = self._header(database, trail_id)
      with closing(self._rows(database, trail_id, 0, header['extent'])) as rows:
        yield header, rows

  def begin_import(self, header: StoredHeader, *, replace: bool = False) -> ImportStarted:
    source = importing.begin_header(header)
    trail_id = source['id']
    parent = importing.import_parent(source)
    with self._transaction(write='administration', unbounded=True) as database:
      if (
        parent is not None
        and database.execute(
          'SELECT id FROM trails WHERE id = %s FOR KEY SHARE',
          (parent,),
        ).fetchone()
        is None
      ):
        raise InvalidRequest(f'import parent is not stored: {parent}')
      created = self._insert(database, source)
      self._lock(database, trail_id)
      stored, _, _ = self._header(database, trail_id)
      if not created and replace:
        incoming_extent = header['extent']
        if stored['extent'] > incoming_extent:
          raise InvalidRequest(
            f'cannot replace trail {trail_id}: store holds {stored["extent"]} rows, '
            f'incoming header counts {incoming_extent}'
          )
        database.execute('DELETE FROM trails WHERE id = %s', (trail_id,))
        if not self._insert(database, source):
          raise RuntimeError(f'cannot recreate locked trail {trail_id}')
        return importing.begin_answer(source, check_rows(trail_id, 0, ()), created=True)
      importing.require_same_import(stored, source)
      return importing.begin_answer(stored, self._checked(database, trail_id)[0], created=created)

  def seal_import(self, trail_id: str, digest: str) -> ImportSealed:
    importing.require_digest(digest)
    with self._transaction(write='administration', unbounded=True) as database:
      self._lock(database, trail_id)
      header, _, _ = self._header(database, trail_id)
      sealed = importing.seal_header(header, digest, self._checked(database, trail_id)[0])
      if sealed is not None:
        database.execute(
          'UPDATE trails SET "end" = %s, importing = NULL WHERE id = %s',
          (_json(sealed['end']), trail_id),
        )
        database.execute('DELETE FROM trail_tools WHERE trail_id = %s', (trail_id,))
        with database.cursor() as cursor:
          cursor.executemany(
            'INSERT INTO trail_tools (trail_id, position, digest) VALUES (%s, %s, %s)',
            ((trail_id, position, key) for position, key in enumerate(sealed['tools'])),
          )
      return importing.seal_answer(header, duplicate=sealed is None)

  def delete_trail(self, trail_id: str) -> TrailExtent:
    with self._transaction(write='administration', unbounded=True) as database:
      self._lock(database, trail_id)
      return self._delete_locked(database, trail_id)

  def _delete_locked(self, database: Connection[DictRow], trail_id: str) -> TrailExtent:
    forks = database.execute(
      'SELECT id FROM trails WHERE forked_from_id = %s ORDER BY id', (trail_id,)
    )
    children = [child['id'] for child in forks]
    if children:
      raise TrailHasForks(trail_id, children)
    deleted = database.execute(
      'DELETE FROM trails WHERE id = %s RETURNING extent', (trail_id,)
    ).fetchone()
    assert deleted is not None
    return {'trail_id': trail_id, 'extent': deleted['extent']}

  def _inventory_projector(self, row: DictRow) -> Projector | None:
    record: Record = {
      'format': row['record_format'],
      'version': int(row['record_version']),
      'id': row['record_id'].decode('utf-8'),
    }
    return self._projector_for(record)

  def _scan_reindex(self, session: reindexer.ReindexSession) -> None:
    query = _INVENTORY_SELECT.format(sql.SQL('false AS earlier_search_entries'))
    candidates = session.database.execute(query).fetchall()
    for row in candidates:
      if not session.scanning():
        return
      projector = self._inventory_projector(row)
      if projector is None:
        continue
      trail_id = row['id']
      attempted = rebuilt = False
      for derivation in _STAMP_TABLE:
        if not session.scanning():
          break
        stamp = _inventory_stamp(row, derivation)
        state = stamp_state(derivation, stamp, trail_id, row['extent'], projector)
        if not should_build(state, stamp):
          continue
        attempted = True
        try:
          current = self._build(trail_id, derivation, session=session)
        except TrailNotFound:
          break
        except TransientUnavailable:
          if session.database.closed:
            raise
          log.exception('could not rebuild trail %s for %s', derivation, trail_id)
        else:
          rebuilt |= current
      if attempted:
        session.record(trail_id, rebuilt=rebuilt)

  def index_report(self) -> IndexReport:
    report = empty_report()
    query = _INVENTORY_SELECT.format(_EARLIER_SEARCH_ENTRIES)
    with self._transaction(read=True) as database:
      for row in database.execute(query):
        projector = self._inventory_projector(row)
        if projector is not None:
          register_revisions(report, projector)
        for derivation in _STAMP_TABLE:
          stamp = _inventory_stamp(row, derivation)
          state = stamp_state(derivation, stamp, row['id'], row['extent'], projector)
          counts = report['index'] if derivation == 'index' else report['search']
          count_coverage(
            counts,
            state,
            stamp,
            row['extent'],
            earlier_entries=derivation == 'search' and row['earlier_search_entries'] is True,
          )
      report['reindexer'] = reindexer.progress(database)
    return report

  def reindex(self, trail_id: str) -> Reindexed:
    for derivation in _STAMP_TABLE:
      try:
        self._build(trail_id, derivation, force=True)
      except TransientUnavailable:
        log.exception('could not rebuild trail %s for %s', derivation, trail_id)
    with self._transaction(read=True) as database:
      header, index, search = self._header(database, trail_id)
      projector = self._projector_for(header['record'])
      index_status = derivation_state(header, projector, 'index', index, search)
      search_status = derivation_state(header, projector, 'search', index, search)
      return {
        'trail_id': trail_id,
        'index': rebuild_stamp(index, state=index_status),
        'search': rebuild_stamp(search, state=search_status),
      }

  @staticmethod
  def _checked(database: Connection[DictRow], trail_id: str | None) -> list[Checked]:
    query: sql.SQL | sql.Composed = sql.SQL("""
      SELECT t.id AS trail_id, t.extent,
        encode(sha256(COALESCE(string_agg(r.sha256, ''::bytea ORDER BY r.step), ''::bytea)), 'hex') AS digest,
        count(r.step) = t.extent AND
          COALESCE(min(r.step) = 0 AND max(r.step) = t.extent - 1 AND bool_and(r.sha256 = sha256(r.record)), true) AS ok
      FROM trails t LEFT JOIN rows r ON t.id = r.trail_id
    """)
    parameters = ()
    if trail_id is not None:
      require_trail_id(trail_id)
      query += sql.SQL(' WHERE t.id = %s')
      parameters = (trail_id,)
    query += sql.SQL(' GROUP BY t.id ORDER BY t.id')
    checked = [cast(Checked, row) for row in database.execute(query, parameters)]
    if trail_id is not None and not checked:
      raise TrailNotFound(trail_id)
    return checked

  def check(self, trail_id: str | None = None) -> list[Checked]:
    with self._transaction(write='administration', unbounded=True) as database:
      return self._checked(database, trail_id)
