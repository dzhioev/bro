import asyncio
import gzip
import http.client
import json
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event

import pytest
from aiohttp import web

from bro.base import retry
from bro.trails.contract_test_helper import Projection, start_request
from bro.trails.legacy.local import LocalStore as LegacyLocalStore
from bro.trails.local import LocalStore
from bro.trails.model import (
  InvalidRequest,
  NoProjector,
  PermissionDenied,
  TrailHasForks,
  TransientUnavailable,
  record_sha256,
  tools_sha256,
  trail_sha256,
)
from bro.trails.network import HTTPStatusError, NetworkStore
from bro.trails.server import v2
from bro.trails.server.auth import Permission
from bro.trails.server.loopback_test_helper import (
  ALL_PERMISSIONS,
  http_connection as _connection,
  http_request as _request,
  serve,
  serve_store,
)
from bro.trails.server.server import create_app
from bro.trails.store import build_store
from bro.trails.transfer import exported_header
from bro.trails.wire import APPEND_MAX_BYTES


@pytest.mark.parametrize(
  ('method', 'path', 'permission'),
  [
    ('POST', '/v2/trails', 'write'),
    ('POST', '/v2/list', 'read'),
    ('POST', '/v2/search', 'read'),
    ('GET', '/v2/trails/{id}', 'read'),
    ('POST', '/v2/trails/{id}/rows', 'write'),
    ('GET', '/v2/trails/{id}/rows', 'read'),
    ('GET', '/v2/trails/{id}/rows/0', 'read'),
    ('GET', '/v2/trails/{id}/messages', 'read'),
    ('POST', '/v2/trails/{id}/end', 'write'),
    ('POST', '/v2/trails/{id}/keepalive', 'write'),
    ('GET', '/v2/tools/{digest}', 'read'),
    ('POST', '/v2/admin/trails/{id}/import', 'admin'),
    ('POST', '/v2/admin/trails/{id}/import/rows', 'admin'),
    ('POST', '/v2/admin/trails/{id}/import/seal', 'admin'),
    ('DELETE', '/v2/admin/trails/{id}', 'admin'),
    ('POST', '/v2/admin/trails/{id}/rebuild', 'admin'),
    ('POST', '/v2/admin/check', 'admin'),
  ],
)
def test_route_requires_its_own_permission(tmp_path, method, path, permission) -> None:
  path = path.format(id=start_request()['id'], digest=tools_sha256([]))
  with serve_store(LocalStore(tmp_path)) as url, _connection(url) as connection:
    for token in ('unknown', *(permission.value for permission in Permission)):
      with _request(connection, method, path, token=token, payload={}) as response:
        response.read()
        if token == permission:
          assert response.status not in (401, 403, 405, 500)
        else:
          assert response.status == (401 if token == 'unknown' else 403)


def test_old_listing_route_no_longer_lists(tmp_path: Path) -> None:
  with serve_store(LocalStore(tmp_path)) as url, _connection(url) as connection:
    with _request(connection, 'GET', '/v2/trails', token='read') as response:
      assert response.status == 405


@pytest.mark.parametrize(
  'payload',
  [
    {'since': '2026'},
    {'limit': '1'},
    {'model': ['v1']},
    {'harness': 'fixture,'},
    {'start': '2026', 'end': '2026-01-01'},
  ],
)
def test_list_route_rejects_invalid_json_fields(tmp_path: Path, payload: dict) -> None:
  with serve_store(LocalStore(tmp_path)) as url, _connection(url) as connection:
    with _request(connection, 'POST', '/v2/list', token='read', payload=payload) as response:
      assert response.status == 400
      assert json.loads(response.read())['error']


