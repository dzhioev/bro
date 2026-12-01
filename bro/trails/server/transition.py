"""Transaction boundary and operator commands for a dual-store server."""

from collections.abc import Callable
from typing import cast

from psycopg import Connection, errors
from psycopg.rows import DictRow

from bro.trails.model import InvalidRequest, TransientUnavailable
from bro.trails.server.postgres import PostgresStore, WriteKind
from bro.trails.transition_file import TransitionFile, TransitionState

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

  def legacy_write[Result](
    self, operation: Callable[[], Result], *, adapter_route: bool = False
  ) -> Result:
    with self._transaction() as database:
      state = _state(database, lock=True)
      if state['frozen']:
        raise TransientUnavailable('trails recording is frozen')
      if state['serving'] != 'legacy':
        if adapter_route:
          raise TransientUnavailable('trails recording over /v1 is not active')
        raise LegacyGone('trails over /v1 no longer serves legacy data')
      return operation()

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
