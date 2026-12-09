from bro.claude.transcripts import RECORD_FORMAT, RECORD_VERSION
from bro.trails.history import HistoryRow, HistoryTrail
from bro.trails.model import SCHEMA, Edge, Header

_STARTED = '2026-12-01T10:00:00.000Z'


def history_trail(trail_id: str, *records: str, edge: Edge | None = None) -> HistoryTrail:
  """a Claude trail as a history holds it, its rows being `records`."""
  header = Header(
    id=trail_id,
    schema=SCHEMA,
    record={'format': RECORD_FORMAT, 'version': RECORD_VERSION, 'id': f'session-of-{trail_id}'},
    run={'harness': 'claude', 'interactive': True, 'surface': 'ride'},
    started_at=_STARTED,
    last_alive_at=_STARTED,
    end=None,
    extent=len(records),
    index=None,
    search=None,
    tools=[],
  )
  if edge is not None:
    header['forked_from'] = edge
  rows = tuple(HistoryRow(step, record) for step, record in enumerate(records))
  return HistoryTrail(header, rows, {})
