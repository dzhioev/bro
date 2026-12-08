"""Trail directories with atomically committed row extents."""

from __future__ import annotations

import errno
import fcntl
import json
import os
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import BinaryIO
from uuid import uuid4

from bro.base import log
from bro.trails import directory, importing, local_search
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
)
from bro.trails.directory import Boundary, StoreDirectory
from bro.trails.model import (
  SCHEMA,
  BuildStamp,
  Header,
  Index,
  InvalidRequest,
  NoProjector,
  PermissionDenied,
  Record,
  Row,
  RowEntry,
  StartRequest,
  StoredHeader,
  StoredRow,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  json_bytes,
  make_end,
  serve_header,
  timestamp,
  validate_index,
  validate_row_entry,
  validate_start,
)
from bro.trails.projectors import (
  IndexState,
  MessageType,
  Projector,
  empty_fold,
  fold_summary,
  registry,
  stamp_index,
)
from bro.trails.search import HEADER_WINDOW, Search, SearchPage, SearchQuery, SearchStatus, Walk
from bro.trails.search_plan import SearchTrail
from bro.trails.search_text import failure_active
from bro.trails.selectors import TimeRange, TrailSelectors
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
  rebuild_stamp,
  require_ordinal,
  require_trail_id,
  row_bounds,
  row_window,
)

_DERIVATION_WRITE_UNAVAILABLE = {errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOSPC, errno.EDQUOT}
_DERIVATIONS: tuple[Derivation, ...] = ('index', 'search')


@dataclass(frozen=True)
class _Index:
  stamp: Index
  entries: list[RowEntry]

  @classmethod
  def start(cls, projector: Projector) -> _Index:
    return cls({**stamp_index(projector, empty_fold(), 0), 'build': uuid4().hex}, [])

  def write(self, path: Path) -> None:
    directory.replace_bytes(path / 'fold.json', json_bytes({**self.stamp, 'rows': self.entries}))


def _read_index(descriptor: int) -> tuple[dict, list] | None:
  try:
    with directory.open_file(descriptor, 'fold.json') as stream:
      document = json.load(stream)
  except FileNotFoundError:
    return None
  entries = document.pop('rows')
  if not isinstance(entries, list) or len(entries) != document['through']:
    raise ValueError('index entries do not match index through')
  return document, entries


def _index_at(value: tuple[dict, list] | None, header: StoredHeader) -> _Index | None:
  if value is None:
    return None
  stamp, entries = value
  return _Index(
    validate_index(stamp, extent=header['extent'], format=header['record']['format']), entries
  )


@dataclass(frozen=True)
class _TrailState:
  boundary: Boundary
  index: _Index | None
  search: local_search.SearchCommit | None

  @property
  def header(self) -> StoredHeader:
    return self.boundary.header

  def derivation(self, kind: Derivation) -> _Index | local_search.SearchCommit | None:
    return self.index if kind == 'index' else self.search

  def stamp(self, derivation: Derivation) -> BuildStamp | None:
    stored = self.derivation(derivation)
    return None if stored is None else stored.stamp

  def served(self, now: datetime) -> Header:
    index = None if self.index is None else self.index.stamp
    return serve_header(self.header, index, self.stamp('search'), now=now)

  def status(self, derivation: Derivation, projector: Projector | None) -> IndexState:
    index = None if self.index is None else self.index.stamp
    return derivation_state(self.header, projector, derivation, index, self.stamp('search'))


def _read_state(
  descriptor: int, derivations: Collection[Derivation], *, boundary: Boundary | None = None
) -> _TrailState:
  # Derivations are published after the header covering their rows.
  index = _read_index(descriptor) if 'index' in derivations else None
  search = local_search.read_commit(descriptor) if 'search' in derivations else None
  if boundary is None:
    boundary = directory.read_boundary(descriptor)
  if search is not None:
    search.validate(boundary.header)
  return _TrailState(boundary, _index_at(index, boundary.header), search)


@dataclass(frozen=True)
class _RowPosition:
  step: int = 0
  offset: int = 0


