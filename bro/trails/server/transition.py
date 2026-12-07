"""Transaction boundary and operator commands for a dual-store server."""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from typing import Any, Literal, cast

from psycopg import Connection, errors
from psycopg.rows import DictRow

from bro.trails.legacy import pointers
from bro.trails.model import (
  BuildStamp,
  CallPointer,
  Index,
  InvalidRequest,
  StoredHeader,
  TrailCollision,
  TrailNotFound,
  TransientUnavailable,
  is_trail_id,
  make_end,
  timestamp,
)
from bro.trails.projectors import parse_record
from bro.trails.server import legacy_adapter
from bro.trails.server.postgres import PostgresStore, WriteKind, _json
from bro.trails.store import Appended, Started, TrailExtent, prepare_append, require_trail_id
from bro.trails.transition_file import Completion, PendingPointer, TransitionFile, TransitionState

type AdaptedWrite[Result] = Callable[[TransitionStore, Connection[DictRow]], Result]
type PointerOutcome = Literal['resolved', 'dropped', 'pending']
type VersionOutcome = Literal['declared', 'pending']

_LOCK_KEY = int.from_bytes(b'trails\0\1')


class LegacyGone(Exception):
  pass


def _state(database: Connection[DictRow], *, lock: bool = False) -> TransitionState:
  try:
    if lock:
      database.execute('SELECT pg_advisory_xact_lock_shared(%s)', (_LOCK_KEY,))
    row = database.execute(
      'SELECT frozen, serving, final FROM transition WHERE singleton'
    ).fetchone()
  except (errors.UndefinedTable, errors.InsufficientPrivilege) as error:
    raise TransientUnavailable('could not read the trails transition state') from error
  if row is None:
    raise TransientUnavailable('the trails transition state is missing')
  return cast(TransitionState, row)


def _clear_file(database: Connection[DictRow]) -> None:
  database.execute('DELETE FROM transition_starts')
  database.execute('DELETE FROM transition_pointers')


