"""settle local recording entries with only the store's record permission."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Optional

from bro.base import log
from bro.trails.record.recording_map import RecordingMap, TrailEntry
from bro.trails.store import AppendConflict, TrailNotFound, TrailsStore


def trail_extent(store: TrailsStore, trail_id: str) -> int:
  """probe the row count without reading a trail."""
  try:
    response = store.append_records(trail_id, 0, [])
  except AppendConflict as conflict:
    extent = conflict.extent
  else:
    extent = response['extent']
  if not isinstance(extent, int) or isinstance(extent, bool) or extent < 0:
    raise RuntimeError(f'extent probe for trail {trail_id} returned invalid extent {extent!r}')
  return extent


@dataclass(frozen=True)
class SettledTrail:
  entry: TrailEntry
  extent: int


def settle_record(
  recording_map: RecordingMap,
  record_id: str,
  store: TrailsStore,
  records: Sequence[str],
) -> Optional[SettledTrail]:
  """find the newest standing entry and how many of its items the store holds."""
  entries = recording_map.records.get(record_id, [])
  while entries:
    entry = entries[-1]
    try:
      extent = trail_extent(store, entry.id)
    except TrailNotFound:
      if entry.restored:
        give_up_record(recording_map, record_id)
        return None
      _drop_last(recording_map, record_id, 'never-started')
      entries = entries[:-1]
      continue
    if extent == 0 and not entry.restored:
      _drop_last(recording_map, record_id, 'empty')
      entries = entries[:-1]
      continue
    held = held_extent(store, entry, extent, records)
    if held is None:
      give_up_record(recording_map, record_id)
      return None
    return SettledTrail(entry, held)
  return None


def held_extent(
  store: TrailsStore, entry: TrailEntry, extent: int, records: Sequence[str]
) -> Optional[int]:
  """the number of mapped items held by a standing entry, or None if it cannot stand."""
  if extent == 0:
    return None
  if entry.restored:
    restored = entry.closed_extent()
    return restored if extent >= restored else None
  return extent if _verify_tail(store, entry, extent, records) else None


def _verify_tail(
  store: TrailsStore, entry: TrailEntry, extent: int, records: Sequence[str]
) -> bool:
  """whether the store's row at the trail's last held step is the record's item
  there, resent as an append the store answers as a duplicate."""
  try:
    item = entry.item_at(extent - 1)
  except IndexError:
    return False
  if item >= len(records):
    return False
  try:
    response = store.append_records(entry.id, extent - 1, [records[item]])
  except AppendConflict:
    return False
  if response.get('duplicate') is not True or response.get('extent') != extent:
    raise RuntimeError(
      f'verification for trail {entry.id} returned no duplicate at extent {extent}'
    )
  return True


def give_up_record(recording_map: RecordingMap, record_id: str) -> None:
  """remove every entry of a record that is no longer what its trails recorded."""
  entries = recording_map.records[record_id]
  recording_map.set_entries(record_id, [])
  for entry in entries:
    log.warning('gave up trail %s while settling record %s', entry.id, record_id)


def _drop_last(recording_map: RecordingMap, record_id: str, condition: str) -> None:
  """remove the record's last entry, whose trail is `condition` and holds no row."""
  *entries, dropped = recording_map.records[record_id]
  recording_map.set_entries(record_id, entries)
  log.info('dropped %s trail %s from record %s', condition, dropped.id, record_id)