def test_admin_token_imports_without_recording_permission(tmp_path) -> None:
  request = start_request()
  trail_id = request['id']
  record = 'imported record'
  digest = trail_sha256([record_sha256(record)])
  with LocalStore(tmp_path / 'source') as source:
    source.start_trail(request)
    source.append_records(trail_id, 0, [record])
    header = exported_header(source.get_trail(trail_id))
  destination = LocalStore(tmp_path / 'destination')
  with serve_store(destination) as url, NetworkStore(url, 'admin') as client:
    assert client.begin_import(header)['created']
    assert client.import_rows(trail_id, 0, [record])['appended'] == 1
    assert client.seal_import(trail_id, digest) == {'trail_id': trail_id, 'extent': 1}
    assert client.check(trail_id) == [
      {'trail_id': trail_id, 'extent': 1, 'digest': digest, 'ok': True}
    ]


def test_api_versions_serve_independent_stores_and_health_is_public(tmp_path) -> None:
  legacy = LegacyLocalStore(tmp_path / 'legacy')
  request = start_request()
  with (
    serve_store(LocalStore(tmp_path / 'current'), legacy=legacy) as url,
    _connection(url) as connection,
  ):
    with _request(connection, 'POST', '/v2/trails', payload=request) as response:
      assert response.status == 201
      assert json.loads(response.read())['created']
    with _request(connection, 'POST', '/v2/trails', payload=request) as response:
      assert response.status == 200
      assert not json.loads(response.read())['created']
    with _request(connection, 'GET', f'/v1/trails/{request["id"]}') as response:
      assert response.status == 404
    with _request(connection, 'GET', '/health', token='unknown') as response:
      assert response.status == 200
      assert json.loads(response.read()) == {'status': 'ok'}
  with serve(create_app(legacy, None)) as url, _connection(url) as connection:
    with _request(connection, 'POST', '/v2/list', payload={}) as response:
      assert response.status == 404


def test_no_projector_and_transient_errors_use_their_plain_statuses(tmp_path, monkeypatch) -> None:
  store = LocalStore(tmp_path)
  request = start_request()
  trail_id = request['id']
  store.start_trail(request)
  store.append_records(trail_id, 0, ['no projector'])

  def busy(_: str) -> None:
    raise TransientUnavailable('store is frozen')

  monkeypatch.setattr(store, 'keepalive', busy)
  with serve_store(store) as url, _connection(url) as connection:
    with _request(connection, 'GET', f'/v2/trails/{trail_id}/messages') as response:
      assert response.status == 501
      assert json.loads(response.read()) == {
        'error': 'no projector for fixture record version 1',
        'format': 'fixture',
        'version': 1,
      }
    with _request(connection, 'POST', f'/v2/trails/{trail_id}/keepalive') as response:
      assert response.status == 503
      assert json.loads(response.read()) == {'error': 'store is frozen'}


def test_long_route_rejects_malformed_requests_before_starting(tmp_path, monkeypatch) -> None:
  store = LocalStore(tmp_path)

  def unexpected(*args, **kwargs):
    pytest.fail('malformed request reached the store')

  monkeypatch.setattr(store, 'check', unexpected)
  monkeypatch.setattr(store, 'begin_import', unexpected)
  monkeypatch.setattr(store, 'seal_import', unexpected)
  with serve_store(store) as url, _connection(url) as connection:
    trail = '/v2/admin/trails/' + start_request()['id']
    for path, payload in (
      ('/v2/admin/check', []),
      (trail + '/import', {'header': {}}),
      (trail + '/import/seal', {'digest': 0}),
    ):
      with _request(connection, 'POST', path, payload=payload) as response:
        assert response.status == 400
        assert isinstance(json.loads(response.read())['error'], str)
    connection.request('POST', '/v2/admin/check', b'{', {'Authorization': 'Bearer all'})
    with connection.getresponse() as response:
      assert response.status == 400
      assert json.loads(response.read()) == {'error': 'invalid json'}


