"""Fixture-driven recording and projection checks against a running server."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bro.base import log
from bro.base.lulid import lulid
from bro.base.spawn import console_script
from bro.trails.transition_file import encode


def _request(base_url: str, token: str, path: str, payload: dict | None, status: int) -> dict:
  data = None if payload is None else json.dumps(payload).encode()
  request = Request(
    base_url + path,
    data=data,
    headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
  )
  try:
    response = urlopen(request, timeout=10)
  except HTTPError as error:
    with error:
      assert error.code == status, (path, error.code, status, error.read())
      return json.load(error)
  with response:
    assert response.status == status, (path, response.status, status)
    return json.load(response)


def verify_legacy(base_url: str, token: str, fixtures: Path) -> None:
  def request(path: str, payload: dict | None = None, *, status: int = 200) -> dict:
    return _request(base_url, token, path, payload, status)

  for case in json.loads(fixtures.read_text()):
    created = request('/v1/trails', case['start'], status=201)
    assert created['created'] is True
    if 'id' in case['start']:
      repeated = request('/v1/trails', case['start'])
      assert repeated == {**created, 'created': False}, repeated
    path = f'/v1/trails/{created["id"]}'
    appended = request(path + '/records', {'offset': created['extent'], 'records': case['records']})
    assert appended['appended'] == len(case['records']), case['name']
    assert appended['extent'] == created['extent'] + len(case['records']), case['name']
    if 'id' in case['start']:
      repeated = request('/v1/trails', case['start'])
      assert repeated['extent'] == appended['extent'], repeated
      assert repeated['created'] is False, repeated
    if 'fork_kind' in case:
      edge = {'trail_id': created['id'], 'step_id': 0, 'kind': case['fork_kind']}
      child = request(
        '/v1/trails', {**case['start'], 'id': lulid(), 'forked_from': edge}, status=201
      )
      header = request(f'/v1/trails/{child["id"]}')
      assert header['forked_from'] == edge, header
    messages = request(path + '/messages')['messages']
    assert [message['type'] for message in messages] == case['expected_types'], messages
    assistant = [message for message in messages if message['type'] == 'assistant']
    assert assistant[0]['content'] == case['reply'], assistant
    assert assistant[0]['terminal'] is True, assistant
    log.info('%s: recording and projection checks passed', case['name'])


def verify_current(base_url: str, token: str, fixtures: Path) -> None:
  cases = json.loads(fixtures.read_text())
  for case in cases:
    start = case['start']
    harness = start['harness']
    trail_id = lulid()
    run = {
      key: start[key] for key in ('harness', 'version', 'bro', 'hold', 'interactive', 'surface')
    }
    recipe = {'type': 'fixture', 'model': f'fixture-{harness}'}
    run['recipe'] = recipe
    request = {
      'id': trail_id,
      'run': run,
      'record': {'format': harness, 'version': 2 if harness == 'bro' else 1, 'id': trail_id},
    }
    records = [*start['body']['records'], *case['records']]
    if harness == 'bro':
      lines = []
      for record in records:
        if 'run_log' in record:
          record = json.loads(record['body'])
        if record['kind'] == 'llm_call':
          record.setdefault('wire', 'responses')
        line = {'at': '2026-11-14T21:00:00.000000Z', **record, 'session_at': 0}
        lines.append(json.dumps(line))
      records = lines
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
    listed = _request(
      base_url, token, '/v2/list', {'provider': recipe['type'], 'model': recipe['model']}, 200
    )
    assert trail_id in {header['id'] for header in listed['trails']}, listed
    page = _request(
      base_url,
      token,
      '/v2/search',
      {'query': {'pattern': case['reply'], 'trails': [trail_id], 'types': 'assistant'}},
      200,
    )
    [hit] = page['hits']
    assert (hit['trail_id'], hit['step']) == (trail_id, case['reply_step']), page
    assert [line['text'] for line in hit['lines'] if line['match']] == replies, page
    assert page['next'] is None and page['coverage']['current'] == 1, page
    log.info('%s: v2 recording, projection, listing and search checks passed', case['name'])

  report = _request(base_url, token, '/v2/index', None, 200)
  for kind in ('index', 'search'):
    assert report[kind]['current'] == len(cases), report
    assert all(count == 0 for state, count in report[kind].items() if state != 'current'), report
  log.info('v2 index coverage checks passed')


def cutover(base_url: str, token: str) -> None:
  with TemporaryDirectory() as directory:
    store = Path(directory)
    (store / 'creds').mkdir()
    (store / 'creds/trails.cred').write_text(json.dumps({'base_url': base_url, 'token': token}))
    transition = store / 'transition.json'
    transition.write_bytes(encode({'starts': {}, 'pointers': {}}))
    environment = {**os.environ, 'BRO_STORE': directory}
    states = [
      (['freeze'], {'frozen': True, 'serving': 'legacy', 'final': False}),
      (['cutover', str(transition)], {'frozen': True, 'serving': 'postgres', 'final': False}),
      (['unfreeze'], {'frozen': False, 'serving': 'postgres', 'final': True}),
    ]
    for command, expected in states:
      result = subprocess.run(
        [console_script('trails'), *command], env=environment, check=True, stdout=subprocess.PIPE
      )
      assert json.loads(result.stdout) == expected, result.stdout


def verify(base_url: str, token: str, fixtures: Path) -> None:
  verify_legacy(base_url, token, fixtures)
  cutover(base_url, token)
  _request(base_url, token, '/v1/trails', None, 410)
  verify_current(base_url, token, fixtures)


if __name__ == '__main__':
  verify(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
