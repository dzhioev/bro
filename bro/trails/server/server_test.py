import importlib.metadata
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any, Optional, cast

import pytest
from aiohttp import web

from bro.base.lulid import lulid
from bro.llm import wires
from bro.trails import projectors
from bro.trails.legacy import backends, model
from bro.trails.legacy.local import LocalStore
from bro.trails.legacy.model import (
  StartRequest,
  reported_collision,
  reported_forks,
  reported_missing_tool,
  reported_missing_trail,
  tools_sha256,
)
from bro.trails.legacy.store import TransientUnavailable
from bro.trails.server import server
from bro.trails.server.auth import (
  TOKENS_SECRET,
  Permission,
  TokenTable,
  declared_permission,
  resolve_auth,
)
from bro.trails.server.dynamo import DynamoStore
from bro.trails.server.entries import read_entries, resolve_entries
from bro.trails.server.loopback_test_helper import http_connection, http_request, serve
from bro.trails.server.server import ADMIN_KEY, HEALTH_PATH, STORE_KEY, create_app, main

TOKEN = 'secret-test-token'


def _tokens(*permissions: str, name: str = 'test') -> TokenTable:
  return TokenTable.from_config(
    {'tokens': {name: {'token': TOKEN, 'permissions': list(permissions)}}}
  )


FULL_ACCESS = _tokens('read', 'write', 'admin')


def _auth(token: str = TOKEN) -> dict[str, str]:
  return {'Authorization': f'Bearer {token}'}


def _start_payload(**overrides) -> dict:
  payload = {
    'harness': 'bro',
    'bro': 'dev',
    'version': '2',
    'interactive': False,
    'surface': 'ask',
    'hold': 'unattended',
    'native': {'llm': {'type': 'openai', 'model': 'gpt-5'}},
    'body': {'records': [{'kind': 'system_prompt', 'body': 'hello'}]},
  }
  payload.update(overrides)
  return payload


@pytest.fixture
def store(tmp_path):
  with LocalStore(tmp_path) as local:
    yield local


@pytest.fixture
def client(aiohttp_client, store):
  return aiohttp_client(create_app(store, FULL_ACCESS))


@pytest.mark.asyncio
async def test_health_needs_no_auth(client):
  response = await (await client).get('/health')
  assert response.status == 200


@pytest.mark.asyncio
async def test_auth_is_required(client):
  response = await (await client).post('/v1/trails', json=_start_payload())
  assert response.status == 401


@pytest.mark.asyncio
async def test_a_write_token_records_without_reading(aiohttp_client, store):
  client = await aiohttp_client(create_app(store, _tokens('write')))

  created = await client.post('/v1/trails', json=_start_payload(), headers=_auth())
  trail_id = (await created.json())['id']
  listed = await client.get('/v1/trails', headers=_auth())
  read = await client.get(f'/v1/trails/{trail_id}/messages', headers=_auth())
  ended = await client.post(f'/v1/trails/{trail_id}/end', json={'reason': 'ok'}, headers=_auth())

  assert created.status == 201
  assert ended.status == 204
  assert listed.status == 403
  assert read.status == 403
  assert 'may not read' in (await read.json())['error']


@pytest.mark.asyncio
async def test_a_read_token_neither_records_nor_administers(aiohttp_client, store):
  trail_id = store.start_trail(StartRequest(**_start_payload()))['id']
  client = await aiohttp_client(create_app(store, _tokens('read')))

  read = await client.get(f'/v1/trails/{trail_id}', headers=_auth())
  started = await client.post('/v1/trails', json=_start_payload(), headers=_auth())
  keepalive = await client.post(f'/v1/trails/{trail_id}/keepalive', headers=_auth())
  administered = await client.post('/v1/admin/trails/check', json={}, headers=_auth())

  assert read.status == 200
  assert started.status == 403
  assert keepalive.status == 403
  assert administered.status == 403


