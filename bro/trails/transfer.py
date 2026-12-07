"""Stream trails into and out of store directories."""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, contextmanager
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from bro.trails import directory, importing
from bro.trails.directory import Boundary, StoreDirectory, StoreReader, read_store
from bro.trails.lineage import parents_first
from bro.trails.model import (
  Header,
  InvalidRequest,
  StoredHeader,
  StoredRow,
  TrailCollision,
  TrailDigest,
  tools_sha256,
  validate_exported_header,
  validate_stored_row,
)
from bro.trails.store import (
  Checked,
  ExportSnapshot,
  ImportSealed,
  TrailExtent,
  TrailsStore,
  check_rows,
)
from bro.trails.wire import append_batches


def exported_header(header: Header) -> StoredHeader:
  document = {key: value for key, value in header.items() if key not in ('index', 'search')}
  end = header['end']
  if end is not None and 'inference' in end:
    document['end'] = None
  return validate_exported_header(document)


def _verified_rows(header: StoredHeader, rows: Iterable[StoredRow]) -> Iterator[StoredRow]:
  extent, trail_id = header['extent'], header['id']
  count = 0
  for value in rows:
    row = validate_stored_row(value)
    if count >= extent or row['step'] != count or row['trail_id'] != trail_id:
      raise InvalidRequest(f'invalid source row at {trail_id}/{count}')
    yield row
    count += 1
  if count != extent:
    raise InvalidRequest(f'source extent for {trail_id} is {extent}, found {count} rows')


def write_exported_trail(
  layout: StoreDirectory,
  snapshot: AbstractContextManager[ExportSnapshot],
  get_tool: Callable[[str], list],
) -> TrailExtent:
  with layout.stage_trail() as staging:
    with snapshot as (stored, rows):
      header = validate_exported_header(stored)
      with (staging / 'rows.jsonl').open('xb') as stream:
        length = directory.write_rows(stream, _verified_rows(header, rows))
    for digest in header['tools']:
      tool_list = get_tool(digest)
      if tools_sha256(tool_list) != digest:
        raise InvalidRequest(f'tool list does not match digest {digest}')
      layout.put_tools({digest: tool_list})
    Boundary(header, length).write(staging)
    staging.rename(layout.trail_path(header['id']))
  return {'trail_id': header['id'], 'extent': header['extent']}


@contextmanager
def _planned_snapshot(store: TrailsStore, planned: StoredHeader) -> Iterator[ExportSnapshot]:
  with store.export_snapshot(planned['id']) as (header, rows):
    if header['started_at'] != planned['started_at'] or not importing.same_declaration(
      header, planned
    ):
      raise TrailCollision(planned['id'])
    yield header, rows


def export_trails(
  store: TrailsStore,
  trail_ids: Iterable[str] | None,
  root: Path,
  *,
  jobs: int = 1,
) -> list[TrailExtent]:
  """Export named trails with their fork ancestry, or all trails when ids are omitted."""
  if jobs < 1:
    raise InvalidRequest('jobs must be positive')
  headers = (
    {} if trail_ids is not None else {header['id']: header for header in store.iter_trails()}
  )

  def header_of(trail_id: str) -> Header:
    if trail_id not in headers:
      headers[trail_id] = store.get_trail(trail_id)
    return headers[trail_id]

  def parent_of(trail_id: str) -> str | None:
    header = header_of(trail_id)
    if 'forked_from' not in header:
      return None
    parent = header['forked_from']['trail_id']
    return parent if trail_ids is not None or parent in headers else None

  ordered = list(parents_first(list(headers) if trail_ids is None else trail_ids, parent_of))
  if root.exists() and any(root.iterdir()):
    raise InvalidRequest(f'export destination must be empty: {root}')
  layout = StoreDirectory(root, create=True)

  def copy(trail_id: str) -> TrailExtent:
    planned = exported_header(headers[trail_id])
    return write_exported_trail(layout, _planned_snapshot(store, planned), store.get_tool)

  sorter = TopologicalSorter[str]()
  for trail_id in ordered:
    parent = parent_of(trail_id)
    if parent is None:
      sorter.add(trail_id)
    else:
      sorter.add(trail_id, parent)
  sorter.prepare()
  exported = {result['trail_id']: result for result in _copy_ready(sorter, copy, jobs=jobs)}
  return [exported[trail_id] for trail_id in ordered]


