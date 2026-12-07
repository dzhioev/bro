"""The PostgreSQL trail store."""

import json
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from itertools import batched
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import Any, Literal, Self, cast

import psycopg
from psycopg import Connection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Json
from psycopg_pool import ConnectionPool, PoolTimeout

from bro.base import log
from bro.trails import importing
from bro.trails.model import (
  SCHEMA,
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
  validate_index,
  validate_row_entry,
  validate_start,
  validate_stored_header,
)
from bro.trails.projectors import (
  MessageType,
  Projector,
  empty_fold,
  index_state,
  registry,
  stamp_index,
)
from bro.trails.selectors import TimeRange, TrailSelectors
from bro.trails.server.postgres_schema import SCHEMA_DIRECTORY, apply_revisions, read_revisions
from bro.trails.store import (
  LIST_PAGE_SIZE,
  MAX_LIST_PAGE_SIZE,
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
  require_ordinal,
  require_trail_id,
  row_bounds,
  row_window,
)

type WriteKind = Literal['recording', 'administration']

DEFAULT_STORE_WORKERS = 8
_STATEMENT_TIMEOUT_MS = 20_000
_LOCK_TIMEOUT_MS = 10_000
_INDEX_TIMEOUT_SECONDS = 15
_BATCH_SIZE = 256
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
    '53300',
  }
)

_HEADER_SELECT = sql.SQL("""
  SELECT t.id, t.record_format, t.record_version, t.record_id, t.forked_from, t.summoned_by,
    t.run, t.started_at, t.last_alive_at, t."end", t.extent, t.importing, i.by, i.through, i.summary,
    ARRAY(SELECT digest FROM trail_tools WHERE trail_id = t.id ORDER BY position) AS tools
  FROM trails AS t LEFT JOIN trail_index AS i ON i.trail_id = t.id
""")


class _ProjectionError(Exception):
  pass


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


def _header_and_index(row: DictRow) -> tuple[StoredHeader, Index | None]:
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
  stamp = None
  if row['by'] is not None:
    stamp = validate_index(
      {**row['summary'], 'by': row['by'], 'through': row['through']},
      extent=header['extent'],
      format=header['record']['format'],
    )
  return header, stamp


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
  try:
    for row in rows:
      state, entry = projector.fold(state, row['step'], row['record'])
      entries.append((row['step'], _encode_json(validate_row_entry(entry))))
  except Exception as error:
    raise _ProjectionError('could not fold a trail row') from error
  return state, entries


def _project_stamp(
  header: StoredHeader,
  projector: Projector,
  state: Fold,
  extent: int,
) -> tuple[Index, str]:
  try:
    stamp = validate_index(
      stamp_index(projector, state, extent), extent=extent, format=header['record']['format']
    )
    return stamp, _encode_json(_summary(stamp))
  except Exception as error:
    raise _ProjectionError('could not encode the trail index') from error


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
      raise _ProjectionError('trail index projector workers are busy')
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


def _summary(index: Index) -> Fold:
  return cast(Fold, {name: value for name, value in index.items() if name not in ('by', 'through')})


