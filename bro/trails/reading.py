"""Read projected messages, the context calls ran under, and credited calls."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager

from bro.trails.lineage import fork_ancestors
from bro.trails.model import (
  CreditedCall,
  Header,
  InvalidRequest,
  NoProjector,
  RowEntry,
  validate_row_entry,
)
from bro.trails.projectors import (
  Message,
  MessageType,
  Projector,
  StoredTools,
  index_state,
  registry,
)
from bro.trails.store import ROW_PAGE_SIZE, TrailsStore, message_types


def messages(
  store: TrailsStore,
  header: Header,
  *,
  extent: int,
  tail_from: int | None = None,
  types: Iterable[MessageType] | None = None,
) -> list[Message]:
  trail_id = header['id']
  selected = message_types(types)
  try:
    if extent == 0 and registry.get(header['record']) is None:
      store.get_messages(trail_id, limit=1)
    return store.collect_messages(trail_id, extent=extent, tail_from=tail_from, types=selected)
  except NoProjector:
    projector = registry.get(header['record'])
    if projector is None:
      raise

  return [
    event
    for row in store.collect_rows(trail_id, extent=extent, tail_from=tail_from)
    for event in projector.messages(row['step'], row['record'])
    if selected is None or event['type'] in selected
  ]


class MalformedTrail(ValueError):
  pass


def system_prompt_in_force(store: TrailsStore, header: Header, step: int) -> str | None:
  return _in_force(store, header, step, lambda projector: projector.system_prompt)


def tools_in_force(store: TrailsStore, header: Header, step: int) -> list | None:
  tools = _in_force(store, header, step, lambda projector: projector.tools)
  return store.get_tool(tools.sha256) if isinstance(tools, StoredTools) else tools


def _in_force[Value](
  store: TrailsStore,
  header: Header,
  step: int,
  reader: Callable[[Projector], Callable[[Iterable[str]], Value]],
) -> Value:
  """What the trail's conversation had in force at `step`, its fork ancestors included."""
  trail_id, extent, record = header['id'], header['extent'], header['record']
  projector = registry.get(record)
  if projector is None:
    raise NoProjector(record['format'], record['version'])
  if type(step) is not int or not 0 <= step < extent:
    raise InvalidRequest(f'step {step} lies outside the {extent} rows trail {trail_id} holds')
  try:
    return reader(projector)(_records_newest_first(store, header, step, projector))
  except InvalidRequest:
    raise
  except ValueError as error:
    raise MalformedTrail(f'malformed recorded trail {trail_id}: {error}') from error


def _records_newest_first(
  store: TrailsStore, header: Header, step: int, projector: Projector
) -> Iterator[str]:
  for segment, bound in fork_ancestors(header, store.get_trail):
    segment_id, extent = segment['id'], segment['extent']
    if registry.get(segment['record']) is not projector:
      raise ValueError(f'fork ancestor {segment_id} records another format')
    stop = (step if bound is None else bound) + 1
    if stop > extent:
      raise ValueError(f'fork step {stop - 1} lies past the {extent} rows trail {segment_id} holds')
    while stop > 0:
      start = max(0, stop - ROW_PAGE_SIZE)
      for row in reversed(store.collect_rows(segment_id, extent=stop, tail_from=start)):
        yield row['record']
      stop = start


class IncompleteIndexError(ValueError):
  pass


@contextmanager
def credited_calls(
  store: TrailsStore, trail_id: str
) -> Iterator[tuple[Header, Iterator[tuple[int, CreditedCall]]]]:
  with store.index_snapshot(trail_id) as (header, entries):
    extent, index = header['extent'], header['index']
    if (
      index is None
      or index['through'] != extent
      or index_state(index, extent, registry.get(header['record'])) == 'older'
    ):
      raise IncompleteIndexError(
        f'trail {trail_id} has no complete call index through extent {extent}'
      )
    yield header, _credited_calls(trail_id, extent, entries)


def _credited_calls(
  trail_id: str, extent: int, entries: Iterable[tuple[int, RowEntry | None]]
) -> Iterator[tuple[int, CreditedCall]]:
  expected = 0
  for step, entry in entries:
    if expected != step or entry is None or 'usage' in entry:
      raise IncompleteIndexError(f'trail {trail_id} has no credited call index at step {expected}')
    call = validate_row_entry(entry).get('call')
    if call is not None:
      yield step, call
    expected += 1
  if expected != extent:
    raise IncompleteIndexError(
      f'trail {trail_id} has no complete call index through extent {extent}'
    )