def test_every_route_but_the_health_probe_declares_a_permission(store):
  app = create_app(store, FULL_ACCESS)

  undeclared = {
    resource.canonical
    for route in app.router.routes()
    if (resource := route.resource) is not None
    and resource.canonical != HEALTH_PATH
    and declared_permission(route.handler) is None
  }

  assert undeclared == set()


@pytest.mark.asyncio
async def test_an_undeclared_route_is_refused_rather_than_served_open(aiohttp_client, store):
  async def undeclared(_: web.Request) -> web.Response:
    return web.json_response({})

  app = create_app(store, FULL_ACCESS)
  app.router.add_get('/v1/undeclared', undeclared)

  response = await (await aiohttp_client(app)).get('/v1/undeclared', headers=_auth())

  assert response.status == 500


@pytest.mark.asyncio
async def test_start_dispatches_the_real_store_off_loop(client, store, monkeypatch):
  event_loop_thread = threading.get_ident()
  operation_threads = []
  start_trail = store.start_trail

  def observed_start(request):
    operation_threads.append(threading.get_ident())
    return start_trail(request)

  monkeypatch.setattr(store, 'start_trail', observed_start)
  response = await (await client).post('/v1/trails', json=_start_payload(), headers=_auth())

  assert response.status == 201
  trail_id = (await response.json())['id']
  assert store.get_trail(trail_id)['surface'] == 'ask'
  assert len(operation_threads) == 1
  assert operation_threads[0] != event_loop_thread


@pytest.mark.asyncio
async def test_server_refuses_an_uninstalled_format_then_serves_it_when_installed(
  client, monkeypatch
):
  client = await client
  monkeypatch.setattr(backends, '_entry_points', lambda: ())

  refused = await client.post('/v1/trails', json=_start_payload(), headers=_auth())

  assert refused.status == 400
  assert "trail format 'bro' is not installed" in (await refused.json())['error']

  entry = importlib.metadata.EntryPoint(
    'bro', 'bro.native_trails.format:BRO_FORMAT', backends.ENTRY_POINT_GROUP
  )
  monkeypatch.setattr(backends, '_entry_points', lambda: (entry,))
  served = await client.post('/v1/trails', json=_start_payload(), headers=_auth())

  assert served.status == 201
  trail_id = (await served.json())['id']
  messages = await client.get(f'/v1/trails/{trail_id}/messages', headers=_auth())
  assert [message['type'] for message in (await messages.json())['messages']] == ['system_prompt']


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'field', ['harness', 'version', 'interactive', 'surface', 'body', 'native']
)
async def test_start_requires_universal_fields(client, field):
  payload = _start_payload()
  del payload[field]
  response = await (await client).post('/v1/trails', json=payload, headers=_auth())
  assert response.status == 400


@pytest.mark.asyncio
async def test_start_validates_lineage_and_harness_data(client):
  client = await client
  invalid_pointer = await client.post(
    '/v1/trails',
    json=_start_payload(forked_from={'trail_id': 'parent'}),
    headers=_auth(),
  )
  missing_bro = await client.post(
    '/v1/trails',
    json=_start_payload(bro=None),
    headers=_auth(),
  )

  assert invalid_pointer.status == 400
  assert missing_bro.status == 400


@pytest.mark.asyncio
async def test_append_maps_conflicts_and_bad_payloads(client):
  client = await client
  created = await client.post('/v1/trails', json=_start_payload(), headers=_auth())
  trail_id = (await created.json())['id']
  appended = await client.post(
    f'/v1/trails/{trail_id}/records',
    json={'offset': 1, 'records': [{'kind': 'user_input', 'body': 'hello'}]},
    headers=_auth(),
  )
  conflict = await client.post(
    f'/v1/trails/{trail_id}/records',
    json={'offset': 0, 'records': [{'kind': 'error', 'body': 'late'}]},
    headers=_auth(),
  )
  malformed = await client.post(
    f'/v1/trails/{trail_id}/records',
    json={'offset': 'one', 'records': []},
    headers=_auth(),
  )

  assert await appended.json() == {'extent': 2, 'appended': 1}
  assert conflict.status == 409
  assert (await conflict.json())['extent'] == 2
  assert malformed.status == 400


