"""Read a bounded message snapshot, projecting it locally when needed."""

from collections.abc import Iterable

from bro.trails.model import Header, NoProjector
from bro.trails.projectors import Message, MessageType, empty_fold, registry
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

  start = 0 if tail_from is None else tail_from
  fold = empty_fold()
  result: list[Message] = []
  for row in store.collect_rows(trail_id, extent=extent):
    step, record = row['step'], row['record']
    fold, entry = projector.fold(fold, step, record)
    if step >= start:
      result.extend(
        event
        for event in projector.messages(step, record, entry)
        if selected is None or event['type'] in selected
      )
  return result
