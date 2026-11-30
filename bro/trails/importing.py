"""Import identity, append admission, and sealing shared by stores."""

from collections.abc import Callable, Iterable

from bro.trails.model import (
  AppendConflict,
  ImportMark,
  InvalidRequest,
  StoredHeader,
  StoredRow,
  TrailCollision,
  canonical_json_bytes,
  declared_members,
  is_sha256,
  validate_exported_header,
)
from bro.trails.store import Appended, Checked, ImportSealed, ImportStarted, duplicate_append


def import_mark(header: StoredHeader) -> ImportMark:
  return {'extent': header['extent'], 'end': header['end'], 'tools': header['tools']}


def begin_header(value: object) -> StoredHeader:
  header = validate_exported_header(value)
  return {**header, 'extent': 0, 'end': None, 'tools': [], 'importing': import_mark(header)}


def import_parent(header: StoredHeader) -> str | None:
  if 'forked_from' not in header:
    return None
  parent = header['forked_from']['trail_id']
  if parent == header['id']:
    raise InvalidRequest(f'import parent points to the trail itself: {parent}')
  return parent


def same_declaration(left: StoredHeader, right: StoredHeader) -> bool:
  return canonical_json_bytes(declared_members(left)) == canonical_json_bytes(
    declared_members(right)
  )


def require_same_import(stored: StoredHeader, source: StoredHeader) -> None:
  if 'importing' not in source:
    raise ValueError('source header has no import mark')
  recorded = stored['importing'] if 'importing' in stored else import_mark(stored)
  if (
    not same_declaration(stored, source)
    or stored['started_at'] != source['started_at']
    or recorded != source['importing']
  ):
    raise TrailCollision(stored['id'])


def begin_answer(header: StoredHeader, checked: Checked, *, created: bool) -> ImportStarted:
  if not checked['ok']:
    raise TrailCollision(header['id'])
  return {
    'trail_id': header['id'],
    'extent': header['extent'],
    'digest': checked['digest'],
    'created': created,
  }


def import_append(
  header: StoredHeader,
  offset: int,
  rows: list[StoredRow],
  stored_digests: Callable[[int], Iterable[str]],
) -> Appended | None:
  extent = header['extent']
  if 'importing' not in header:
    try:
      return duplicate_append(offset, extent, rows, stored_digests)
    except AppendConflict as error:
      raise TrailCollision(header['id']) from error
  if offset == extent:
    if extent + len(rows) > header['importing']['extent']:
      raise TrailCollision(header['id'])
    return None
  return duplicate_append(offset, extent, rows, stored_digests)


def require_digest(digest: str) -> None:
  if not is_sha256(digest):
    raise InvalidRequest('expected a lowercase sha256 digest')


def seal_header(header: StoredHeader, digest: str, checked: Checked) -> StoredHeader | None:
  if not checked['ok'] or checked['digest'] != digest:
    raise TrailCollision(header['id'])
  if 'importing' not in header:
    return None
  mark = header['importing']
  if header['extent'] != mark['extent'] or not set(mark['tools']) <= set(header['tools']):
    raise InvalidRequest(f'incomplete import: {header["id"]}')
  sealed: StoredHeader = {**header, 'end': mark['end'], 'tools': mark['tools']}
  del sealed['importing']
  return sealed


def seal_answer(header: StoredHeader, *, duplicate: bool) -> ImportSealed:
  answer: ImportSealed = {'trail_id': header['id'], 'extent': header['extent']}
  if duplicate:
    answer['duplicate'] = True
  return answer