@pytest.mark.asyncio
async def test_read_handlers_dispatch_local_store_semantics(client):
  client = await client
  claude = _start_payload(
    harness='claude',
    bro=None,
    surface='ride',
    native={'segment': 'segment', 'llm': {}, 'ride_command': 'ride along', 'harness_version': '2'},
    body={
      'records': [
        json.dumps({'type': 'system', 'uuid': 'first'}),
        json.dumps({'type': 'user', 'uuid': 'second', 'message': {'content': 'hello'}}),
      ],
    },
  )
  created = await client.post('/v1/trails', json=claude, headers=_auth())
  trail_id = (await created.json())['id']

  point = await client.get(f'/v1/trails/{trail_id}/steps/1', headers=_auth())
  messages = await client.get(f'/v1/trails/{trail_id}/messages?type=user_input', headers=_auth())

  assert (await point.json())['uuid'] == 'second'
  assert [message['type'] for message in (await messages.json())['messages']] == ['user_input']


@pytest.mark.asyncio
async def test_list_filters_and_rejects_invalid_queries(client):
  client = await client
  await client.post('/v1/trails', json=_start_payload(), headers=_auth())
  await client.post(
    '/v1/trails',
    json=_start_payload(
      harness='claude',
      bro=None,
      surface='ride',
      native={
        'segment': 'segment',
        'llm': {},
        'ride_command': 'ride along',
        'harness_version': '2',
      },
      body={'records': []},
    ),
    headers=_auth(),
  )

  filtered = await client.get('/v1/trails?harness=claude', headers=_auth())
  combined = await client.get('/v1/trails?harness=claude&bro=dev', headers=_auth())
  malformed_limit = await client.get('/v1/trails?limit=lots', headers=_auth())
  malformed_step = await client.get('/v1/trails/missing/steps/two', headers=_auth())

  assert [trail['harness'] for trail in (await filtered.json())['trails']] == ['claude']
  assert (await combined.json())['trails'] == []
  assert malformed_limit.status == 400
  assert malformed_step.status == 400


@pytest.mark.asyncio
async def test_header_and_end_handlers_preserve_store_validation(client, store):
  client = await client
  created = await client.post('/v1/trails', json=_start_payload(), headers=_auth())
  trail_id = (await created.json())['id']
  updated = await client.patch(
    f'/v1/trails/{trail_id}', json={'subject': 'renamed'}, headers=_auth()
  )
  immutable = await client.patch(
    f'/v1/trails/{trail_id}', json={'surface': 'other'}, headers=_auth()
  )
  ended = await client.post(
    f'/v1/trails/{trail_id}/end',
    json={'reason': 'raised', 'detail': 'missing access'},
    headers=_auth(),
  )
  invalid_end = await client.post(
    f'/v1/trails/{trail_id}/end', json={'reason': 'lost'}, headers=_auth()
  )

  assert (await updated.json())['subject'] == 'renamed'
  assert immutable.status == 400
  assert ended.status == 204
  assert store.get_trail(trail_id)['end']['detail'] == 'missing access'
  assert invalid_end.status == 400


@pytest.mark.asyncio
async def test_missing_resources_are_404_reporting_the_trail(client):
  client = await client
  for path in (
    '/v1/trails/missing',
    '/v1/trails/missing/steps',
    '/v1/trails/missing/steps/0',
  ):
    response = await client.get(path, headers=_auth())
    assert response.status == 404
    assert reported_missing_trail(await response.read()) == 'missing'


@pytest.mark.asyncio
async def test_an_unrouted_path_is_not_a_missing_trail(client):
  response = await (await client).get('/v1/trails/T1/nowhere', headers=_auth())
  assert response.status == 404
  assert reported_missing_trail(await response.read()) is None


