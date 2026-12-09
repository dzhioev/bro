"""The bounded fork chain of a trail, with its record texts and tool lists."""

from dataclasses import dataclass

from bro.trails.model import Header, PermissionDenied, ToolNotFound, TrailNotFound
from bro.trails.store import ROW_PAGE_SIZE, TrailsStore


class HistoryError(ValueError):
  """A trail history that cannot be read in full."""


@dataclass(frozen=True)
class HistoryRow:
  step: int
  record: str


@dataclass(frozen=True)
class HistoryTrail:
  header: Header
  rows: tuple[HistoryRow, ...]
  tools: dict[str, list]


type History = tuple[HistoryTrail, ...]


def _denied(trail_id: str, store_name: str) -> HistoryError:
  return HistoryError(
    f'cannot read trail {trail_id} from {store_name}: the trails token lacks the read permission'
  )


def _not_found(trail_id: str, store_name: str) -> HistoryError:
  return HistoryError(f'trail {trail_id} not found in {store_name}')


def _header(store: TrailsStore, trail_id: str, store_name: str) -> Header:
  try:
    header = store.get_trail(trail_id)
  except PermissionDenied as error:
    raise _denied(trail_id, store_name) from error
  if header['id'] != trail_id:
    raise HistoryError(f'lookup for trail {trail_id} in {store_name} returned {header["id"]}')
  return header


def _require_not_importing(header: Header, store_name: str) -> None:
  if 'importing' in header:
    raise HistoryError(
      f'trail {header["id"]} is being imported into {store_name}: continue it once the import is sealed'
    )


def read_history_header(store: TrailsStore, trail_id: str, *, store_name: str) -> Header:
  try:
    return _header(store, trail_id, store_name)
  except TrailNotFound as error:
    raise _not_found(trail_id, store_name) from error


def read_history(
  store: TrailsStore, header: Header, *, store_name: str, at: int | None = None
) -> History:
  """Read the history root first, reusing the header read by `read_history_header`."""
  if at is not None and type(at) is not int:
    raise HistoryError('step must be an integer')
  trail_id, extent = header['id'], header['extent']
  ancestors = _ancestor_bounds(store, header, store_name)
  if extent == 0:
    if (edge := header.get('forked_from')) is None:
      raise HistoryError(f'trail {trail_id} holds no row to continue from')
    parent, step = edge['trail_id'], edge['step']
    raise HistoryError(
      f'trail {trail_id} holds no row: it forks from step {step} of trail {parent}, '
      f'which --from-trail {parent} --at {step} continues'
    )
  if at is not None and not 0 <= at < extent:
    raise HistoryError(f'trail {trail_id} holds no step {at}: it holds {extent} rows')

  chain = [(header, extent if at is None else at + 1), *ancestors]
  return tuple(_read_trail(store, segment, count, store_name) for segment, count in reversed(chain))


def _ancestor_bounds(
  store: TrailsStore, header: Header, store_name: str
) -> list[tuple[Header, int]]:
  _require_not_importing(header, store_name)
  trail_id = header['id']
  ancestors = []
  seen = {trail_id}
  while (edge := header.get('forked_from')) is not None:
    parent, step = edge['trail_id'], edge['step']
    if parent in seen:
      raise HistoryError(f'the chain of trail {trail_id} returns to trail {parent}')
    fork = f'trail {header["id"]} forks from step {step} of trail {parent}, which'
    try:
      header = _header(store, parent, store_name)
    except TrailNotFound as error:
      raise HistoryError(f'{fork} {store_name} does not hold') from error
    _require_not_importing(header, store_name)
    if step >= header['extent']:
      raise HistoryError(f'{fork} holds {header["extent"]} rows')
    seen.add(parent)
    ancestors.append((header, step + 1))
  return ancestors


def _read_trail(store: TrailsStore, header: Header, count: int, store_name: str) -> HistoryTrail:
  trail_id = header['id']
  rows: list[HistoryRow] = []
  try:
    while len(rows) < count:
      start = len(rows)
      limit = min(ROW_PAGE_SIZE, count - start)
      page = store.get_rows(trail_id, after=start - 1 if start else None, limit=limit)
      if len(page['rows']) > limit:
        raise HistoryError(f'trail {trail_id} in {store_name} returned more than {limit} rows')
      for step, row in enumerate(page['rows'], start):
        if row['trail_id'] != trail_id or row['step'] != step:
          raise HistoryError(
            f'trail {trail_id} in {store_name} did not return its row at step {step}'
          )
        rows.append(HistoryRow(step, row['record']))
      if not page['rows'] or page['next'] is None:
        break
    if len(rows) != count:
      raise HistoryError(
        f'trail {trail_id} in {store_name} returned {len(rows)} rows, expected {count}'
      )
    tools = {digest: store.get_tool(digest) for digest in header['tools']}
  except TrailNotFound as error:
    raise _not_found(trail_id, store_name) from error
  except PermissionDenied as error:
    raise _denied(trail_id, store_name) from error
  except ToolNotFound as error:
    raise HistoryError(
      f'trail {trail_id} in {store_name} references missing tool list {error.digest}'
    ) from error
  return HistoryTrail(header, tuple(rows), tools)