@pytest.mark.parametrize('backend', [{}, {'backend': 'service'}], ids=['implicit', 'explicit'])
def test_gzip_both_directions(tmp_path, monkeypatch, backend) -> None:
  store = LocalStore(tmp_path)
  request = start_request()
  trail_id = request['id']
  record = 'λ' * (1024 * 1024)
  small = 'a'
  sent: list[tuple[str | None, bytes | None]] = []
  original = http.client.HTTPConnection.request

  def observe(connection, method, url, body=None, headers=None, **options):
    sent.append((headers.get('Content-Encoding') if headers else None, body))
    return original(connection, method, url, body, headers or {}, **options)

  with (
    serve_store(store) as url,
    build_store({**backend, 'base_url': url, 'token': ALL_PERMISSIONS}) as client,
  ):
    client.start_trail(request)
    with monkeypatch.context() as patch:
      patch.setattr(http.client.HTTPConnection, 'request', observe)
      client.append_records(trail_id, 0, [small])
      client.append_records(trail_id, 1, [record] * 3)
    assert sent[0][0] is None
    encoding, body = sent[1]
    assert encoding == 'gzip' and body is not None
    decoded = gzip.decompress(body)
    assert len(decoded) < APPEND_MAX_BYTES
    assert json.loads(decoded)['records'] == [record] * 3
    assert client.get_row(trail_id, 1)['record'] == record
    with _connection(url) as connection:
      path = f'/v2/trails/{trail_id}/rows'
      with _request(
        connection, 'GET', path + '/0', headers={'Accept-Encoding': 'gzip'}
      ) as response:
        assert response.getheader('Content-Encoding') is None
        assert json.loads(response.read())['record'] == small
      with _request(
        connection, 'GET', path + '/1', headers={'Accept-Encoding': 'gzip;q=0, *;q=1'}
      ) as response:
        assert response.getheader('Content-Encoding') is None
        assert json.loads(response.read())['record'] == record
      with _request(
        connection, 'GET', path + '/1', headers={'Accept-Encoding': 'gzip'}
      ) as response:
        assert response.getheader('Content-Encoding') == 'gzip'
        assert json.loads(gzip.decompress(response.read()))['record'] == record


def test_request_cap_applies_after_decompression(tmp_path) -> None:
  trail_id = start_request()['id']
  with serve_store(LocalStore(tmp_path)) as url, _connection(url) as connection:
    body = gzip.compress(b' ' * (64 * 1024 * 1024 + 1), compresslevel=1)
    connection.request(
      'POST',
      f'/v2/trails/{trail_id}/rows',
      body,
      {
        'Authorization': 'Bearer all',
        'Content-Encoding': 'gzip',
      },
    )
    with connection.getresponse() as response:
      assert response.status == 413


@pytest.mark.parametrize('encoding', ['identity', 'gzip'])
def test_heartbeat_is_readable_before_an_operation_can_finish(
  tmp_path, monkeypatch, encoding
) -> None:
  release = Event()
  store = LocalStore(tmp_path)
  trail_id = start_request()['id']
  fork = start_request()['id']
  monkeypatch.setattr(v2, '_HEARTBEAT_INTERVAL', 0.01)

  def refuse(_: str):
    assert release.wait(10), 'client did not see a heartbeat'
    raise TrailHasForks(trail_id, [fork])

  monkeypatch.setattr(store, 'delete_trail', refuse)
  with serve_store(store) as url, _connection(url) as connection, ExitStack() as signals:
    signals.callback(release.set)
    with _request(
      connection, 'DELETE', f'/v2/admin/trails/{trail_id}', headers={'Accept-Encoding': encoding}
    ) as response:
      assert response.status == 200
      compressor = None
      if encoding == 'gzip':
        assert response.getheader('Content-Encoding') == 'gzip'
        compressor = zlib.decompressobj(wbits=31)
        heartbeat = b''
        while not heartbeat:
          chunk = response.read1(4096)
          assert chunk, 'stream ended before its heartbeat'
          heartbeat = compressor.decompress(chunk)
      else:
        heartbeat = response.read(1)
      assert heartbeat and not heartbeat.strip(b'\n')
      release.set()
      rest = response.read()
      if compressor is not None:
        rest = compressor.decompress(rest) + compressor.flush()
        assert compressor.eof
      closing = json.loads(heartbeat + rest)
      assert closing['error']['status'] == 409
      assert closing['error']['body']['forks'] == [fork]


