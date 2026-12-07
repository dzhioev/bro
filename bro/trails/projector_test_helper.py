import json
from typing import Any

from bro.trails.legacy.backends import TrailFormat
from bro.trails.legacy.rows import AggregateState, build_rows, project_messages
from bro.trails.model import RowEntry, StoredRow, record_sha256
from bro.trails.projectors import Projector, fold_rows


def _legacy_message(event: dict, *, has_time: bool) -> dict:
  source = event['source']
  return _without_harness_raw(
    {
      **event,
      'ts': event['ts'] if has_time else None,
      'source': {'step': source['step_id'], 'index': source['index']},
    }
  )


def _without_harness_raw(event: dict) -> dict:
  return {
    key: value for key, value in event.items() if key != 'raw' or event['type'] != 'harness_event'
  }


def assert_legacy_parity(
  projector: Projector,
  legacy: TrailFormat,
  payloads: list[Any],
  *,
  time_field: str,
) -> None:
  state = AggregateState.replaying({}, legacy)
  rows = build_rows(
    trail_id='fixture',
    offset=0,
    payloads=payloads,
    trail_format=legacy,
    default_timestamp='2026-11-18T10:00:00.000000Z',
    state=state,
    seen_billing_keys=set(),
  )
  records = [row['body'] for row in rows]
  entries: list[RowEntry] = []
  index = fold_rows(
    projector,
    (
      StoredRow(trail_id='fixture', step=step, record=record, sha256=record_sha256(record))
      for step, record in enumerate(records)
    ),
    emit_entry=lambda step, entry: entries.append(entry),
  )
  assert index['usage'] == state.usage
  assert index['kinds'] == state.counts
  assert index['turns'] == state.turn_count
  assert index.get('subject') == state.subject
  for step, (row, record, entry) in enumerate(zip(rows, records, entries, strict=True)):
    at = json.loads(record).get(time_field)
    assert entry['ts'] == at
    assert entry['kind'] == row['kind']
    assert entry.get('call', {}).get('usage') == row.get('usage')
    messages = projector.messages(step, record)
    assert {event['type'] for event in messages} <= projector.message_types
    assert [
      _without_harness_raw(dict(event)) for event in messages if event['type'] != 'llm_call'
    ] == [
      _legacy_message(event, has_time=at is not None)
      for event in project_messages(legacy, [row])
      if event['type'] != 'llm_call'
    ]