def _transient(error: psycopg.Error) -> bool:
  state = error.sqlstate
  if state is None:
    return isinstance(error, psycopg.OperationalError)
  return state.startswith('08') or state in _TRANSIENT_STATES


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
    port = int(connection.get('port', 5432))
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
    self._projection_workers = _ProjectionWorkers(workers)
    self._clock = clock
    self.workers = workers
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

  def close(self) -> None:
    self._pool.close()

  @contextmanager
  def _transaction(
    self,
    *,
    read: bool = False,
    unbounded: bool = False,
    dedicated: bool = False,
    write: WriteKind | None = None,
    deadline: float | None = None,
  ) -> Iterator[Connection[DictRow]]:
    timeout = None if deadline is None else min(_remaining(deadline), self.lock_timeout_seconds)
    try:
      with self._connection(timeout=timeout, dedicated=dedicated) as database:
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
          if _transient(error):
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
  def _header(database: Connection[DictRow], trail_id: str) -> tuple[StoredHeader, Index | None]:
    require_trail_id(trail_id)
    row = database.execute(_HEADER_SELECT + sql.SQL('WHERE t.id = %s'), (trail_id,)).fetchone()
    if row is None:
      raise TrailNotFound(trail_id)
    return _header_and_index(row)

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
      try:
        index, summary = _project_stamp(header, projector, empty_fold(), 0)
      except _ProjectionError:
        log.exception('could not initialize trail index for %s', header['id'])
      else:
        self._write_stamp(database, header['id'], index, summary)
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
        stored, _ = self._header(database, trail_id)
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
    *,
    deadline: float | None = None,
  ) -> Generator[StoredRow, None, None]:
    with database.cursor('trail_rows') as cursor:
      if deadline is not None:
        PostgresStore._bound_index(database, deadline)
      cursor.execute(
        """
        SELECT trail_id, step, sha256, record FROM rows
        WHERE trail_id = %s AND step >= %s AND step < %s ORDER BY step
      """,
        (trail_id, start, stop),
      )
      for offset in range(start, stop, _BATCH_SIZE):
        if deadline is not None:
          PostgresStore._bound_index(database, deadline)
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
      header, stamp = self._header(database, trail_id)
      return self._append_locked(
        database, header, stamp, offset, rows, tool_lists, importing_rows=importing_rows
      )

  def _append_locked(
    self,
    database: Connection[DictRow],
    header: StoredHeader,
    stamp: Index | None,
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
      self._advance_index(database, header, stamp, rows)
    return appended(new_extent, len(rows))

  def _advance_index(
    self,
    database: Connection[DictRow],
    header: StoredHeader,
    stamp: Index | None,
    rows: list[StoredRow],
  ) -> None:
    projector = self._projector_for(header['record'])
    if (
      projector is None
      or stamp is None
      or index_state(stamp, header['extent'], projector) != 'current'
    ):
      return
    trail_id = header['id']
    try:
      state, entries = _project_batch(projector, _summary(stamp), rows)
      index, summary = _project_stamp(header, projector, state, header['extent'] + len(rows))
    except _ProjectionError:
      log.exception('could not advance trail index for %s', trail_id)
      return
    self._write_entries(database, trail_id, entries)
    self._write_stamp(database, trail_id, index, summary)

  @staticmethod
  def _write_stamp(
    database: Connection[DictRow], trail_id: str, stamp: Index, summary: str
  ) -> None:
    database.execute(
      """
      INSERT INTO trail_index (trail_id, by, through, summary) VALUES (%s, %s, %s, %s::json)
      ON CONFLICT (trail_id) DO UPDATE SET by = EXCLUDED.by, through = EXCLUDED.through, summary = EXCLUDED.summary
    """,
      (trail_id, stamp['by'], stamp['through'], summary),
    )

  @staticmethod
  def _write_entries(
    database: Connection[DictRow],
    trail_id: str,
    entries: Iterable[tuple[int, str]],
  ) -> None:
    with database.cursor() as cursor:
      cursor.executemany(
        'INSERT INTO row_index (trail_id, step, entry) VALUES (%s, %s, %s::json)',
        ((trail_id, step, entry) for step, entry in entries),
      )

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

  def _rebuild(
    self,
    database: Connection[DictRow],
    header: StoredHeader,
    projector: Projector,
    stamp: Index | None,
    *,
    deadline: float | None = None,
  ) -> Index:
    trail_id, extent = header['id'], header['extent']
    if stamp is None or stamp['by'] != projector.by:
      state, start = empty_fold(), 0
      initial, summary = _project_stamp(header, projector, state, 0)
      database.execute('DELETE FROM trail_index WHERE trail_id = %s', (trail_id,))
      self._write_stamp(database, trail_id, initial, summary)
    else:
      state, start = _summary(stamp), stamp['through']
    with closing(self._rows(database, trail_id, start, extent, deadline=deadline)) as rows:
      for batch in batched(rows, _BATCH_SIZE):
        if deadline is None:
          state, entries = _project_batch(projector, state, batch)
        else:
          state, entries = self._projection_workers.fold(projector, state, batch, deadline)
          self._bound_index(database, deadline)
        self._write_entries(database, trail_id, entries)
    next_stamp, summary = _project_stamp(header, projector, state, extent)
    if deadline is not None:
      self._bound_index(database, deadline)
    self._write_stamp(database, trail_id, next_stamp, summary)
    if deadline is not None:
      _remaining(deadline)
    return next_stamp

  def _refresh_index(self, trail_id: str, deadline: float) -> None:
    with self._transaction(write='administration', deadline=deadline) as database:
      self._lock(database, trail_id)
      self._bound_index(database, deadline)
      header, stamp = self._header(database, trail_id)
      projector = self._projector_for(header['record'])
      if projector is not None and index_state(stamp, header['extent'], projector) in (
        'absent',
        'behind',
        'older',
      ):
        self._rebuild(database, header, projector, stamp, deadline=deadline)

  @contextmanager
  def _read(
    self, trail_id: str
  ) -> Iterator[tuple[Connection[DictRow], StoredHeader, Index | None]]:
    deadline = monotonic() + _INDEX_TIMEOUT_SECONDS
    attempted = False
    while True:
      with self._transaction(read=True) as database:
        header, stamp = self._header(database, trail_id)
        projector = self._projector_for(header['record'])
        if (
          projector is None
          or attempted
          or index_state(stamp, header['extent'], projector) in ('current', 'newer')
        ):
          yield database, header, stamp
          return
      try:
        self._refresh_index(trail_id, deadline)
      except (_ProjectionError, _IndexDeadline, TransientUnavailable):
        log.exception('could not bring trail index current for %s', trail_id)
      attempted = True

  def get_trail(self, trail_id: str) -> Header:
    with self._read(trail_id) as (_, header, stamp):
      return serve_header(header, stamp, now=self._clock())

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
    with self._read(trail_id) as (database, header, _):
      return self._page(database, header, start, stop)

  def get_row(self, trail_id: str, step: int) -> Row:
    require_ordinal(step, 'step')
    with self._read(trail_id) as (database, header, _):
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
        header = serve_header(*_header_and_index(row), now=now)
        effective_end = header['end']
        if time_range.overlaps(
          header['started_at'], None if effective_end is None else effective_end['at']
        ):
          if len(matches) == size:
            last = matches[-1]
            return {'trails': matches, 'next': list_cursor((last['started_at'], last['id']))}
          matches.append(header)
    return {'trails': matches, 'next': None}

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
    with self._read(trail_id) as (database, header, stamp):
      served = serve_header(header, stamp, now=self._clock())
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
      header, _ = self._header(database, trail_id)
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
      stored, _ = self._header(database, trail_id)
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
      header, _ = self._header(database, trail_id)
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

  def _reindex(self, trail_id: str, *, stale_only: bool) -> Reindexed | None:
    with self._transaction(write='administration', unbounded=True) as database:
      self._lock(database, trail_id)
      header, stamp = self._header(database, trail_id)
      record = header['record']
      projector = self._projector_for(record)
      state = index_state(stamp, header['extent'], projector)
      if stale_only and (projector is None or state in ('current', 'newer')):
        return None
      if stamp is not None and state == 'newer':
        raise InvalidRequest(f'cannot reindex trail {trail_id}: newer index stamp {stamp["by"]}')
      if projector is None:
        raise NoProjector(record['format'], record['version'])
      index = self._rebuild(database, header, projector, None)
      return {'trail_id': trail_id, 'by': index['by'], 'through': index['through']}

  def reindex(self, trail_id: str) -> Reindexed:
    result = self._reindex(trail_id, stale_only=False)
    assert result is not None
    return result

  def reindex_stale(self) -> list[Reindexed]:
    with self._transaction(write='administration', unbounded=True) as database:
      ids = [row['id'] for row in database.execute('SELECT id FROM trails ORDER BY id')]
    rebuilt = []
    for trail_id in ids:
      try:
        result = self._reindex(trail_id, stale_only=True)
      except TrailNotFound:
        continue
      if result is not None:
        rebuilt.append(result)
    return rebuilt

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