@pytest.mark.asyncio
async def test_a_tool_blob_is_read_by_digest_and_a_missing_one_is_named(client, store):
  trail_id = store.start_trail(StartRequest(**_start_payload()))['id']
  tools = [{'type': 'function', 'name': 'read'}]
  digest = tools_sha256(tools)
  store.append_records(trail_id, 1, [], tools={digest: tools})
  reader = await client

  found = await reader.get(f'/v1/tools/{digest}', headers=_auth())
  missing = await reader.get(f'/v1/tools/{"0" * 64}', headers=_auth())
  malformed = await reader.get('/v1/tools/nope', headers=_auth())

  assert (found.status, await found.json()) == (200, {'tool': tools})
  assert missing.status == 404
  assert reported_missing_tool(await missing.read()) == '0' * 64
  assert malformed.status == 400


@pytest.mark.asyncio
async def test_import_is_administered_and_a_collision_names_the_trail(aiohttp_client, store):
  trail_id = store.start_trail(StartRequest(**_start_payload()))['id']
  header = store.get_trail(trail_id)
  rows = store.get_steps(trail_id)['steps']
  writer = await aiohttp_client(create_app(store, _tokens('read', 'write')))
  admin = await aiohttp_client(create_app(store, FULL_ACCESS))

  refused = await writer.post(
    f'/v1/admin/trails/{trail_id}/import', json={'header': header}, headers=_auth()
  )
  same = await admin.post(
    f'/v1/admin/trails/{trail_id}/import', json={'header': header}, headers=_auth()
  )
  other = await admin.post(
    f'/v1/admin/trails/{trail_id}/import',
    json={'header': {**header, 'bro': 'other'}},
    headers=_auth(),
  )
  elsewhere = await admin.post(
    '/v1/admin/trails/elsewhere/import', json={'header': header}, headers=_auth()
  )
  repeated = await admin.post(
    f'/v1/admin/trails/{trail_id}/import/rows',
    json={'offset': 0, 'rows': rows},
    headers=_auth(),
  )
  sealed = await admin.post(f'/v1/admin/trails/{trail_id}/import/seal', headers=_auth())
  unsealed = await admin.post(
    f'/v1/admin/trails/{trail_id}/import/seal', json={'end': None}, headers=_auth()
  )

  assert refused.status == 403
  assert (same.status, await same.json()) == (
    200,
    {'trail_id': trail_id, 'extent': 1, 'created': False},
  )
  assert other.status == 409
  assert reported_collision(await other.read()) == trail_id
  assert elsewhere.status == 400
  assert (repeated.status, await repeated.json()) == (
    200,
    {'extent': 1, 'appended': 0, 'duplicate': True},
  )
  assert (sealed.status, await sealed.json()) == (
    200,
    {'trail_id': trail_id, 'extent': 1, 'duplicate': True},
  )
  assert unsealed.status == 400


@pytest.mark.asyncio
async def test_migrate_is_an_admin_operation(aiohttp_client, store):
  trail_id = store.start_trail(StartRequest(**_start_payload()))['id']
  full = await aiohttp_client(create_app(store, FULL_ACCESS))
  writer = await aiohttp_client(create_app(store, _tokens('write')))

  unprivileged = await writer.post(f'/v1/admin/trails/{trail_id}/migrate', headers=_auth())
  migrated = await full.post(f'/v1/admin/trails/{trail_id}/migrate', headers=_auth())

  assert unprivileged.status == 403
  assert await migrated.json() == {
    'trail_id': trail_id,
    'format': model.TRAIL_FORMAT,
    'migrated_rows': 0,
  }


@pytest.mark.asyncio
async def test_delete_is_administered_and_reports_a_refusal_as_a_conflict(aiohttp_client, store):
  parent = store.start_trail(StartRequest(**_start_payload()))['id']
  child = store.start_trail(
    StartRequest(**_start_payload(forked_from={'trail_id': parent, 'step_id': 0}))
  )['id']
  full = await aiohttp_client(create_app(store, FULL_ACCESS))
  writer = await aiohttp_client(create_app(store, _tokens('write')))

  unprivileged = await writer.delete(f'/v1/admin/trails/{parent}', headers=_auth())
  forked = await full.delete(f'/v1/admin/trails/{parent}', headers=_auth())
  removed = await full.delete(f'/v1/admin/trails/{child}', headers=_auth())
  missing = await full.delete('/v1/admin/trails/absent', headers=_auth())

  assert unprivileged.status == 403
  assert forked.status == 409
  assert reported_forks(await forked.read()) == [child]
  assert (await removed.json())['trail_id'] == child
  assert missing.status == 404
  assert reported_missing_trail(await missing.read()) == 'absent'


