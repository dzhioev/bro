"""Batched search over PostgreSQL's committed entry and stamp snapshots."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from itertools import chain
from time import monotonic
from typing import cast

import regex
from psycopg import Connection, sql
from psycopg.errors import QueryCanceled
from psycopg.rows import DictRow

from bro.trails.model import BuildStamp, Record, TransientUnavailable
from bro.trails.pattern import postgres_pattern_errors
from bro.trails.projectors import MessageType, Projector
from bro.trails.search import SearchPage, SearchStatus, Walk
from bro.trails.search_plan import SearchTrail, Segment, TrailKey, TrailLocation
from bro.trails.search_text import SearchEntry, SearchKey

_KEY_WINDOW = 32
_FAST_SECONDS = 0.25
_SLOW_SECONDS = 1.0
_MIN_STATEMENT_MS = 50

_HEADERS = sql.SQL('SELECT id, started_at, run, extent, forked_from FROM trails')
_STATES = """
  SELECT t.id, t.extent, t.record_format, t.record_version, t.record_id,
    s.by, s.through, s.build::text AS build, s.failed,
    s.through < t.extent AND EXISTS (
      SELECT 1 FROM search_entries AS e WHERE e.trail_id = t.id AND e.step >= s.through
    ) AS earlier_entries
  FROM trails AS t LEFT JOIN search_stamps AS s ON s.trail_id = t.id
  WHERE t.id = ANY(%s)
"""
_KEYS = """
  SELECT batch.ordinality, e.trail_id, e.step, e.position, e.type, e.event, e.ts,
    COALESCE(e.tool_name, previous_call.tool_name) AS tool_name
  FROM unnest(%s::text[], %s::integer[], %s::integer[], %s::integer[])
       WITH ORDINALITY AS batch(trail_id, after_step, after_position, last_step, ordinality)
  JOIN search_entries AS e ON e.trail_id = batch.trail_id COLLATE "C"
    AND (e.step, e.position) > (batch.after_step, batch.after_position)
    AND (batch.last_step IS NULL OR e.step <= batch.last_step)
  LEFT JOIN LATERAL (
    SELECT tool_name FROM search_entries AS c
    WHERE e.type = 'tool_result' AND e.tool_name IS NULL AND e.call_id IS NOT NULL
      AND c.trail_id = e.trail_id AND c.type = 'tool_call'
      AND sha256(c.call_id) = sha256(e.call_id) AND c.call_id = e.call_id
      AND (c.step, c.position) < (e.step, e.position)
    ORDER BY c.step DESC, c.position DESC LIMIT 1
  ) AS previous_call ON true
  WHERE e.trail_id = ANY(%s) AND e.text ~ %s AND e.text <> ''
  ORDER BY batch.ordinality, e.step, e.position