def test_long_route_preserves_result_key_order(tmp_path) -> None:
  store = LocalStore(tmp_path, projector_for=Projection().get)
  trail_id = store.start_trail(start_request())['id']
  expected = store.reindex(trail_id)
  with serve_store(store) as url, NetworkStore(url, 'admin') as client:
    actual = client.reindex(trail_id)
    assert list(actual) == list(expected)
    for kind in ('index', 'search'):
      direct, served = expected[kind], actual[kind]
      assert direct is not None and served is not None and served['current']
      assert list(served) == list(direct)


def test_old_reindex_routes_are_absent(tmp_path) -> None:
  with serve_store(LocalStore(tmp_path)) as url, _connection(url) as connection:
    for path in ('/v2/admin/reindex', f'/v2/admin/trails/{start_request()["id"]}/reindex'):
      with _request(connection, 'POST', path, token='admin', payload={}) as response:
        assert response.status == 404
        response.read()


def test_client_reads_refusal_after_first_heartbeat(tmp_path, monkeypatch) -> None:
  written = Event()
  store = LocalStore(tmp_path)
  trail_id = start_request()['id']
  fork = start_request()['id']
  monkeypatch.setattr(v2, '_HEARTBEAT_INTERVAL', 0.01)
  original_write = web.StreamResponse.write

  async def heartbeat(response, data):
    await original_write(response, data)
    written.set()

  def refuse(_: str):
    assert written.wait(10), 'server did not send a heartbeat'
    raise TrailHasForks(trail_id, [fork])

  monkeypatch.setattr(web.StreamResponse, 'write', heartbeat)
  monkeypatch.setattr(store, 'delete_trail', refuse)
  with serve_store(store) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
    with pytest.raises(TrailHasForks) as refusal:
      client.delete_trail(trail_id)
    assert refusal.value.trail_id == trail_id
    assert refusal.value.forks == [fork]


def test_client_retries_transients_but_not_refusals(monkeypatch) -> None:
  delays: list[float] = []
  monkeypatch.setattr(retry, 'sleep', delays.append)
  path = '/v2/admin/trails/{trail_id}/import/seal'
  calls = 0

  async def seal(_: web.Request) -> web.Response:
    nonlocal calls
    calls += 1
    match calls:
      case 1:
        return web.Response(body=b'\n\n')
      case 2:
        return web.json_response({'error': {'status': 503, 'body': {'error': 'unavailable'}}})
      case 3:
        return web.Response(status=502)
      case _:
        return web.json_response(
          {'error': {'status': 501, 'body': {'format': 'fixture', 'version': 4}}}
        )

  app = web.Application()
  app.router.add_post(path, seal)
  with serve(app) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
    with pytest.raises(NoProjector) as refusal:
      client.seal_import(start_request()['id'], trail_sha256([]))
  assert calls == 4
  assert delays == sorted(delays)
  assert 2 < sum(delays) < 3
  assert (refusal.value.format, refusal.value.version) == ('fixture', 4)


@pytest.mark.parametrize(('status', 'expected_calls'), [(400, 1), (403, 1), (501, 1), (503, 2)])
def test_keepalive_retries_once_only_on_transient_status(
  monkeypatch, status, expected_calls
) -> None:
  monkeypatch.setattr(retry, 'sleep', lambda _: None)
  calls = 0

  async def keepalive(_: web.Request) -> web.Response:
    nonlocal calls
    calls += 1
    return web.Response(status=status)

  app = web.Application()
  app.router.add_post('/v2/trails/{trail_id}/keepalive', keepalive)
  errors = {
    400: InvalidRequest,
    403: PermissionDenied,
    501: HTTPStatusError,
    503: TransientUnavailable,
  }
  with serve(app) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
    with pytest.raises(errors[status]):
      client.keepalive(start_request()['id'])
  assert calls == expected_calls