@pytest.mark.asyncio
async def test_admin_routes_report_an_unsupported_backend(client):
  local = await client
  responses = [
    await local.post('/v1/admin/trails/check', json={}, headers=_auth()),
  ]
  assert [response.status for response in responses] == [501]
  bodies = [await response.json() for response in responses]
  assert all('administration surface' in body['error'] for body in bodies)


def test_admin_routes_serve_a_dynamo_backed_store():
  store = DynamoStore(
    dynamo=object(),
    s3=object(),
    trails_table='headers',
    steps_table='steps',
    uuid_index='uuid-index',
    bucket='spill',
  )
  with store:
    app = create_app(store, FULL_ACCESS, admin=store)
    paths = {
      resource.canonical
      for route in app.router.routes()
      if (resource := route.resource) is not None
    }

  assert app[ADMIN_KEY] is store
  assert '/v1/admin/trails/{trail_id}/migrate' in paths
  assert '/v1/admin/trails/check' in paths
  assert '/v1/admin/trails/{trail_id}/recompute' in paths
  assert '/v1/admin/trails/{trail_id}/relink' in paths


def test_legacy_check_sends_heartbeats_while_waiting_for_a_worker(monkeypatch):
  store = DynamoStore(
    dynamo=object(),
    s3=object(),
    trails_table='headers',
    steps_table='steps',
    uuid_index='uuid-index',
    bucket='spill',
  )
  entered = threading.Event()
  release = threading.Event()

  def held_list(**kwargs):
    entered.set()
    assert release.wait(timeout=10), 'legacy list was not released'
    return {'trails': [], 'next': None}

  monkeypatch.setattr(store, 'list_trails', held_list)
  monkeypatch.setattr(store, 'check', lambda: {'ok': True, 'trails': []})
  monkeypatch.setattr(server, 'CHECK_HEARTBEAT_INTERVAL_SECONDS', 0.02)

  def list_trails(url: str):
    with http_connection(url) as connection:
      with http_request(connection, 'GET', '/v1/trails', token=TOKEN) as response:
        response.read()
        return response.status

  with (
    serve(create_app(store, FULL_ACCESS, admin=store), workers=1) as url,
    http_connection(url) as connection,
    ThreadPoolExecutor(1) as client_workers,
    ExitStack() as signals,
  ):
    signals.callback(release.set)
    listing = client_workers.submit(list_trails, url)
    assert entered.wait(timeout=10), 'legacy list did not occupy the server worker'
    with http_request(connection, 'POST', '/v1/admin/trails/check', token=TOKEN) as check:
      assert check.status == 200
      assert check.readline() == b'\n'
      release.set()
      assert json.loads(check.read()) == {'ok': True, 'trails': []}
    assert listing.result(timeout=10) == 200


def test_sweep_requires_the_dynamo_admin_surface(store):
  with pytest.raises(ValueError, match='DynamoStore'):
    create_app(store, FULL_ACCESS, sweep_interval_seconds=1)


class _CredentialStore:
  def __init__(self, config: Optional[dict]):
    self._config = config

  def available(self, name: str) -> bool:
    return name == TOKENS_SECRET and self._config is not None

  def get_json(self, name: str) -> dict:
    assert name == TOKENS_SECRET and self._config is not None
    return self._config


def _resolve(config: Optional[dict] = None, **overrides) -> Optional[TokenTable]:
  arguments: dict[str, Any] = {'allow_no_auth': False, 'host': '127.0.0.1'}
  return resolve_auth(cast(Any, _CredentialStore(config)), **{**arguments, **overrides})


