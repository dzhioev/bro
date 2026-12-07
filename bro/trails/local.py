"""Trail directories with atomically committed row extents."""

import errno
import fcntl
import json
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, cast

from bro.base import log
from bro.trails import directory, importing
from bro.trails.directory import Boundary, StoreDirectory
from bro.trails.model import (
  SCHEMA,
  Fold,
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
  validate_start,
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

_READ_ONLY = {errno.EACCES, errno.EPERM, errno.EROFS}


@dataclass(frozen=True)
class _Index:
  stamp: Index
  entries: list[RowEntry]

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
class _Snapshot:
  boundary: Boundary
  stream: BinaryIO
  index: _Index | None

  @property
  def header(self) -> StoredHeader:
    return self.boundary.header

  @property
  def stamp(self) -> Index | None:
    return None if self.index is None else self.index.stamp

  def rows(self, start: int = 0, stop: int | None = None) -> Iterator[StoredRow]:
    self.stream.seek(0)
    rows = directory.read_rows(self.stream, self.boundary.length, verify_digest=False)
    for step, row in enumerate(islice(rows, start, stop), start):
      if row['step'] != step or row['trail_id'] != self.header['id']:
        raise ValueError(f'invalid row position for {self.header["id"]}/{step}')
      yield row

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
    state = cast(
      Fold, {key: value for key, value in previous.stamp.items() if key not in ('by', 'through')}
    )
    entries = previous.entries.copy()
  for row in rows:
    state, entry = projector.fold(state, row['step'], row['record'])
    entries.append(entry)
  if len(entries) != extent:
    raise ValueError('cannot index rows that do not match the trail extent')
  return _Index(stamp_index(projector, state, extent), entries)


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
  def _snapshot(self, trail_id: str, *, indexed: bool = True) -> Iterator[_Snapshot]:
    with self._layout.open_trail(trail_id) as descriptor:
      # An index is published after its rows' header. Read it first to pin a compatible extent.
      value = _read_index(descriptor) if indexed else None
      boundary = directory.read_boundary(descriptor)
      with directory.open_file(descriptor, 'rows.jsonl') as stream:
        yield _Snapshot(boundary, stream, _index_at(value, boundary.header))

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
        _Index(stamp_index(projector, empty_fold(), 0), []).write(staging)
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
    with self._write_lock(trail_id) as path, self._snapshot(trail_id, indexed=False) as snapshot:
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
        self._advance_index(path, header, rows, new_extent)
      return appended(new_extent, len(rows))

  def _advance_index(
    self, path: Path, header: StoredHeader, rows: list[StoredRow], extent: int
  ) -> None:
    try:
      projector = self._projector_for(header['record'])
      if projector is None:
        return
      with directory.open_directory(path) as descriptor:
        index = _index_at(_read_index(descriptor), header)
      if index is not None and index_state(index.stamp, header['extent'], projector) == 'current':
        _fold(projector, rows, index, extent).write(path)
    except Exception:
      log.exception('could not advance trail index for %s', header['id'])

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

  def _rebuild(self, snapshot: _Snapshot, projector: Projector, *, whole: bool) -> _Index:
    previous = snapshot.index
    if whole or previous is None or previous.stamp['by'] != projector.by:
      previous = None
    start = 0 if previous is None else previous.stamp['through']
    return _fold(projector, snapshot.rows(start), previous, snapshot.header['extent'])

  def _refresh_index(self, trail_id: str) -> bool:
    try:
      with self._write_lock(trail_id, blocking=False) as path, self._snapshot(trail_id) as snapshot:
        projector = self._projector_for(snapshot.header['record'])
        if projector is not None and index_state(
          snapshot.stamp, snapshot.header['extent'], projector
        ) in ('absent', 'behind', 'older'):
          self._rebuild(snapshot, projector, whole=False).write(path)
    except OSError as error:
      if isinstance(error, BlockingIOError) or error.errno in _READ_ONLY:
        return False
      raise
    return True

  @contextmanager
  def _read(self, trail_id: str) -> Iterator[_Snapshot]:
    attempted = False
    while True:
      with self._snapshot(trail_id) as snapshot:
        projector = self._projector_for(snapshot.header['record'])
        if (
          projector is None
          or attempted
          or index_state(snapshot.stamp, snapshot.header['extent'], projector)
          in ('current', 'newer')
        ):
          yield snapshot
          return
        try:
          if not self._read_only and self._refresh_index(trail_id):
            attempted = True
            continue
          index = self._rebuild(snapshot, projector, whole=False)
        except TrailNotFound:
          raise
        except Exception:
          log.exception('could not bring trail index current for %s', trail_id)
          yield snapshot
          return
        yield _Snapshot(snapshot.boundary, snapshot.stream, index)
        return

  def get_trail(self, trail_id: str) -> Header:
    with self._read(trail_id) as snapshot:
      return serve_header(snapshot.header, snapshot.stamp, now=self._clock())

  def get_rows(
    self, trail_id: str, *, after: int | None = None, limit: int | None = None
  ) -> RowPage:
    start, stop = row_bounds(after, limit)
    with self._read(trail_id) as snapshot:
      return snapshot.page(start, stop)

  @contextmanager
  def index_snapshot(self, trail_id: str) -> Iterator[IndexSnapshot]:
    with self._read(trail_id) as snapshot:
      header = serve_header(snapshot.header, snapshot.stamp, now=self._clock())
      entries = () if snapshot.index is None else snapshot.index.entries
      yield header, enumerate(entries)

  @contextmanager
  def export_snapshot(self, trail_id: str) -> Iterator[ExportSnapshot]:
    with self._snapshot(trail_id, indexed=False) as snapshot:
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
    with self._snapshot(trail_id, indexed=False) as snapshot:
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

  def _headers(self, *, indexed: bool) -> Iterator[tuple[StoredHeader, Index | None]]:
    for trail_id in self._layout.trail_ids():
      try:
        with self._layout.open_trail(trail_id) as descriptor:
          value = _read_index(descriptor) if indexed else None
          header = directory.read_boundary(descriptor).header
      except TrailNotFound:
        continue
      index = _index_at(value, header)
      yield header, None if index is None else index.stamp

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
    for header, stamp in self._headers(indexed=True):
      key = (header['started_at'], header['id'])
      if before is not None and key >= before:
        continue
      if forked_from is not None:
        edge = header.get('forked_from')
        if edge is None or edge['trail_id'] != forked_from:
          continue
      if selectors.matches(header['run']):
        served = serve_header(header, stamp, now=now)
        effective_end = served['end']
        if time_range.overlaps(key[0], None if effective_end is None else effective_end['at']):
          matches.append((key, served))
    matches.sort(key=lambda match: match[0], reverse=True)
    return {
      'trails': [header for _, header in matches[:size]],
      'next': list_cursor(matches[size - 1][0]) if len(matches) > size else None,
    }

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
    with self._snapshot(trail_id, indexed=False) as snapshot:
      importing.require_same_import(snapshot.header, source)
      return importing.begin_answer(snapshot.header, snapshot.checked(), created=False)

  def seal_import(self, trail_id: str, digest: str) -> ImportSealed:
    importing.require_digest(digest)
    with self._write_lock(trail_id) as path, self._snapshot(trail_id, indexed=False) as snapshot:
      sealed = importing.seal_header(snapshot.header, digest, snapshot.checked())
      if sealed is not None:
        Boundary(sealed, snapshot.boundary.length).write(path)
      return importing.seal_answer(snapshot.header, duplicate=sealed is None)

  def delete_trail(self, trail_id: str) -> TrailExtent:
    with self._write_lock(trail_id) as path, self._layout.open_trail(trail_id) as descriptor:
      header = directory.read_boundary(descriptor).header
      forks = sorted(
        child['id']
        for child, _ in self._headers(indexed=False)
        if 'forked_from' in child and child['forked_from']['trail_id'] == trail_id
      )
      if forks:
        raise TrailHasForks(trail_id, forks)
      with TemporaryDirectory(dir=self._layout.staging) as staging:
        path.rename(Path(staging) / 'deleted')
      return {'trail_id': trail_id, 'extent': header['extent']}

  def _reindex(self, trail_id: str, *, stale_only: bool) -> Reindexed | None:
    with (
      self._write_lock(trail_id) as path,
      self._snapshot(trail_id) as snapshot,
    ):
      record = snapshot.header['record']
      projector = self._projector_for(record)
      stamp = snapshot.stamp
      state = index_state(stamp, snapshot.header['extent'], projector)
      if stale_only and (projector is None or state in ('current', 'newer')):
        return None
      if stamp is not None and state == 'newer':
        raise InvalidRequest(f'cannot reindex trail {trail_id}: newer index stamp {stamp["by"]}')
      if projector is None:
        raise NoProjector(record['format'], record['version'])
      index = self._rebuild(snapshot, projector, whole=True)
      index.write(path)
      return {'trail_id': trail_id, 'by': index.stamp['by'], 'through': index.stamp['through']}

  def reindex(self, trail_id: str) -> Reindexed:
    result = self._reindex(trail_id, stale_only=False)
    assert result is not None
    return result

  def reindex_stale(self) -> list[Reindexed]:
    return [
      result
      for trail_id in sorted(self._layout.trail_ids())
      if (result := self._reindex(trail_id, stale_only=True)) is not None
    ]

  def check(self, trail_id: str | None = None) -> list[Checked]:
    checked: list[Checked] = []
    for selected in sorted(self._layout.trail_ids()) if trail_id is None else [trail_id]:
      with self._snapshot(selected, indexed=False) as snapshot:
        checked.append(snapshot.checked())
    return checked