def test_network_export_stops_at_the_extent_of_its_header(tmp_path) -> None:
  request = start_request()
  trail_id = request['id']
  with serve_store(LocalStore(tmp_path)) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
    client.start_trail(request)
    client.append_records(trail_id, 0, ['captured'])
    with client.export_snapshot(trail_id) as (header, rows):
      client.append_records(trail_id, header['extent'], ['appended after header read'])
      assert [row['record'] for row in rows] == ['captured']
    assert client.get_trail(trail_id)['extent'] == 2


def test_get_retries_once_after_a_transient_gateway_response() -> None:
  calls = 0

  async def header(request: web.Request) -> web.Response:
    nonlocal calls
    calls += 1
    if calls == 1:
      return web.Response(status=502)
    return web.json_response({'id': request.match_info['trail_id']})

  app = web.Application()
  app.router.add_get('/v2/trails/{trail_id}', header)
  with serve(app) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
    trail_id = start_request()['id']
    assert client.get_trail(trail_id)['id'] == trail_id
  assert calls == 2


@pytest.mark.parametrize('slow', [False, True], ids=['immediate', 'after-heartbeat'])
def test_long_gzip_response_does_not_wait_for_a_busy_executor(tmp_path, monkeypatch, slow) -> None:
  occupied = Event()
  release_worker = Event()
  release_check = Event()
  store = LocalStore(tmp_path / 'current')
  original_closing = v2._closing
  requests = [start_request() for _ in range(32)]
  for request in requests:
    store.start_trail(request)
  expected = store.check()
  if slow:
    monkeypatch.setattr(v2, '_HEARTBEAT_INTERVAL', 0.01)
  else:
    release_check.set()

    async def ready(task: asyncio.Task[bytes]) -> bool:
      await task
      return True

    monkeypatch.setattr(v2, '_ready', ready)

  def occupy() -> None:
    occupied.set()
    assert release_worker.wait(30), 'client did not receive the completed response'

  def close_and_occupy(operation):
    assert release_check.wait(10), 'client did not receive the first heartbeat'
    result = original_closing(operation)
    executor.submit(occupy)
    return result

  monkeypatch.setattr(v2, '_closing', close_and_occupy)
  app = create_app(LegacyLocalStore(tmp_path / 'legacy'), None, v2_store=store)
  with ThreadPoolExecutor(1) as executor:

    async def use_executor(_: web.Application) -> None:
      asyncio.get_running_loop().set_default_executor(executor)

    app.on_startup.append(use_executor)
    with serve(app) as url, _connection(url) as connection, ExitStack() as signals:
      signals.callback(release_check.set)
      signals.callback(release_worker.set)
      connection.request('POST', '/v2/admin/check', headers={'Accept-Encoding': 'gzip'})
      if not slow:
        assert occupied.wait(10), 'executor did not start its next job'
      with connection.getresponse() as response:
        assert response.status == 200
        assert response.getheader('Content-Encoding') == 'gzip'
        prefix = b''
        if slow:
          decompressor = zlib.decompressobj(wbits=31)
          while True:
            chunk = response.read1(4096)
            assert chunk, 'stream ended before its heartbeat'
            prefix += chunk
            heartbeat = decompressor.decompress(chunk)
            if heartbeat:
              assert not heartbeat.strip(b'\n')
              break
          release_check.set()
          assert occupied.wait(10), 'executor did not start its next job'
        assert json.loads(gzip.decompress(prefix + response.read())) == {'result': expected}
