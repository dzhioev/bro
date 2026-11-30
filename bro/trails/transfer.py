"""Stream trails into and out of store directories."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from bro.trails import directory, importing
from bro.trails.directory import Boundary, StoreDirectory
from bro.trails.lineage import parents_first
from bro.trails.model import (
  Header,
  InvalidRequest,
  StoredHeader,
  StoredRow,
  TrailCollision,
  TrailDigest,
  canonical_json_bytes,
  tools_sha256,
  validate_exported_header,
  validate_stored_row,
)
from bro.trails.store import ExportSnapshot, ImportSealed, TrailExtent, TrailsStore

IMPORT_CHUNK_ROWS = 100
IMPORT_CHUNK_BYTES = 8 * 1024 * 1024


def exported_header(header: Header) -> StoredHeader:
  document = {key: value for key, value in header.items() if key != 'index'}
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
) -> list[TrailExtent]:
  """Export named trails with their fork ancestry, or all trails when ids are omitted."""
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
  exported: list[TrailExtent] = []
  for trail_id in ordered:
    planned = exported_header(header_of(trail_id))
    exported.append(write_exported_trail(layout, _planned_snapshot(store, planned), store.get_tool))
  return exported


def _record_chunks(rows: Iterable[StoredRow]) -> Iterator[list[str]]:
  chunk: list[str] = []
  size = 0
  for row in rows:
    record = row['record']
    encoded_size = len(canonical_json_bytes(record)) + 1
    if chunk and (len(chunk) >= IMPORT_CHUNK_ROWS or size + encoded_size > IMPORT_CHUNK_BYTES):
      yield chunk
      chunk = []
      size = 0
    chunk.append(record)
    size += encoded_size
  if chunk:
    yield chunk


def import_trail(
  store: TrailsStore,
  header: StoredHeader,
  rows: Iterable[StoredRow],
  get_tool: Callable[[str], list],
) -> ImportSealed:
  header = validate_exported_header(header)
  trail_id = header['id']
  answer = store.begin_import(header)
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

  for chunk in _record_chunks(remaining()):
    appended = store.import_rows(trail_id, extent, chunk)
    extent += len(chunk)
    if appended['extent'] != extent:
      raise ValueError(f'invalid import rows answer for {trail_id}')
  return store.seal_import(trail_id, digest.hexdigest())


def import_layout(root: Path, store: TrailsStore) -> list[ImportSealed]:
  layout = StoreDirectory(root)
  headers: dict[str, StoredHeader] = {}
  for trail_id in layout.trail_ids():
    with layout.open_trail(trail_id) as descriptor:
      header = validate_exported_header(directory.read_boundary(descriptor).header)
    if header['id'] != trail_id:
      raise InvalidRequest(f'invalid header id for {trail_id}')
    headers[trail_id] = header

  def parent_of(trail_id: str) -> str | None:
    header = headers[trail_id]
    if 'forked_from' not in header:
      return None
    parent = header['forked_from']['trail_id']
    return parent if parent in headers else None

  imported: list[ImportSealed] = []
  for trail_id in parents_first(sorted(headers), parent_of):
    with layout.open_trail(trail_id) as descriptor:
      boundary = directory.read_boundary(descriptor)
      with directory.open_file(descriptor, 'rows.jsonl') as stream:
        rows = directory.read_rows(stream, boundary.length, verify_digest=False)
        imported.append(import_trail(store, boundary.header, rows, layout.get_tool))
  return imported
