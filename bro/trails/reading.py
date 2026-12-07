"""Read projected messages and credited calls."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from bro.trails.model import CreditedCall, Header, NoProjector, RowEntry, validate_row_entry
from bro.trails.projectors import Message, MessageType, index_state, registry
from bro.trails.store import TrailsStore, message_types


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
