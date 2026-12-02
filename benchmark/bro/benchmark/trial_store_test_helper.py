import json
from datetime import UTC, datetime
from typing import Any

from bro.base.lulid import lulid
from bro.trails.model import CallPointer, Edge, StartRequest, TrailPointer, timestamp
from bro.trails.store import TrailsStore


def record_trial(
  store: TrailsStore,
  steps: list[dict[str, Any]],
  *,
  recipe: dict[str, Any],
  bro: str = 'dev',
  summoned_by: TrailPointer | CallPointer | None = None,
  forked_from: Edge | None = None,
) -> str:
  trail_id = lulid()
  request = StartRequest(
    id=trail_id,
    record={'format': 'bro', 'version': 2, 'id': trail_id},
    run={
      'harness': 'bro',
      'bro': bro,
      'version': 'test',
      'hold': 'unattended',
      'recipe': recipe,
      'interactive': False,
      'surface': 'ride',
    },
  )
  if summoned_by is not None:
    request['summoned_by'] = summoned_by
  if forked_from is not None:
    request['forked_from'] = forked_from
  store.start_trail(request)
  at = timestamp(datetime.now(UTC))
  rows = [{'kind': 'system_prompt', 'body': 'You are a bro.'}, *steps]
  store.append_records(trail_id, 0, [json.dumps({'at': at, **row}) for row in rows])
  store.end_trail(trail_id, 'ok')
  return trail_id