@dataclass(frozen=True)
class _Snapshot(_TrailState):
  stream: BinaryIO

  def rows(
    self, start: int = 0, stop: int | None = None, position: _RowPosition | None = None
  ) -> Iterator[StoredRow]:
    position = _RowPosition() if position is None else position
    self.stream.seek(position.offset)
    rows = directory.read_rows(
      self.stream, self.boundary.length - position.offset, verify_digest=False
    )
    first = start - position.step
    last = None if stop is None else stop - position.step
    for step, row in enumerate(islice(rows, first, last), start):
      if row['step'] != step or row['trail_id'] != self.header['id']:
        raise ValueError(f'invalid row position for {self.header["id"]}/{step}')
      yield row

  def seek_rows(self, start: int, position: _RowPosition) -> _RowPosition:
    self.stream.seek(position.offset)
    lines = directory.read_lines(self.stream, self.boundary.length - position.offset, 'rows')
    for _ in range(position.step, start):
      if next(lines, None) is None:
        raise ValueError(f'row count does not match extent for {self.header["id"]}')
    return _RowPosition(start, self.stream.tell())

  def build_rows(self, position: _RowPosition) -> tuple[list[StoredRow], _RowPosition]:
    start = position.step
    rows: list[StoredRow] = []
    size = 0
    stop = min(start + BUILD_CHUNK_ROWS, self.header['extent'])
    for row in self.rows(start, stop, position):
      size += len(row['record'].encode('utf-8'))
      if rows and size > BUILD_CHUNK_BYTES:
        break
      rows.append(row)
      position = _RowPosition(row['step'] + 1, self.stream.tell())
    else:
      if position.step != stop:
        raise ValueError(f'row count does not match extent for {self.header["id"]}')
    return rows, position

  def checked(self) -> Checked:
    self.stream.seek(0)
    return check_rows(
      self.header['id'],
      self.header['extent'],
      directory.read_rows(self.stream, self.boundary.length, verify_digest=False),
    )

  def page(self, start: int, stop: int) -> RowPage:
    end = min(stop, self.header['extent'])
    rows: list[Row] = []
    if start < end:
      for row in self.rows(start, end):
        entry = None
        if self.index is not None and row['step'] < len(self.index.entries):
          entry = self.index.entries[row['step']]
        rows.append({**row, 'index': entry})
      if len(rows) != end - start:
        raise ValueError(f'row count does not match extent for {self.header["id"]}')
    return {'rows': rows, **row_window(start, stop, self.header['extent'])}


def _fold(
  projector: Projector, rows: Iterable[StoredRow], previous: _Index | None, extent: int
) -> _Index:
  if previous is None:
    state = empty_fold()
    entries: list[RowEntry] = []
  else:
    state = json.loads(json_bytes(fold_summary(previous.stamp)))
    entries = previous.entries.copy()
  for row in rows:
    step = row['step']
    try:
      state, entry = projector.fold(state, step, row['record'])
      json_bytes(validate_row_entry(entry))
    except Exception as error:
      raise ProjectionError(step, error) from error
    entries.append(entry)
  if len(entries) != extent:
    raise ValueError('cannot index rows that do not match the trail extent')
  build = uuid4().hex if previous is None else previous.stamp['build']
  try:
    stamp: Index = {**stamp_index(projector, state, extent), 'build': build}
    json_bytes(validate_index(stamp, extent=extent, format=projector.format))
  except Exception as error:
    raise ProjectionError(extent - 1, error) from error
  return _Index(stamp, entries)