def test_resolve_auth_requires_explicit_loopback_override():
  with pytest.raises(RuntimeError, match=TOKENS_SECRET):
    _resolve()
  with pytest.raises(RuntimeError, match='HOST'):
    _resolve(allow_no_auth=True, host='0.0.0.0')
  for host in ('127.0.0.1', 'localhost', '::1'):
    assert _resolve(allow_no_auth=True, host=host) is None


def test_each_token_carries_its_own_permissions():
  tokens = _resolve(
    {
      'tokens': {
        'sessions': {'token': 'w', 'permissions': ['write']},
        'analyst': {'token': 'rw', 'permissions': ['read', 'write']},
        'operator': {'token': 'a', 'permissions': ['admin']},
      }
    }
  )

  assert tokens is not None
  declared = {token.name: token for token in tokens.tokens}

  assert tokens.names() == ('analyst', 'operator', 'sessions')
  assert declared['sessions'].permissions == frozenset({Permission.WRITE})
  assert declared['analyst'].permissions == frozenset({Permission.READ, Permission.WRITE})
  assert tokens.match('Bearer a') is declared['operator']
  assert tokens.match('Bearer other') is None


@pytest.mark.parametrize(
  ('config', 'message'),
  [
    ({'tokens': {}}, 'at least one token'),
    ({'tokens': {'a': {'token': 't', 'permissions': []}}}, 'at least one permission'),
    ({'tokens': {'a': {'token': 't', 'permissions': ['delete']}}}, "names permission 'delete'"),
    ({'tokens': {'a': {'token': '', 'permissions': ['read']}}}, 'non-empty token'),
    ({'tokens': {'a': {'token': 't'}}}, 'only `token` and `permissions`'),
    (
      {
        'tokens': {
          'a': {'token': 't', 'permissions': ['read']},
          'b': {'token': 't', 'permissions': ['write']},
        }
      },
      'under several names',
    ),
    ({'tokens': {}, 'extra': 1}, 'only `tokens`'),
  ],
)
def test_a_malformed_token_table_is_refused(config, message):
  with pytest.raises(ValueError, match=message):
    TokenTable.from_config(config)


def test_main_resolves_the_hosted_store_from_credentials(monkeypatch, store, tmp_path):
  launched = {}
  monkeypatch.setattr(
    'bro.base.credentials.Store.get_json', lambda self, name: {'backend': 'local'}
  )
  monkeypatch.setattr('bro.trails.server.server.build_store', lambda config: store)
  monkeypatch.setattr(
    'bro.trails.server.server.web.run_app',
    lambda app, *, host, port: launched.update(app=app, host=host, port=port),
  )

  declaration = tmp_path / 'entries.json'
  declaration.write_text(
    json.dumps(
      [
        {'group': backends.ENTRY_POINT_GROUP, 'name': 'bro'},
        {'group': wires.ENTRY_POINT_GROUP, 'name': 'responses'},
      ]
    )
  )
  main(
    [
      'trails-server',
      '--host',
      '127.0.0.1',
      '--port',
      '9000',
      '--trails-allow-no-auth',
      '--entries',
      str(declaration),
    ]
  )

  assert launched['host'] == '127.0.0.1'
  assert launched['port'] == 9000
  assert launched['app'][STORE_KEY] is store


@pytest.mark.parametrize('group', [backends.ENTRY_POINT_GROUP, wires.ENTRY_POINT_GROUP])
@pytest.mark.parametrize('broken', [False, True], ids=['missing', 'broken-import'])
def test_startup_refuses_an_unavailable_declared_entry_before_listening(
  monkeypatch, tmp_path, group, broken
):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps([{'group': group, 'name': 'unavailable'}]))
  entries = (
    (importlib.metadata.EntryPoint('unavailable', 'absent_plugin:ENTRY', group),) if broken else ()
  )
  module = backends if group == backends.ENTRY_POINT_GROUP else wires
  monkeypatch.setattr(module, '_entry_points', lambda: entries)
  monkeypatch.setattr(web, 'run_app', lambda *args, **kwargs: pytest.fail('server listened'))

  with pytest.raises(RuntimeError, match=f'{group}:unavailable'):
    main(['trails-server', '--entries', str(declaration)])