class TransitionStore(PostgresStore):
  def _check_ready(self, database: Connection[DictRow]) -> None:
    _state(database)
    database.execute('SELECT trail_id, start_sha256 FROM transition_starts LIMIT 0')
    database.execute('SELECT trail_id, step, index FROM transition_pointers LIMIT 0')

  def _admit_write(self, database: Connection[DictRow], write: WriteKind) -> None:
    state = _state(database, lock=True)
    if write == 'recording':
      if state['frozen']:
        raise TransientUnavailable('trails recording is frozen')
      if state['serving'] == 'legacy':
        raise TransientUnavailable('trails recording over /v2 is not active')

  def transition(self) -> TransitionState:
    with self._transaction(read=True) as database:
      return _state(database)

  def legacy_read(self) -> None:
    if self.transition()['serving'] != 'legacy':
      raise LegacyGone('trails over /v1 no longer serves legacy data')

  @contextmanager
  def _legacy_transaction(self) -> Iterator[tuple[Connection[DictRow], TransitionState]]:
    with self._transaction() as database:
      state = _state(database, lock=True)
      if state['frozen']:
        raise TransientUnavailable('trails recording is frozen')
      yield database, state

  def legacy_write[Result](
    self, operation: Callable[[], Result], *, adapt: AdaptedWrite[Result] | None = None
  ) -> Result:
    with self._legacy_transaction() as (database, state):
      if state['serving'] == 'legacy':
        return operation()
      if adapt is None:
        raise LegacyGone('trails over /v1 no longer serves legacy data')
      return adapt(self, database)

  def legacy_start[Result](
    self, operation: Callable[[], Result], payload: dict[str, Any]
  ) -> Started | Result:
    with self._legacy_transaction() as (database, state):
      if state['serving'] == 'legacy':
        return operation()
      result = self._adapter_start(database, payload)
      location = self._recorder_location(database, result['id'], payload.get('location'))
    legacy_adapter.log_recorder('start', result['id'], location)
    return result

  def _recorder_location(
    self, database: Connection[DictRow], trail_id: object, location: object
  ) -> dict[str, str]:
    location_fields = ('host', 'workspace')
    request = location if isinstance(location, dict) else {}
    fields = {key: request[key] for key in location_fields if isinstance(request.get(key), str)}
    if len(fields) < len(location_fields) and isinstance(trail_id, str) and is_trail_id(trail_id):
      try:
        header, _, _ = self._header(database, trail_id)
      except TrailNotFound:
        return fields
      stored = header['run'].get('location', {})
      for key in location_fields:
        if key not in fields and isinstance(stored.get(key), str):
          fields[key] = stored[key]
    return fields

  @staticmethod
  def _start_digest(database: Connection[DictRow], trail_id: str) -> str | None:
    row = database.execute(
      'SELECT start_sha256 FROM transition_starts WHERE trail_id = %s', (trail_id,)
    ).fetchone()
    return None if row is None else row['start_sha256']

  def _repeat_start(self, database: Connection[DictRow], trail_id: str, digest: str) -> Started:
    try:
      self._lock(database, trail_id)
      header, _, _ = self._header(database, trail_id)
    except TrailNotFound as error:
      raise TransientUnavailable('trail was deleted during start') from error
    if 'importing' in header or self._start_digest(database, trail_id) != digest:
      raise TrailCollision(trail_id)
    return self._started(header, created=False)

  def _adapter_start(self, database: Connection[DictRow], payload: dict[str, Any]) -> Started:
    if legacy_adapter.requires_update(payload):
      trail_id = payload.get('id')
      legacy_adapter.refuse_recorder(
        trail_id, self._recorder_location(database, trail_id, payload.get('location'))
      )
    start, digest = legacy_adapter.named_start(payload)
    trail_id = start.id
    assert trail_id is not None
    pointer = None if start.summoned_by is None else pointers.pending_pointer(start.summoned_by)
    if self._start_digest(database, trail_id) is not None:
      return self._repeat_start(database, trail_id, digest)
    request = legacy_adapter.declaration(start)
    pending = False
    if pointer is not None:
      assert start.summoned_by is not None
      call, pending = self._summon_pointer(database, start.summoned_by['trail_id'], pointer)
      if call is not None:
        request['summoned_by'] = call
    header = self._new_header(request)
    if not self._insert(database, header):
      return self._repeat_start(database, trail_id, digest)
    database.execute(
      'INSERT INTO transition_starts (trail_id, start_sha256) VALUES (%s, %s)', (trail_id, digest)
    )
    if pending:
      assert pointer is not None
      database.execute(
        'INSERT INTO transition_pointers (trail_id, step, index) VALUES (%s, %s, %s)',
        (trail_id, pointer['step'], pointer['index']),
      )
    return self._started(header, created=True)

  def _recording_header(
    self, database: Connection[DictRow], trail_id: str
  ) -> tuple[StoredHeader, Index | None, BuildStamp | None]:
    require_trail_id(trail_id)
    try:
      self._lock(database, trail_id)
    except TrailNotFound:
      if self._start_digest(database, trail_id) is None:
        legacy_adapter.refuse_recorder(trail_id, None)
      raise
    header, index, search = self._header(database, trail_id)
    if self._start_digest(database, trail_id) is None:
      legacy_adapter.refuse_recorder(trail_id, header['run'].get('location'))
    if 'importing' in header:
      raise TrailCollision(trail_id)
    return header, index, search

  def adapter_append(
    self,
    database: Connection[DictRow],
    *,
    trail_id: str,
    offset: int,
    records: list[Any],
    tools: dict[str, list],
  ) -> Appended:
    header, index, search = self._recording_header(database, trail_id)
    texts = legacy_adapter.unwrap(header['record']['format'], records)
    rows, tool_lists = prepare_append(trail_id, offset, texts, tools)
    return self._append_locked(database, header, index, search, offset, rows, tool_lists)

  def adapter_end(
    self, database: Connection[DictRow], *, trail_id: str, reason: str, detail: str | None
  ) -> None:
    self._recording_header(database, trail_id)
    now = timestamp(self._clock())
    self._update_liveness(database, trail_id, now, end=make_end(now, reason, detail))

  def adapter_keepalive(self, database: Connection[DictRow], *, trail_id: str) -> None:
    self._recording_header(database, trail_id)
    self._update_liveness(database, trail_id, timestamp(self._clock()))

  def _summon_pointer(
    self, database: Connection[DictRow], trail_id: str, pointer: PendingPointer
  ) -> tuple[CallPointer | None, bool]:
    row = database.execute(
      """
      SELECT t.record_format, t.record_version, t.record_id, r.record
      FROM rows r JOIN trails t ON t.id = r.trail_id
      WHERE r.trail_id = %s AND r.step = %s AND t.importing IS NULL
      """,
      (trail_id, pointer['step']),
    ).fetchone()
    if row is None:
      return None, True
    projector = self._projector_for(
      {
        'format': row['record_format'],
        'version': int(row['record_version']),
        'id': row['record_id'].decode('utf-8'),
      }
    )
    if projector is not None:
      call_id = pointers.summon_call(projector, row['record'].decode('utf-8'), pointer)
      if call_id is not None:
        return {'trail_id': trail_id, 'step': pointer['step'], 'call_id': call_id}, False
    return None, False

  def _delete_locked(self, database: Connection[DictRow], trail_id: str) -> TrailExtent:
    deleted = super()._delete_locked(database, trail_id)
    database.execute('DELETE FROM transition_starts WHERE trail_id = %s', (trail_id,))
    database.execute('DELETE FROM transition_pointers WHERE trail_id = %s', (trail_id,))
    return deleted

  def sweep_legacy(self, sweep: Callable[[], list[str]]) -> list[str]:
    with self._transaction() as database:
      state = _state(database, lock=True)
      if state['serving'] != 'legacy' or state['frozen']:
        return []
      return sweep()

  def _command(
    self, change: Callable[[Connection[DictRow], TransitionState], None]
  ) -> TransitionState:
    with self._transaction(unbounded=True, dedicated=True) as database:
      database.execute('SET LOCAL lock_timeout = 0')
      database.execute('SELECT pg_advisory_xact_lock(%s)', (_LOCK_KEY,))
      change(database, _state(database))
      return _state(database)

  def freeze(self) -> TransitionState:
    def change(database: Connection[DictRow], _: TransitionState) -> None:
      database.execute('UPDATE transition SET frozen = true')

    return self._command(change)

  def unfreeze(self) -> TransitionState:
    def change(database: Connection[DictRow], _: TransitionState) -> None:
      database.execute("UPDATE transition SET frozen = false, final = serving = 'postgres'")

    return self._command(change)

  def cutover(self, document: TransitionFile) -> TransitionState:
    def change(database: Connection[DictRow], state: TransitionState) -> None:
      if not state['frozen'] or state['serving'] != 'legacy':
        raise InvalidRequest('cutover requires a frozen legacy store')
      with database.cursor() as cursor:
        cursor.executemany(
          'INSERT INTO transition_starts (trail_id, start_sha256) VALUES (%s, %s)',
          document['starts'].items(),
        )
        cursor.executemany(
          'INSERT INTO transition_pointers (trail_id, step, index) VALUES (%s, %s, %s)',
          (
            (trail_id, pointer['step'], pointer['index'])
            for trail_id, pointer in document['pointers'].items()
          ),
        )
      database.execute("UPDATE transition SET serving = 'postgres'")

    return self._command(change)

  def undo_cutover(self) -> TransitionState:
    def change(database: Connection[DictRow], state: TransitionState) -> None:
      if state['final']:
        raise InvalidRequest('cutover is final')
      if not state['frozen'] or state['serving'] != 'postgres':
        raise InvalidRequest('undo requires a frozen postgres store')
      _clear_file(database)
      database.execute("UPDATE transition SET serving = 'legacy'")

    return self._command(change)

  def reset(self) -> TransitionState:
    def change(database: Connection[DictRow], state: TransitionState) -> None:
      if state['serving'] != 'legacy':
        raise InvalidRequest('reset requires the legacy store to be serving')
      _clear_file(database)
      database.execute('DELETE FROM trails')
      database.execute('DELETE FROM tools')

    return self._command(change)

  @contextmanager
  def _completing(self) -> Iterator[tuple[Connection[DictRow], TransitionState]]:
    with self._transaction(unbounded=True) as database:
      state = _state(database, lock=True)
      if state['serving'] != 'postgres':
        raise InvalidRequest('complete requires the postgres store to be serving')
      yield database, state

  def complete(self) -> Completion:
    with self._completing() as (database, _):
      trail_ids = [
        row['trail_id']
        for row in database.execute(
          """
        SELECT trail_id FROM transition_pointers
        UNION
        SELECT t.id FROM trails t JOIN transition_starts s ON s.trail_id = t.id
        WHERE t.record_format = 'claude'
        ORDER BY trail_id
        """
        )
      ]
    pointers = {'resolved': 0, 'dropped': 0, 'pending': 0}
    versions = {'declared': 0, 'pending': 0}
    for trail_id in trail_ids:
      with self._completing() as (database, _):
        try:
          self._lock(database, trail_id)
        except TrailNotFound:
          if self._pending_pointer(database, trail_id) is not None:
            pointers['pending'] += 1
          continue
        header, _, _ = self._header(database, trail_id)
        pointer = self._complete_pointer(database, header)
        if pointer is not None:
          pointers[pointer] += 1
        version = self._complete_version(database, header)
        if version is not None:
          versions[version] += 1
    with self._completing() as (_, state):
      return {
        **state,
        'pointers_resolved': pointers['resolved'],
        'pointers_dropped': pointers['dropped'],
        'pointers_pending': pointers['pending'],
        'versions_declared': versions['declared'],
        'versions_pending': versions['pending'],
      }

  @staticmethod
  def _pending_pointer(database: Connection[DictRow], trail_id: str) -> PendingPointer | None:
    row = database.execute(
      'SELECT step, index FROM transition_pointers WHERE trail_id = %s', (trail_id,)
    ).fetchone()
    return None if row is None else {'step': row['step'], 'index': row['index']}

  def _complete_pointer(
    self, database: Connection[DictRow], header: StoredHeader
  ) -> PointerOutcome | None:
    trail_id = header['id']
    pending_pointer = self._pending_pointer(database, trail_id)
    if pending_pointer is None:
      return None
    if 'importing' in header:
      return 'pending'
    pointer = header.get('summoned_by')
    call = None
    if pointer is not None and 'call_id' not in pointer:
      call, pending = self._summon_pointer(database, pointer['trail_id'], pending_pointer)
      if pending:
        return 'pending'
    if call is not None:
      database.execute('UPDATE trails SET summoned_by = %s WHERE id = %s', (_json(call), trail_id))
    database.execute('DELETE FROM transition_pointers WHERE trail_id = %s', (trail_id,))
    return 'resolved' if call is not None else 'dropped'

  def _complete_version(
    self, database: Connection[DictRow], header: StoredHeader
  ) -> VersionOutcome | None:
    run = header['run']
    if (
      header['record']['format'] != 'claude'
      or 'harness_version' in run
      or self._start_digest(database, header['id']) is None
    ):
      return None
    if 'importing' in header:
      return 'pending'
    with closing(self._rows(database, header['id'], 0, header['extent'])) as rows:
      for row in rows:
        line = parse_record(row['record'])
        version = line.get('version') if line is not None else None
        if isinstance(version, str) and version and version != 'unknown':
          database.execute(
            'UPDATE trails SET run = %s WHERE id = %s',
            (_json({**run, 'harness_version': version}), header['id']),
          )
          return 'declared'
    return 'pending'
