import json
from datetime import UTC, datetime
from pathlib import Path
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


def keep_earlier_index(trail_directory: Path) -> None:
  fold_path = trail_directory / 'fold.json'
  fold = json.loads(fold_path.read_bytes())
  format_name, _, revision = fold['by'].partition('@')
  fold['by'] = f'{format_name}@{int(revision) - 1}'
  for entry in fold['rows']:
    call = entry.pop('call', None)
    if call is not None:
      entry['usage'] = call['usage']
  (trail_directory / 'index.json').write_text(json.dumps(fold))
  fold_path.unlink()