def import_trail(
  store: TrailsStore,
  header: StoredHeader,
  rows: Iterable[StoredRow],
  get_tool: Callable[[str], list],
  *,
  replace: bool = False,
) -> ImportSealed:
  header = validate_exported_header(header)
  trail_id = header['id']
  answer = store.begin_import(header, replace=replace)
  extent = answer['extent']
  if answer['trail_id'] != trail_id or not 0 <= extent <= header['extent']:
    raise ValueError(f'invalid begin import answer for {trail_id}')
  verified = _verified_rows(header, rows)
  digest = TrailDigest()
  for _ in range(extent):
    digest.update(next(verified)['sha256'])
  if digest.hexdigest() != answer['digest']:
    raise TrailCollision(trail_id)
  for tool_digest in header['tools']:
    blob = get_tool(tool_digest)
    try:
      store.import_rows(trail_id, extent, [], tools={tool_digest: blob})
    except TrailCollision:
      if extent != header['extent']:
        raise
      # A sealed trail refuses tool-only appends. Seal below must still prove its rows.
      break

  def remaining() -> Iterator[StoredRow]:
    for row in verified:
      digest.update(row['sha256'])
      yield row

  for batch in append_batches(((row['record'], None) for row in remaining()), extent):
    chunk = batch.records
    appended = store.import_rows(trail_id, extent, chunk)
    extent += len(chunk)
    if appended['extent'] != extent:
      raise ValueError(f'invalid import rows answer for {trail_id}')
  return store.seal_import(trail_id, digest.hexdigest())


def _source_boundary(descriptor: int, trail_id: str) -> Boundary:
  boundary = directory.read_boundary(descriptor)
  header = validate_exported_header(boundary.header)
  if header['id'] != trail_id:
    raise InvalidRequest(f'invalid header id for {trail_id}')
  return Boundary(header, boundary.length)


def _import_dependencies(layout: StoreReader) -> TopologicalSorter[str]:
  graph: dict[str, tuple[str, ...]] = {}
  trail_ids = set(layout.trail_ids())
  for trail_id in sorted(trail_ids):
    with layout.open_trail(trail_id) as descriptor:
      header = _source_boundary(descriptor, trail_id).header
    parent = importing.import_parent(header)
    graph[trail_id] = (parent,) if parent is not None and parent in trail_ids else ()
  sorter = TopologicalSorter(graph)
  try:
    sorter.prepare()
  except CycleError as error:
    raise InvalidRequest(f'fork ancestry cycles through {", ".join(error.args[1])}') from error
  return sorter


def import_layout(
  root: Path | int, store: TrailsStore, *, jobs: int = 1, replace: bool = False
) -> list[ImportSealed]:
  if jobs < 1:
    raise InvalidRequest('jobs must be positive')
  with read_store(root) as layout:
    return _import_store(layout, store, jobs=jobs, replace=replace)


def _import_store(
  layout: StoreReader, store: TrailsStore, *, jobs: int, replace: bool
) -> list[ImportSealed]:
  sorter = _import_dependencies(layout)

  def copy(trail_id: str) -> ImportSealed:
    with layout.open_trail(trail_id) as descriptor:
      boundary = _source_boundary(descriptor, trail_id)
      with directory.open_file(descriptor, 'rows.jsonl') as stream:
        rows = directory.read_rows(stream, boundary.length, verify_digest=False)
        return import_trail(store, boundary.header, rows, layout.get_tool, replace=replace)

  return list(_copy_ready(sorter, copy, jobs=jobs))


def _copy_ready[Result](
  sorter: TopologicalSorter[str], copy: Callable[[str], Result], *, jobs: int
) -> Iterator[Result]:
  ready = deque(sorter.get_ready())
  pending: dict[Future[Result], str] = {}
  with ThreadPoolExecutor(max_workers=jobs) as executor:
    while sorter.is_active():
      while ready and len(pending) < jobs:
        trail_id = ready.popleft()
        pending[executor.submit(copy, trail_id)] = trail_id
      completed, _ = wait(pending, return_when=FIRST_COMPLETED)
      for future in completed:
        trail_id = pending.pop(future)
        yield future.result()
        sorter.done(trail_id)
      ready.extend(sorter.get_ready())


def check_layout(root: Path, trail_ids: Iterable[str] | None = None) -> list[Checked]:
  layout = StoreDirectory(root)
  results: list[Checked] = []
  for trail_id in sorted(layout.trail_ids()) if trail_ids is None else trail_ids:
    with layout.open_trail(trail_id) as descriptor:
      boundary = _source_boundary(descriptor, trail_id)
      with directory.open_file(descriptor, 'rows.jsonl') as stream:
        results.append(
          check_rows(
            trail_id,
            boundary.header['extent'],
            directory.read_rows(stream, boundary.length, verify_digest=False),
          )
        )
  return results
