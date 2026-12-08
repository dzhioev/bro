"""Session ownership and wakeups for PostgreSQL reindexing."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from os import getpid
from selectors import EVENT_READ, DefaultSelector
from socket import gethostname, socketpair
from threading import Event, Thread
from time import monotonic

import psycopg
from psycopg import Connection, sql
from psycopg.rows import DictRow

from bro.base import log
from bro.trails.derivations import ReindexProgress
from bro.trails.model import TransientUnavailable

REINDEX_CHANNEL = 'trails_reindex'
_LOCK = (int.from_bytes(b'bro-', 'big'), int.from_bytes(b'ridx', 'big'))
_RETRY_SECONDS = 30.0
_SCAN_SECONDS = 300.0


def progress(database: Connection[DictRow]) -> ReindexProgress | None:
  row = database.execute(
    """
    SELECT holder, trail_id, rebuilt, rows_processed,
      extract(epoch FROM clock_timestamp() - started_at)::float8 AS elapsed
    FROM reindexer_progress AS progress
    JOIN pg_locks AS lock ON lock.pid = progress.backend_pid
      AND lock.locktype = 'advisory' AND lock.granted
      AND lock.database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND lock.classid = %s AND lock.objid = %s AND lock.objsubid = 2
    """,
    _LOCK,
  ).fetchone()
  if row is None:
    return None
  elapsed = row['elapsed']
  return {
    'holder': row['holder'],
    'trail': row['trail_id'],
    'rebuilt': row['rebuilt'],
    'rows_per_second': row['rows_processed'] / elapsed if elapsed > 0 else 0.0,
  }


@dataclass
class ReindexSession:
  database: Connection[DictRow]
  stopped: Callable[[], bool]
  rows_processed: int = 0
  deadline: float = 0.0

  def scanning(self) -> bool:
    return not self.stopped() and monotonic() < self.deadline

  def record(self, trail_id: str, *, rebuilt: bool) -> None:
    self.database.execute(
      """
      UPDATE reindexer_progress SET trail_id = %s, rebuilt = rebuilt + %s,
        rows_processed = rows_processed + %s
      """,
      (trail_id, int(rebuilt), self.rows_processed),
    )
    self.rows_processed = 0


def _acquire(database: Connection[DictRow]) -> bool:
  row = database.execute('SELECT pg_try_advisory_lock(%s, %s) AS acquired', _LOCK).fetchone()
  assert row is not None
  return row['acquired']


def _wait_for_scan(database: Connection[DictRow], wakeup: DefaultSelector, deadline: float) -> None:
  # A query during the scan can already have read notifications off the socket.
  if list(database.notifies(timeout=0, stop_after=1)):
    return
  wakeup.select(max(0.0, deadline - monotonic()))
  with closing(database.notifies(timeout=0, stop_after=1)) as notifications:
    next(notifications, None)


def _hold(
  database: Connection[DictRow],
  wakeup: DefaultSelector,
  stopped: Event,
  scan: Callable[[ReindexSession], None],
) -> None:
  database.execute(sql.SQL('LISTEN {}').format(sql.Identifier(REINDEX_CHANNEL)))
  database.execute(
    """
    UPDATE reindexer_progress SET holder = %s, backend_pid = pg_backend_pid(),
      trail_id = NULL, rebuilt = 0, rows_processed = 0, started_at = clock_timestamp()
    """,
    (f'{gethostname()}/pid {getpid()}',),
  )
  wakeup.register(database, EVENT_READ)
  session = ReindexSession(database, stopped.is_set)
  while not stopped.is_set():
    session.deadline = monotonic() + _SCAN_SECONDS
    scan(session)
    if not stopped.is_set():
      _wait_for_scan(database, wakeup, session.deadline)


@contextmanager
def running(
  connect: Callable[[], AbstractContextManager[Connection[DictRow]]],
  scan: Callable[[ReindexSession], None],
) -> Iterator[None]:
  stopped = Event()

  def run() -> None:
    while not stopped.is_set():
      try:
        with connect() as database:
          while not stopped.is_set():
            if _acquire(database):
              with DefaultSelector() as wakeup:
                wakeup.register(receiver, EVENT_READ)
                _hold(database, wakeup, stopped, scan)
              return
            stopped.wait(_RETRY_SECONDS)
      except (TransientUnavailable, psycopg.OperationalError, psycopg.InterfaceError):
        log.exception('trails reindexer lost its postgres session')
        stopped.wait(_RETRY_SECONDS)

  receiver, sender = socketpair()
  with receiver, sender:
    thread = Thread(target=run, name='trails-reindexer')
    thread.start()
    try:
      yield
    finally:
      stopped.set()
      sender.sendall(b'\0')
      thread.join()
