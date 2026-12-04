"""Fixture-driven recording and projection checks against a running server."""

import json
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from bro.base import log
from bro.base.lulid import lulid


def _request(base_url: str, token: str, path: str, payload: dict | None, status: int) -> dict:
  data = None if payload is None else json.dumps(payload).encode()
  request = Request(
    base_url + path,
    data=data,
    headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
  )
  with urlopen(request, timeout=10) as response:
    assert response.status == status, (path, response.status, status)
    return json.load(response)


def verify(base_url: str, token: str, fixtures: Path) -> None:
  for case in json.loads(fixtures.read_text()):
    trail_id = lulid()
    record = case['record']
    request = {
      'id': trail_id,
      'run': {
        'harness': record['format'],
        'version': 'image-probe',
        'bro': 'image-probe',
        'hold': 'unattended',
        'interactive': False,
        'surface': 'ask',
        'recipe': {'provider': 'fixture', 'model': 'fixture-model'},
      },
      'record': {**record, 'id': trail_id},
    }
    records = case['records']
    created = _request(base_url, token, '/v2/trails', request, 201)
    assert created['created'] is True
    path = f'/v2/trails/{trail_id}'
    appended = _request(base_url, token, path + '/rows', {'offset': 0, 'records': records}, 200)
    assert appended['extent'] == len(records)
    assert [
      row['record'] for row in _request(base_url, token, path + '/rows', None, 200)['rows']
    ] == records
    messages = _request(base_url, token, path + '/messages', None, 200)['messages']
    assert [message['type'] for message in messages] == case['expected_types'], messages
    replies = [message['content'] for message in messages if message['type'] == 'assistant']
    assert replies == [case['reply']], messages
    log.info('%s: v2 recording and projection checks passed', case['name'])


if __name__ == '__main__':
  verify(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