def test_startup_refuses_a_missing_declared_projector_before_listening(monkeypatch, tmp_path):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(
    json.dumps([{'group': projectors.ENTRY_POINT_GROUP, 'name': 'unavailable'}])
  )
  monkeypatch.setattr(web, 'run_app', lambda *args, **kwargs: pytest.fail('server listened'))
  with pytest.raises(RuntimeError, match=f'{projectors.ENTRY_POINT_GROUP}:unavailable'):
    main(['trails-server', '--entries', str(declaration)])


@pytest.mark.parametrize('claimants', [0, 2])
def test_startup_requires_exactly_one_declared_legacy_wire(monkeypatch, tmp_path, claimants):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(
    json.dumps([{'group': wires.ENTRY_POINT_GROUP, 'name': name} for name in ('wire-a', 'wire-b')])
  )
  monkeypatch.setattr(
    wires.WireRegistry,
    'get',
    lambda self, name: SimpleNamespace(LEGACY=claimants == 2),
  )
  with pytest.raises(ValueError, match='exactly one declared wire must claim untagged records'):
    main(['trails-server', '--entries', str(declaration)])


def test_only_declared_wires_can_satisfy_the_legacy_requirement(tmp_path):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps([{'group': wires.ENTRY_POINT_GROUP, 'name': 'chat'}]))
  with pytest.raises(ValueError, match=r'claimants: \(none\)'):
    resolve_entries(read_entries(declaration))


@pytest.mark.parametrize(
  'payload',
  [
    [],
    [{'group': 'unsupported', 'name': 'bro'}],
    [{'group': backends.ENTRY_POINT_GROUP, 'name': 'Invalid'}],
    [{'group': backends.ENTRY_POINT_GROUP, 'name': 'bro', 'typo': True}],
    [{'group': backends.ENTRY_POINT_GROUP, 'name': 'bro'}] * 2,
  ],
)
def test_malformed_served_entries_are_refused(tmp_path, payload):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps(payload))
  with pytest.raises(ValueError):
    read_entries(declaration)


@pytest.mark.asyncio
async def test_named_start_http_status_and_collision_body(client):
  client = await client
  payload = {**_start_payload(), 'id': lulid(), 'subject': None}
  created = await client.post('/v1/trails', json=payload, headers=_auth())
  assert created.status == 201
  first = await created.json()
  assert first['created'] is True
  repeated = await client.post('/v1/trails', json=payload, headers=_auth())
  assert repeated.status == 200
  assert await repeated.json() == {**first, 'created': False}
  changed = {key: value for key, value in payload.items() if value is not None}
  collision = await client.post('/v1/trails', json=changed, headers=_auth())
  assert collision.status == 409
  body = await collision.json()
  assert reported_collision(json.dumps(body).encode()) == payload['id']
  assert isinstance(body['error'], str) and body['error']


@pytest.mark.asyncio
async def test_named_start_contention_returns_503(client, store, monkeypatch):
  def contended(_request):
    raise TransientUnavailable('write is busy')

  monkeypatch.setattr(store, 'start_trail', contended)
  response = await (await client).post(
    '/v1/trails', json=_start_payload(id=lulid()), headers=_auth()
  )
  assert response.status == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'extra',
  [
    {'id': '../invalid'},
    {'forked_from': {'trail_id': 'parent', 'step_id': 0, 'kind': 'unknown'}},
    {'id': '01m8a7qjvk-2833s2nx-3k3tpp28', 'lineage': {}},
    {'summoned_by': {'trail_id': 'parent', 'step_id': 0, 'kind': 'resume'}},
  ],
)
async def test_start_refuses_invalid_id_and_edge_fields(client, extra):
  response = await (await client).post(
    '/v1/trails', json={**_start_payload(), **extra}, headers=_auth()
  )
  assert response.status == 400
