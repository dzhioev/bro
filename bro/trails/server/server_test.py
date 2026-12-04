import importlib.metadata
import json
from typing import Any, cast

import pytest
from aiohttp import web

from bro.llm import wires
from bro.trails import projectors
from bro.trails.local import LocalStore
from bro.trails.model import InvalidRequest
from bro.trails.server.auth import (
  TOKENS_SECRET,
  Permission,
  TokenTable,
  declared_permission,
  resolve_auth,
)
from bro.trails.server.entries import read_entries, resolve_entries
from bro.trails.server.server import HEALTH_PATH, create_app, main


@pytest.mark.asyncio
async def test_health_needs_no_auth(aiohttp_client, tmp_path):
  client = await aiohttp_client(create_app(LocalStore(tmp_path), _tokens()))
  response = await client.get('/health')
  assert response.status == 200


def _tokens() -> TokenTable:
  return TokenTable.from_config({'tokens': {'reader': {'token': 'read', 'permissions': ['read']}}})


def test_every_route_but_the_health_probe_declares_a_permission(tmp_path):
  with LocalStore(tmp_path) as store:
    app = create_app(store, _tokens())
    for route in app.router.routes():
      assert route.resource is not None
      if route.resource.canonical != HEALTH_PATH:
        assert declared_permission(route.handler) is not None, route


@pytest.mark.asyncio
async def test_an_undeclared_route_is_refused_rather_than_served_open(aiohttp_client, tmp_path):
  async def undeclared(_: web.Request) -> web.Response:
    pytest.fail('undeclared handler ran')

  app = create_app(LocalStore(tmp_path), _tokens())
  app.router.add_get('/undeclared', undeclared)
  client = await aiohttp_client(app)
  response = await client.get('/undeclared', headers={'Authorization': 'Bearer read'})
  assert response.status == 500


@pytest.mark.asyncio
@pytest.mark.parametrize('headers', [{}, {'Authorization': 'Bearer read'}])
async def test_an_unrouted_path_returns_the_router_not_found(aiohttp_client, tmp_path, headers):
  client = await aiohttp_client(create_app(LocalStore(tmp_path), _tokens()))
  response = await client.get('/v2/trails/absent/unknown', headers=headers)
  assert response.status == 404
  assert response.content_type == 'text/plain'


class _CredentialStore:
  def __init__(self, config: dict | None):
    self._config = config

  def available(self, name: str) -> bool:
    return name == TOKENS_SECRET and self._config is not None

  def get_json(self, name: str) -> dict:
    assert name == TOKENS_SECRET and self._config is not None
    return self._config


def _resolve(config: dict | None = None, **overrides) -> TokenTable | None:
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


def test_startup_refuses_unknown_postgres_credential_members(monkeypatch):
  def credential(self, name):
    assert name == 'trails'
    return {'backend': 'postgres', 'connection': {}, 'unexpected': {}}

  monkeypatch.setattr('bro.base.credentials.Store.get_json', credential)
  monkeypatch.setattr(web, 'run_app', lambda *args, **kwargs: pytest.fail('server listened'))
  with pytest.raises(InvalidRequest, match='unknown postgres config members: unexpected'):
    main(['trails-server', '--host', '127.0.0.1', '--trails-allow-no-auth'])


@pytest.mark.parametrize('broken', [False, True], ids=['missing', 'broken-import'])
def test_startup_refuses_an_unavailable_declared_entry_before_listening(
  monkeypatch, tmp_path, broken
):
  group = wires.ENTRY_POINT_GROUP
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps([{'group': group, 'name': 'unavailable'}]))
  entries = (
    (importlib.metadata.EntryPoint('unavailable', 'absent_plugin:ENTRY', group),) if broken else ()
  )
  monkeypatch.setattr(wires, '_entry_points', lambda: entries)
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


def test_startup_entry_validation_accepts_a_projector_without_a_wire(tmp_path):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps([{'group': projectors.ENTRY_POINT_GROUP, 'name': 'bro'}]))
  resolve_entries(read_entries(declaration))


@pytest.mark.parametrize(
  'payload',
  [
    [],
    [{'group': 'unsupported', 'name': 'bro'}],
    [{'group': projectors.ENTRY_POINT_GROUP, 'name': 'Invalid'}],
    [{'group': projectors.ENTRY_POINT_GROUP, 'name': 'bro', 'typo': True}],
    [{'group': projectors.ENTRY_POINT_GROUP, 'name': 'bro'}] * 2,
  ],
)
def test_malformed_served_entries_are_refused(tmp_path, payload):
  declaration = tmp_path / 'entries.json'
  declaration.write_text(json.dumps(payload))
  with pytest.raises(ValueError):
    read_entries(declaration)