"""
_TEXT = 'SELECT text FROM search_entries WHERE (trail_id, step, position) = (%s, %s, %s)'


class _MetadataDeferred(Exception):
  pass


class _MetadataCancelled(Exception):
  pass


def _statement_timeout(database: Connection[DictRow], milliseconds: int) -> None:
  database.execute(
    "SELECT set_config('statement_timeout', %s, true)", (str(milliseconds),), prepare=False
  )


@contextmanager
def _metadata(database: Connection[DictRow], walk: Walk) -> Iterator[None]:
  remaining = int(walk.remaining_seconds() * 1000)
  if remaining <= 0:
    raise _MetadataDeferred
  try:
    with database.transaction():
      _statement_timeout(database, remaining)
      yield
  except QueryCanceled as error:
    raise _MetadataCancelled from error


def _trail(row: DictRow, walk: Walk) -> SearchTrail:
  return SearchTrail.from_header(
    row['id'],
    row['started_at'],
    row['extent'],
    row['forked_from'],
    selected=walk.search.selectors.matches(row['run']),
  )


def _headers(database: Connection[DictRow], walk: Walk) -> Iterator[SearchTrail]:
  position = walk.position
  boundary: TrailKey | None = None if position is None else position.segment[:2]
  inclusive = position is not None and position.inside and not walk.resume_single
  while True:
    statement = _HEADERS
    parameters: tuple[str, ...] = ()
    if boundary is not None:
      statement += sql.SQL(' WHERE (started_at, id) {} (%s, %s)').format(
        sql.SQL('<=') if inclusive else sql.SQL('<')
      )
      parameters = boundary
    statement += sql.SQL(' ORDER BY started_at DESC, id DESC LIMIT {}').format(
      sql.Literal(walk.header_size)
    )
    with _metadata(database, walk):
      rows = database.execute(statement, parameters, prepare=False).fetchall()
    for row in rows:
      yield _trail(row, walk)
    if len(rows) < walk.header_size:
      return
    boundary = rows[-1]['started_at'], rows[-1]['id']
    inclusive = False


def _named_headers(
  database: Connection[DictRow], walk: Walk, names: Sequence[str]
) -> list[SearchTrail]:
  with _metadata(database, walk):
    rows = database.execute(
      _HEADERS + sql.SQL(' WHERE id = ANY(%s)'), (list(names),), prepare=False
    ).fetchall()
  return [_trail(row, walk) for row in rows]


def _states(
  database: Connection[DictRow],
  batch: list[Segment],
  projector_for: Callable[[Record], Projector | None],
) -> dict[str, SearchStatus]:
  states: dict[str, SearchStatus] = {}
  for row in database.execute(_STATES, ([item.trail.id for item in batch],), prepare=False):
    stamp: BuildStamp | None = None
    if row['by'] is not None:
      stamp = {'by': row['by'], 'through': row['through'], 'build': row['build']}
      if row['failed'] is not None:
        stamp['failed'] = row['failed']
    record: Record = {
      'format': row['record_format'],
      'version': row['record_version'],
      'id': row['record_id'].decode('utf-8'),
    }
    states[row['id']] = SearchStatus.read(
      row['id'],
      row['extent'],
      record,
      stamp,
      projector_for,
      earlier_entries=row['earlier_entries'] is True,
    )
  return states


def _key(row: DictRow) -> SearchKey:
  key: SearchKey = {
    'trail_id': row['trail_id'],
    'step': row['step'],
    'position': row['position'],
    'type': cast(MessageType, row['type']),
  }
  if row['tool_name'] is not None:
    key['tool_name'] = row['tool_name'].decode('utf-8')
  if row['event'] is not None:
    key['event'] = row['event'].decode('utf-8')
  if row['ts'] is not None:
    key['ts'] = row['ts']
  return key


class _BatchClock:
  def __init__(self, walk: Walk, *, single: bool, timeout_ms: int) -> None:
    self.walk = walk
    self.single = single
    self.timeout_ms = timeout_ms
    self.spent = 0.0

  def bound(self, database: Connection[DictRow]) -> None:
    remaining = self.timeout_ms - int(self.spent * 1000)
    if not self.single:
      remaining = min(remaining, int(self.walk.remaining_seconds() * 1000))
    _statement_timeout(database, max(min(_MIN_STATEMENT_MS, self.timeout_ms), remaining))


def _scan_batch(
  database: Connection[DictRow],
  walk: Walk,
  batch: list[Segment],
  clock: _BatchClock,
  postgres_pattern: str,
  pattern: regex.Pattern[str],
  projector_for: Callable[[Record], Projector | None],
) -> None:
  selected = [segment for segment in batch if segment.searchable]
  ids = [segment.trail.id for segment in selected]
  keys = [walk.after(segment) for segment in selected]
  with database.transaction():
    database.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
    with _metadata(database, walk):
      states = _states(database, selected, projector_for)
    with database.cursor('trail_search') as candidates:
      clock.bound(database)
      started = monotonic()
      # A server cursor executes DECLARE/FETCH, neither of which is prepared by psycopg.
      candidates.execute(
        _KEYS,
        (
          ids,
          [key[0] for key in keys],
          [key[1] for key in keys],
          [segment.upper for segment in selected],
          ids,
          postgres_pattern,
        ),
      )
      clock.spent += monotonic() - started

      def rows() -> Iterator[DictRow]:
        while True:
          clock.bound(database)
          started = monotonic()
          rows = candidates.fetchmany(_KEY_WINDOW)
          clock.spent += monotonic() - started
          yield from rows
          if len(rows) < _KEY_WINDOW:
            return

      matching = rows()
      pending = None
      ordinal = 0
      for segment in batch:
        if segment.searchable:
          ordinal += 1
          walk.enter(segment)
          status = states.get(segment.trail.id)
          if status is not None:
            walk.observe(segment, status)
            if pending is None:
              pending = next(matching, None)
            while pending is not None and pending['ordinality'] == ordinal:
              key = _key(pending)
              if walk.search.matches(key):
                clock.bound(database)
                started = monotonic()
                row = database.execute(
                  _TEXT, (key['trail_id'], key['step'], key['position']), prepare=False
                ).fetchone()
                clock.spent += monotonic() - started
                assert row is not None
                entry: SearchEntry = {**key, 'text': row['text']}
                walk.match(entry, pattern)
              walk.advance(segment, key['step'], key['position'])
              if walk.full():
                return
              pending = next(matching, None)
            walk.complete(segment, status)
          else:
            walk.forget(segment)
        walk.passed(segment)
        if walk.full():
          return


def _settle(database: Connection[DictRow], walk: Walk) -> None:
  if not walk.pending:
    return
  ids = [completion.trail_id for completion in walk.pending]
  with _metadata(database, walk):
    builds = {
      row['trail_id']: row['build']
      for row in database.execute(
        'SELECT trail_id, build::text AS build FROM search_stamps WHERE trail_id = ANY(%s)',
        (ids,),
        prepare=False,
      )
    }
  walk.settle(builds)


def _run(
  database: Connection[DictRow],
  walk: Walk,
  projector_for: Callable[[Record], Projector | None],
  *,
  timeout_ms: int,
) -> SearchPage:
  _settle(database, walk)
  pattern = walk.search.pattern.compile_python()
  postgres_pattern = walk.search.pattern.compile_postgres()
  if walk.named is not None:
    ready = walk.named.discover(
      lambda names: _named_headers(database, walk, names),
      window=walk.header_size,
      expired=walk.full,
    )
    if not ready or walk.full():
      return walk.page()
    source = walk.remaining_named()
  else:
    source = walk.remaining_trails(_headers(database, walk))
    position = walk.position
    if walk.resume_single:
      assert position is not None and position.inside
      started_at, trail_id = position.segment[:2]
      source = chain((Segment(TrailLocation(started_at, trail_id)),), source)
  ran_batch = False
  while True:
    batch: list[Segment] = []
    count = 0
    exhausted = False
    on_resume = walk.resume_single
    batch_size = 1 if on_resume else walk.batch_size
    try:
      for segment in source:
        if not batch and not segment.searchable:
          walk.passed(segment)
        else:
          batch.append(segment)
          count += segment.searchable
        if count == batch_size or len(batch) == walk.header_size or walk.full():
          break
      else:
        exhausted = True
    except _MetadataDeferred:
      if not batch or ran_batch:
        return walk.page(budget_exhausted=True)
    if not batch:
      return walk.page(finished=exhausted)
    if ran_batch and walk.full():
      return walk.page()
    ran_batch = True
    walk.enter(batch[0])
    clock = _BatchClock(walk, single=count == 1, timeout_ms=timeout_ms)
    cancelled = False
    try:
      with postgres_pattern_errors():
        _scan_batch(database, walk, batch, clock, postgres_pattern, pattern, projector_for)
    except QueryCanceled:
      cancelled = True
      if count == 1 and walk.position is not None and walk.position.inside:
        walk.skip(batch[0])
      walk.resize(grow=False)
    except _MetadataDeferred:
      walk.resume_single = True
      return walk.page(budget_exhausted=True)
    except _MetadataCancelled as error:
      if on_resume and not walk.progressed:
        raise TransientUnavailable('search stamp lookup timed out') from error
      if count == 1:
        walk.resume_single = True
      else:
        walk.resize(grow=False)
      return walk.page()
    walk.resume_single = False
    _settle(database, walk)
    if cancelled:
      return walk.page()
    if clock.spent > _SLOW_SECONDS:
      walk.resize(grow=False)
    elif clock.spent < _FAST_SECONDS:
      walk.resize(grow=True)
    if walk.full():
      return walk.page()


def search(
  database: Connection[DictRow],
  walk: Walk,
  projector_for: Callable[[Record], Projector | None],
  *,
  timeout_ms: int,
) -> SearchPage:
  walk.start()
  try:
    return _run(database, walk, projector_for, timeout_ms=timeout_ms)
  except _MetadataDeferred:
    return walk.page(budget_exhausted=True)
  except _MetadataCancelled as error:
    if walk.header_size > 1:
      walk.header_size //= 2
    elif not walk.progressed:
      raise TransientUnavailable('search metadata lookup timed out') from error
    return walk.page()