class LocalStore(TrailsStore):
  def __init__(
    self,
    root: Path,
    *,
    allow_external_parents: bool = False,
    read_only: bool = False,
    projector_for: Callable[[Record], Projector | None] = registry.get,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
  ):
    self._layout = StoreDirectory(root, create=not read_only)
    self._read_only = read_only
    self._allow_external_parents = allow_external_parents
    self._projector_for = projector_for
    self._clock = clock

  def close(self) -> None:
    pass

  @contextmanager
  def _write_lock(self, trail_id: str, *, blocking: bool = True) -> Iterator[Path]:
    self._require_writable()
    path = self._layout.trail_path(trail_id)
    with self._layout.open_trail(trail_id) as descriptor:
      with directory.open_file(descriptor, '.lock') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not directory.is_current(path, descriptor):
          raise TrailNotFound(trail_id)
        yield path

  @contextmanager
  def _snapshot(
    self, trail_id: str, *, derivations: Collection[Derivation] = _DERIVATIONS
  ) -> Iterator[_Snapshot]:
    with self._layout.open_trail(trail_id) as descriptor:
      state = _read_state(descriptor, derivations)
      with directory.open_file(descriptor, 'rows.jsonl') as stream:
        yield _Snapshot(state.boundary, state.index, state.search, stream)

  @contextmanager
  def _search_snapshot(self, trail_id: str) -> Iterator[local_search.SearchSnapshot]:
    with self._layout.open_trail(trail_id) as descriptor, local_search.snapshot(descriptor) as view:
      yield view

  def _require_writable(self) -> None:
    if self._read_only:
      raise PermissionDenied('local trails store is open read-only')

  def _create(self, header: StoredHeader) -> bool:
    self._require_writable()
    path = self._layout.trail_path(header['id'])
    with self._layout.stage_trail() as staging:
      (staging / 'rows.jsonl').touch()
      Boundary(header, 0).write(staging)
      projector = self._projector_for(header['record'])
      if projector is not None:
        _Index.start(projector).write(staging)
        local_search.start_build(staging, projector)
      try:
        staging.rename(path)
      except OSError as error:
        if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
          raise
        return False
    return True

  def start_trail(self, request: StartRequest) -> Started:
    request = validate_start(request)
    trail_id = request['id']
    now = timestamp(self._clock())
    header: StoredHeader = {
      **request,
      'schema': SCHEMA,
      'started_at': now,
      'last_alive_at': now,
      'end': None,
      'extent': 0,
      'tools': [],
    }
    if self._create(header):
      return {'id': trail_id, 'started_at': now, 'extent': 0, 'created': True}
    with self._layout.open_trail(trail_id) as descriptor:
      stored = directory.read_boundary(descriptor).header
    if 'importing' in stored or not importing.same_declaration(stored, header):
      raise TrailCollision(trail_id)
    return {
      'id': trail_id,
      'started_at': stored['started_at'],
      'extent': stored['extent'],
      'created': False,
    }

  def append_records(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
  ) -> Appended:
    return self._append(trail_id, offset, records, tools, importing_rows=False)

  def import_rows(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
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
    with self._write_lock(trail_id) as path, self._snapshot(trail_id, derivations=()) as snapshot:
      header = snapshot.header
      extent = header['extent']

      def stored_digests(start: int) -> Iterator[str]:
        return (row['sha256'] for row in snapshot.rows(start))

      if importing_rows:
        duplicate = importing.import_append(header, offset, rows, stored_digests)
        if duplicate is not None:
          return duplicate
      elif 'importing' in header:
        raise TrailCollision(trail_id)
      elif offset != extent:
        return duplicate_append(offset, extent, rows, stored_digests)
      attached = list(dict.fromkeys([*header['tools'], *tool_lists]))
      if not rows and attached == header['tools']:
        return appended(extent, 0)
      self._layout.put_tools(tool_lists)
      length = snapshot.boundary.length
      with (path / 'rows.jsonl').open('r+b') as stream:
        if stream.seek(0, os.SEEK_END) < length:
          raise ValueError(f'committed rows missing for {trail_id}')
        stream.truncate(length)
        stream.seek(length)
        length = directory.write_rows(stream, rows)
      new_extent = extent + len(rows)
      header_next: StoredHeader = {**header, 'extent': new_extent, 'tools': attached}
      if rows and not importing_rows:
        header_next['last_alive_at'] = timestamp(self._clock())
      Boundary(header_next, length).write(path)
      if rows:
        for derivation in _DERIVATIONS:
          self._advance_on_append(path, snapshot.boundary, derivation, rows, new_extent)
      return appended(new_extent, len(rows))

  def _advance_on_append(
    self, path: Path, boundary: Boundary, derivation: Derivation, rows: list[StoredRow], extent: int
  ) -> None:
    try:
      projector = self._projector_for(boundary.header['record'])
      if projector is None:
        return
      with directory.open_directory(path) as descriptor:
        state = _read_state(descriptor, (derivation,), boundary=boundary)
      previous = state.derivation(derivation)
      if (
        previous is not None
        and not failure_active(previous.stamp)
        and state.status(derivation, projector) == 'current'
      ):
        self._advance(path, projector, previous, rows, extent)
    except Exception:
      log.exception('could not advance trail %s for %s', derivation, boundary.header['id'])

  @staticmethod
  def _advance(
    path: Path,
    projector: Projector,
    previous: _Index | local_search.SearchCommit,
    rows: list[StoredRow],
    extent: int,
  ) -> None:
    if isinstance(previous, _Index):
      _fold(projector, rows, previous, extent).write(path)
    else:
      local_search.advance(path, previous, projector, rows, extent)

  def end_trail(self, trail_id: str, reason: str, detail: str | None = None) -> None:
    self._touch(trail_id, reason=reason, detail=detail, end=True)

  def keepalive(self, trail_id: str) -> None:
    self._touch(trail_id, end=False)

  def _touch(
    self, trail_id: str, *, end: bool, reason: str | None = None, detail: str | None = None
  ) -> None:
    with self._write_lock(trail_id) as path, self._layout.open_trail(trail_id) as descriptor:
      boundary = directory.read_boundary(descriptor)
      now = timestamp(self._clock())
      header: StoredHeader = {**boundary.header, 'last_alive_at': now}
      if end:
        header['end'] = make_end(now, reason, detail)
      Boundary(header, boundary.length).write(path)

  def _prepare_build(
    self, trail_id: str, derivation: Derivation, *, force: bool, blocking: bool
  ) -> str | None:
    with self._write_lock(trail_id, blocking=blocking) as path:
      with self._layout.open_trail(trail_id) as descriptor:
        state = _read_state(descriptor, (derivation,))
      projector = self._projector_for(state.header['record'])
      if projector is None:
        return None
      status = state.status(derivation, projector)
      if status == 'newer':
        return None
      if force or status in ('absent', 'older'):
        if derivation == 'search':
          return local_search.start_build(path, projector).stamp['build']
        index = _Index.start(projector)
        index.write(path)
        return index.stamp['build']
      stamp = state.stamp(derivation)
      assert stamp is not None
      return stamp['build'] if status == 'behind' and not failure_active(stamp) else None

  def _build_chunk(
    self,
    trail_id: str,
    derivation: Derivation,
    build: str,
    position: _RowPosition,
    *,
    blocking: bool,
  ) -> _RowPosition | None:
    while True:
      with ExitStack() as readers:
        with self._write_lock(trail_id, blocking=blocking) as path:
          snapshot = readers.enter_context(self._snapshot(trail_id, derivations=(derivation,)))
          previous = snapshot.derivation(derivation)
          if previous is None or previous.stamp['build'] != build:
            return None
          projector = self._projector_for(snapshot.header['record'])
          if (
            projector is None
            or snapshot.status(derivation, projector) != 'behind'
            or failure_active(previous.stamp)
          ):
            return None
          through = previous.stamp['through']
          if position.step == through:
            rows, position = snapshot.build_rows(position)
            try:
              self._advance(path, projector, previous, rows, position.step)
            except ProjectionError as error:
              stamp = {**previous.stamp, 'failed': error.failure()}
              replace(previous, stamp=stamp).write(path)
              return None
            return position if position.step < snapshot.header['extent'] else None
          assert position.step < through
        position = snapshot.seek_rows(through, position)

  def _build(
    self,
    trail_id: str,
    derivation: Derivation,
    *,
    force: bool = False,
    blocking: bool = True,
    deadline: float | None = None,
  ) -> bool:
    build = self._prepare_build(trail_id, derivation, force=force, blocking=blocking)
    if build is not None:
      position: _RowPosition | None = _RowPosition()
      while position is not None:
        position = self._build_chunk(trail_id, derivation, build, position, blocking=blocking)
        if deadline is not None and monotonic() >= deadline:
          return False
    return True

  def _refresh_index(self, trail_id: str) -> bool:
    try:
      self._build(trail_id, 'index', blocking=False)
    except OSError as error:
      if isinstance(error, BlockingIOError) or error.errno in _DERIVATION_WRITE_UNAVAILABLE:
        return False
      raise
    return True

  @contextmanager
  def _read(self, trail_id: str) -> Iterator[_Snapshot]:
    attempted = False
    while True:
      with self._snapshot(trail_id) as snapshot:
        projector = self._projector_for(snapshot.header['record'])
        status = snapshot.status('index', projector)
        previous = snapshot.index
        if (
          projector is None
          or attempted
          or status in ('current', 'newer')
          or (status == 'behind' and previous is not None and failure_active(previous.stamp))
        ):
          yield snapshot
          return
        if not self._read_only and self._refresh_index(trail_id):
          attempted = True
          continue
        if status == 'older':
          previous = None
        start = 0 if previous is None else previous.stamp['through']
        try:
          index = _fold(projector, snapshot.rows(start), previous, snapshot.header['extent'])
        except ProjectionError:
          log.exception('could not bring trail index current for %s', trail_id)
          yield snapshot
          return
        yield replace(snapshot, index=index)
        return

  def get_trail(self, trail_id: str) -> Header:
    with self._read(trail_id) as snapshot:
      return snapshot.served(self._clock())

  def get_rows(
    self, trail_id: str, *, after: int | None = None, limit: int | None = None
  ) -> RowPage:
    start, stop = row_bounds(after, limit)
    with self._read(trail_id) as snapshot:
      return snapshot.page(start, stop)

  @contextmanager
  def index_snapshot(self, trail_id: str) -> Iterator[IndexSnapshot]:
    with self._read(trail_id) as snapshot:
      header = snapshot.served(self._clock())
      entries = () if snapshot.index is None else snapshot.index.entries
      yield header, enumerate(entries)

  @contextmanager
  def export_snapshot(self, trail_id: str) -> Iterator[ExportSnapshot]:
    with self._snapshot(trail_id, derivations=()) as snapshot:
      yield snapshot.header, snapshot.rows()

  def get_row(self, trail_id: str, step: int) -> Row:
    require_ordinal(step, 'step')
    with self._read(trail_id) as snapshot:
      page = snapshot.page(step, step + 1)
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
    with self._snapshot(trail_id, derivations=()) as snapshot:
      record = snapshot.header['record']
      projector = self._projector_for(record)
      if projector is None:
        raise NoProjector(record['format'], record['version'])
      page = snapshot.page(start, stop)
      messages = [
        event
        for row in page['rows']
        for event in projector.messages(row['step'], row['record'])
        if selected is None or event['type'] in selected
      ]
      return {'messages': messages, 'last': page['last'], 'next': page['next']}

  def _headers(self, *, derived: bool) -> Iterator[_TrailState]:
    for trail_id in self._layout.trail_ids():
      try:
        with self._layout.open_trail(trail_id) as descriptor:
          state = _read_state(descriptor, _DERIVATIONS if derived else ())
      except TrailNotFound:
        continue
      yield state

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
    before = decode_list_cursor(cursor) if cursor is not None else None
    now = self._clock()
    matches = []
    for state in self._headers(derived=True):
      header = state.header
      key = (header['started_at'], header['id'])
      if before is not None and key >= before:
        continue
      if forked_from is not None:
        edge = header.get('forked_from')
        if edge is None or edge['trail_id'] != forked_from:
          continue
      if selectors.matches(header['run']):
        served = state.served(now)
        effective_end = served['end']
        if time_range.overlaps(key[0], None if effective_end is None else effective_end['at']):
          matches.append((key, served))
    matches.sort(key=lambda match: match[0], reverse=True)
    return {
      'trails': [header for _, header in matches[:size]],
      'next': list_cursor(matches[size - 1][0]) if len(matches) > size else None,
    }

  def search(
    self, query: SearchQuery, cursor: str | None = None, limit: int | None = None
  ) -> SearchPage:
    search = Search(query)
    walk = Walk(search, cursor, limit)
    pattern = search.pattern.compile_python()

    def trail(header: StoredHeader) -> SearchTrail:
      return SearchTrail.from_header(
        header['id'],
        header['started_at'],
        header['extent'],
        header.get('forked_from'),
        selected=search.selectors.matches(header['run']),
      )

    def fetch(names: Iterable[str]) -> Iterator[SearchTrail]:
      for trail_id in names:
        try:
          with self._layout.open_trail(trail_id) as descriptor:
            yield trail(directory.read_boundary(descriptor).header)
        except TrailNotFound:
          continue

    def status(snapshot: local_search.SearchSnapshot) -> SearchStatus:
      header = snapshot.header
      return SearchStatus.read(
        header['id'], header['extent'], header['record'], snapshot.stamp, self._projector_for
      )

    if walk.named is not None:
      walk.named.discover(fetch, window=HEADER_WINDOW, expired=lambda: False)
      walk.start()
      segments = walk.remaining_named()
    else:
      trails = sorted(
        (trail(state.header) for state in self._headers(derived=False)),
        key=lambda item: item.location,
        reverse=True,
      )
      walk.start()
      segments = walk.remaining_trails(trails)
    for segment in segments:
      if segment.searchable:
        walk.enter(segment)
        trail_id = segment.trail.id
        try:
          if trail_id not in walk.visits and not self._read_only:
            with self._search_snapshot(trail_id) as snapshot:
              initial = status(snapshot)
            if should_build(initial.state, initial.stamp):
              try:
                completed = self._build(trail_id, 'search', blocking=False, deadline=walk.deadline)
              except OSError as error:
                if (
                  not isinstance(error, BlockingIOError)
                  and error.errno not in _DERIVATION_WRITE_UNAVAILABLE
                ):
                  raise
                completed = True
              if not completed:
                return walk.page()
          with self._search_snapshot(trail_id) as snapshot:
            initial = status(snapshot)
            walk.observe(segment, initial)
            after = walk.after(segment)
            for entry, offset in snapshot.resolved_entries(walk.offset(segment, initial.build)):
              step, position = entry['step'], entry['position']
              if segment.upper is not None and step > segment.upper:
                break
              if (step, position) <= after:
                continue
              if search.matches(entry):
                walk.match(entry, pattern)
              assert initial.build is not None
              walk.advance(segment, step, position, file=(initial.build, offset))
              if walk.full():
                return walk.page()
          if segment.last:
            with self._search_snapshot(trail_id) as snapshot:
              stamp = snapshot.stamp
            walk.complete(segment, initial)
            walk.settle({trail_id: None if stamp is None else stamp['build']})
        except TrailNotFound:
          walk.forget(segment)
      walk.passed(segment)
      if walk.full():
        return walk.page()
    return walk.page(finished=True)

  def get_tool(self, digest: str) -> list:
    importing.require_digest(digest)
    return self._layout.get_tool(digest)

  def begin_import(self, header: StoredHeader, *, replace: bool = False) -> ImportStarted:
    if replace:
      raise InvalidRequest('replacing imports require a postgres store')
    source = importing.begin_header(header)
    parent = importing.import_parent(source)
    if parent is None or self._allow_external_parents:
      return self._begin(source)
    try:
      with self._write_lock(parent):
        return self._begin(source)
    except TrailNotFound as error:
      if error.trail_id != parent:
        raise
      raise InvalidRequest(f'import parent is not stored: {parent}') from error

  def _begin(self, source: StoredHeader) -> ImportStarted:
    trail_id = source['id']
    if self._create(source):
      return importing.begin_answer(source, check_rows(trail_id, 0, ()), created=True)
    with self._snapshot(trail_id, derivations=()) as snapshot:
      importing.require_same_import(snapshot.header, source)
      return importing.begin_answer(snapshot.header, snapshot.checked(), created=False)

  def seal_import(self, trail_id: str, digest: str) -> ImportSealed:
    importing.require_digest(digest)
    with self._write_lock(trail_id) as path, self._snapshot(trail_id, derivations=()) as snapshot:
      sealed = importing.seal_header(snapshot.header, digest, snapshot.checked())
      if sealed is not None:
        Boundary(sealed, snapshot.boundary.length).write(path)
      return importing.seal_answer(snapshot.header, duplicate=sealed is None)

  def delete_trail(self, trail_id: str) -> TrailExtent:
    with self._write_lock(trail_id) as path, self._layout.open_trail(trail_id) as descriptor:
      header = directory.read_boundary(descriptor).header
      forks = sorted(
        child.header['id']
        for child in self._headers(derived=False)
        if (edge := child.header.get('forked_from')) is not None and edge['trail_id'] == trail_id
      )
      if forks:
        raise TrailHasForks(trail_id, forks)
      with TemporaryDirectory(dir=self._layout.staging) as staging:
        path.rename(Path(staging) / 'deleted')
      return {'trail_id': trail_id, 'extent': header['extent']}

  def index_report(self) -> IndexReport:
    report = empty_report()
    for state in self._headers(derived=True):
      projector = self._projector_for(state.header['record'])
      if projector is not None:
        register_revisions(report, projector)
      for derivation in _DERIVATIONS:
        counts = report['index'] if derivation == 'index' else report['search']
        count_coverage(
          counts,
          state.status(derivation, projector),
          state.stamp(derivation),
          state.header['extent'],
        )
    return report

  def reindex(self, trail_id: str) -> Reindexed:
    for derivation in _DERIVATIONS:
      self._build(trail_id, derivation, force=True)
    with self._write_lock(trail_id), self._layout.open_trail(trail_id) as descriptor:
      state = _read_state(descriptor, _DERIVATIONS)
    record = state.header['record']
    projector = self._projector_for(record)
    index, search = state.stamp('index'), state.stamp('search')
    if projector is None and index is None and search is None:
      raise NoProjector(record['format'], record['version'])
    return {
      'trail_id': trail_id,
      'index': rebuild_stamp(index, state=state.status('index', projector)),
      'search': rebuild_stamp(search, state=state.status('search', projector)),
    }

  def check(self, trail_id: str | None = None) -> list[Checked]:
    checked: list[Checked] = []
    for selected in sorted(self._layout.trail_ids()) if trail_id is None else [trail_id]:
      with self._snapshot(selected, derivations=()) as snapshot:
        checked.append(snapshot.checked())
    return checked
