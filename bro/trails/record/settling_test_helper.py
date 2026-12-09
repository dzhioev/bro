from datetime import UTC, datetime

from bro.trails.model import SCHEMA, Declared, StoredHeader, record_sha256, timestamp, trail_sha256
from bro.trails.store import TrailsStore


def import_trail(
  store: TrailsStore, trail_id: str, declaration: Declared, records: list[str]
) -> None:
  at = timestamp(datetime(2026, 1, 1, tzinfo=UTC))
  header: StoredHeader = {
    **declaration,
    'id': trail_id,
    'schema': SCHEMA,
    'started_at': at,
    'last_alive_at': at,
    'extent': len(records),
    'end': {'at': at, 'reason': 'ok'},
    'tools': [],
  }
  store.begin_import(header)
  store.import_rows(trail_id, 0, records)
  store.seal_import(trail_id, trail_sha256(record_sha256(record) for record in records))
