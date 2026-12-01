import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bro.base import credentials
from bro.base.lulid import lulid
from bro.trails import admin, transition_file
from bro.trails.contract_test_helper import start_request
from bro.trails.legacy.local import LocalStore as LegacyLocalStore
from bro.trails.legacy.model import StartRequest
from bro.trails.legacy.network import NetworkStore as LegacyNetworkStore
from bro.trails.legacy.store import TransientUnavailable as LegacyTransientUnavailable
from bro.trails.local import LocalStore
from bro.trails.model import (
  InvalidRequest,
  StoredHeader,
  TransientUnavailable,
  record_sha256,
  tools_sha256,
  trail_sha256,
)
from bro.trails.network import NetworkStore
from bro.trails.record.spine import Recording
from bro.trails.server import postgres, server, v2
from bro.trails.server.loopback_test_helper import (
  ALL_PERMISSIONS,
  TOKENS,
  http_connection,
  http_request,
  serve,
)
from bro.trails.server.postgres_test_helper import (
  postgres_cluster as postgres_cluster,
  postgres_database as postgres_database,
)
from bro.trails.server.transition import TransitionStore
from bro.trails.transfer import exported_header
from bro.trails.transition_file import TransitionFile
from bro.trails.transition_schema import CREATE_TRANSITION, DROP_TRANSITION


def _statements(connection: dict[str, str], statements: tuple[LiteralString, ...]) -> None:
  with psycopg.connect(make_conninfo(**connection)) as database:
    for statement in statements:
      database.execute(statement)


@pytest.fixture
def provisioned(postgres_database: dict[str, str]) -> dict[str, str]:
  _statements(postgres_database, CREATE_TRANSITION)
  return postgres_database


@contextmanager
def _dual_server(
  legacy: LegacyLocalStore,
  database: dict[str, str],
  *,
  pool_size: int = 4,
) -> Iterator[str]:
  app = server.create_app(legacy, TOKENS, v2_store=TransitionStore(database, workers=pool_size))
  with serve(app) as url:
    yield url


def _legacy_start(trail_id: str) -> dict:
  return {
    'id': trail_id,
    'harness': 'bro',
    'bro': 'dev',
    'version': '2',
    'interactive': False,
    'surface': 'ask',
    'hold': 'unattended',
    'native': {'llm': {'type': 'openai', 'model': 'gpt-5'}},
    'body': {'records': [{'kind': 'system_prompt', 'body': 'hello'}]},
  }


def _response(
  url: str, method: str, path: str, *, payload: object = None, token: str = ALL_PERMISSIONS
) -> tuple[int, Any]:
  with http_connection(url) as connection:
    with http_request(connection, method, path, payload=payload, token=token) as response:
      body = response.read()
      return response.status, json.loads(
        body
      ) if response.headers.get_content_type() == 'application/json' else body


def _legacy_append(url: str, trail_id: str, body: str, *, offset: int = 1):
  return _response(
    url,
    'POST',
    f'/v1/trails/{trail_id}/records',
    payload={'offset': offset, 'records': [{'kind': 'user_input', 'body': body}]},
  )


def test_frozen_legacy_recorder_catches_up_without_unacknowledged_rows(provisioned, tmp_path):
  legacy = LegacyLocalStore(tmp_path)
  trail_id = lulid()
  with (
    _dual_server(legacy, provisioned) as url,
    NetworkStore(url, 'admin') as operator,
    LegacyNetworkStore(url, 'write') as client,
  ):
    recording = Recording.create(client, StartRequest.from_wire(_legacy_start(trail_id)))
    assert recording.extent == 1
    held = [{'kind': 'user_input', 'body': 'held on freeze'}]
    operator.freeze()
    with pytest.raises(LegacyTransientUnavailable, match='HTTP 503'):
      recording.append(held)
    assert recording.extent == 1
    assert legacy.get_trail(trail_id)['extent'] == 1
    operator.unfreeze()
    assert recording.append(held) == 1
    assert recording.extent == 2
    assert [row['body'] for row in legacy.iter_steps(trail_id)] == ['hello', 'held on freeze']


def _source_header(
  directory: Path, record: str, *, tools: dict[str, list] | None = None
) -> StoredHeader:
  start = start_request()
  trail_id = start['id']
  with LocalStore(directory) as source:
    source.start_trail(start)
    source.append_records(trail_id, 0, [record], tools=tools)
    return exported_header(source.get_trail(trail_id))


def _import(url: str, directory: Path) -> str:
  record = 'imported record'
  tools = [{'name': 'example'}]
  header = _source_header(directory, record, tools={tools_sha256(tools): tools})
  trail_id = header['id']
  with NetworkStore(url, 'admin') as operator:
    assert operator.begin_import(header)['created']
    assert (
      operator.import_rows(trail_id, 0, [record], tools={tools_sha256(tools): tools})['appended']
      == 1
    )
    assert operator.seal_import(trail_id, trail_sha256([record_sha256(record)]))['extent'] == 1
  return trail_id


def test_wire_dispatch_by_state_and_write_kind(provisioned, tmp_path):
  legacy_id = lulid()
  start = start_request()
  current_id = start['id']
  adapter_routes = (
    ('/v1/trails', _legacy_start(legacy_id)),
    (f'/v1/trails/{legacy_id}/records', {'offset': 1, 'records': []}),
    (f'/v1/trails/{legacy_id}/end', {'reason': 'ok'}),
    (f'/v1/trails/{legacy_id}/keepalive', None),
  )
  current_routes = (
    ('/v2/trails', start),
    (f'/v2/trails/{current_id}/rows', {'offset': 0, 'records': ['accepted']}),
    (f'/v2/trails/{current_id}/end', {'reason': 'ok'}),
    (f'/v2/trails/{current_id}/keepalive', None),
  )
  legacy_admin = f'/v1/admin/trails/{legacy_id}'
  with (
    _dual_server(LegacyLocalStore(tmp_path / 'legacy'), provisioned) as url,
    NetworkStore(url, 'admin') as operator,
  ):
    assert _response(url, 'POST', '/v1/trails', payload=_legacy_start(legacy_id))[0] == 201
    assert _response(url, 'POST', f'/v1/trails/{legacy_id}/keepalive')[0] == 204
    assert _response(url, 'POST', '/v2/trails', payload=start)[0] == 503
    assert _response(url, 'GET', '/v2/trails')[1]['trails'] == []
    operator.freeze()
    imported = _import(url, tmp_path / 'source')
    assert _response(url, 'GET', f'/v2/trails/{imported}')[1]['id'] == imported
    assert _response(url, 'GET', f'/v1/trails/{legacy_id}')[0] == 200
    for path, payload in (*adapter_routes, *current_routes):
      assert _response(url, 'POST', path, payload=payload)[0] == 503
    assert _response(url, 'DELETE', legacy_admin)[0] == 503
    operator.cutover({'starts': {}, 'pointers': {}})
    assert _response(url, 'GET', f'/v1/trails/{legacy_id}')[0] == 410
    assert _response(url, 'GET', f'/v2/trails/{imported}')[0] == 200
    for path, payload in (*adapter_routes, *current_routes):
      assert _response(url, 'POST', path, payload=payload)[0] == 503
    assert operator.delete_trail(imported)['extent'] == 1
    operator.unfreeze()
    for path, payload in adapter_routes:
      assert _response(url, 'POST', path, payload=payload)[0] == 503
    assert _response(url, 'DELETE', legacy_admin)[0] == 410
    assert _response(url, 'POST', legacy_admin + '/recompute')[0] == 410
    assert _response(url, 'GET', f'/v1/trails/{legacy_id}')[0] == 410
    for (path, payload), expected in zip(current_routes, (201, 200, 204, 204), strict=True):
      assert _response(url, 'POST', path, payload=payload)[0] == expected
    assert _response(url, 'GET', f'/v2/trails/{current_id}')[1]['extent'] == 1


def _secrets(root: Path, values: dict) -> credentials.Store:
  material = root / 'creds'
  material.mkdir()
  for name, value in values.items():
    (material / f'{name}.cred').write_text(json.dumps(value))
  return credentials.Store(credentials.default_registry(), root, {})


def test_operator_cli_changes_state_and_loads_and_undoes_transition_file(
  provisioned,
  tmp_path,
  capsys,
):
  document: TransitionFile = {
    'starts': {lulid(): record_sha256('start')},
    'pointers': {lulid(): {'step': 12, 'index': 2}},
  }
  file = tmp_path / 'transition.json'
  file.write_bytes(transition_file.encode(document))
  legacy = LegacyLocalStore(tmp_path / 'legacy')

  def command(*arguments: str):
    assert admin.main(['trails', *arguments]) == 0
    return json.loads(capsys.readouterr().out)

  with (
    _dual_server(legacy, provisioned) as url,
    credentials.as_default_store(
      _secrets(tmp_path, {'trails': {'base_url': url, 'token': 'admin'}})
    ),
  ):
    initial = {'serving': 'legacy', 'frozen': False, 'final': False}
    frozen = {**initial, 'frozen': True}
    cut_over = {**frozen, 'serving': 'postgres'}
    final = {**cut_over, 'frozen': False, 'final': True}
    assert command('transition') == initial
    for method, path in (('GET', '/v2/admin/transition'), ('POST', '/v2/admin/freeze')):
      assert _response(url, method, path, token='write')[0] == 403
    assert command('freeze') == frozen
    assert command('transition') == frozen
    assert command('cutover', str(file)) == cut_over
    _statements(provisioned, CREATE_TRANSITION)
    assert command('transition') == cut_over
    with psycopg.connect(make_conninfo(**provisioned)) as database:
      assert database.execute(
        'SELECT trail_id, start_sha256 FROM transition_starts'
      ).fetchall() == list(document['starts'].items())
      assert database.execute(
        'SELECT trail_id, step, index FROM transition_pointers'
      ).fetchall() == [
        (trail_id, pointer['step'], pointer['index'])
        for trail_id, pointer in document['pointers'].items()
      ]
    assert command('cutover', '--undo') == frozen
    assert command('transition') == frozen
    with psycopg.connect(make_conninfo(**provisioned)) as database:
      assert database.execute('SELECT * FROM transition_starts').fetchall() == []
      assert database.execute('SELECT * FROM transition_pointers').fetchall() == []
    assert command('unfreeze') == initial
    assert command('transition') == initial
    _import(url, tmp_path / 'rehearsal')
    assert command('reset') == initial
    with NetworkStore(url, 'admin') as operator:
      assert operator.check() == []
    with psycopg.connect(make_conninfo(**provisioned)) as database:
      assert database.execute('SELECT * FROM tools').fetchall() == []
      assert database.execute('SELECT revision FROM schema_revisions').fetchone() is not None
    assert command('freeze') == frozen
    assert command('cutover', str(file)) == cut_over
    assert command('unfreeze') == final
    assert command('transition') == final


def test_transition_commands_refuse_invalid_states_and_documents(provisioned, tmp_path):
  with (
    _dual_server(LegacyLocalStore(tmp_path), provisioned) as url,
    NetworkStore(url, 'admin') as operator,
  ):
    document: TransitionFile = {'starts': {}, 'pointers': {}}
    with pytest.raises(InvalidRequest, match='frozen legacy'):
      operator.cutover(document)
    operator.freeze()
    with pytest.raises(InvalidRequest, match='frozen postgres'):
      operator.undo_cutover()
    assert (
      _response(
        url,
        'POST',
        '/v2/admin/cutover',
        payload={'starts': {'trail': 'not-a-digest'}, 'pointers': {}},
      )[0]
      == 400
    )
    assert operator.transition()['serving'] == 'legacy'
    operator.cutover(document)
    with pytest.raises(InvalidRequest, match='frozen legacy'):
      operator.cutover(document)
    with pytest.raises(InvalidRequest, match='legacy store to be serving'):
      operator.reset()
    operator.unfreeze()
    operator.freeze()
    with pytest.raises(InvalidRequest, match='cutover is final'):
      operator.undo_cutover()
    assert operator.transition() == {'frozen': True, 'serving': 'postgres', 'final': True}


def _wait_for_freeze_to_queue(database: psycopg.Connection) -> None:
  deadline = monotonic() + 10
  while monotonic() < deadline:
    if database.execute("""
      SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted AND mode = 'ExclusiveLock'
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
      """).fetchone():
      return
    sleep(0.01)
  pytest.fail('freeze never queued for the transition lock')


@pytest.mark.parametrize('pool_size', [4, 1], ids=['spare-worker', 'full-pool-and-executor'])
def test_freeze_waits_for_a_legacy_write_and_later_writes_time_out(
  provisioned, tmp_path, monkeypatch, pool_size
):
  monkeypatch.setattr(postgres, '_LOCK_TIMEOUT_MS', 250)
  monkeypatch.setattr(postgres, '_STATEMENT_TIMEOUT_MS', 450)
  monkeypatch.setattr(v2, '_HEARTBEAT_INTERVAL', 0.05)
  legacy = LegacyLocalStore(tmp_path / 'legacy')
  imported_record = 'import behind freeze'
  source = _source_header(tmp_path / 'import', imported_record)
  trail_id = lulid()
  append = legacy.append_records
  entered = Event()
  release = Event()

  def held_append(*args, **kwargs):
    entered.set()
    assert release.wait(timeout=10), 'legacy append was not released'
    return append(*args, **kwargs)

  monkeypatch.setattr(legacy, 'append_records', held_append)
  with (
    _dual_server(legacy, provisioned, pool_size=pool_size) as url,
    NetworkStore(url, 'admin') as client,
    http_connection(url) as operator,
    psycopg.connect(make_conninfo(**provisioned), autocommit=True) as database,
    ThreadPoolExecutor(1) as client_workers,
    ExitStack() as signals,
  ):
    assert _response(url, 'POST', '/v1/trails', payload=_legacy_start(trail_id))[0] == 201
    assert client.begin_import(source)['created']
    signals.callback(release.set)
    inflight = client_workers.submit(_legacy_append, url, trail_id, 'before freeze')
    assert entered.wait(timeout=10), 'legacy append did not acquire the transition lock'
    with http_request(operator, 'POST', '/v2/admin/freeze', token='admin') as freezing:
      assert freezing.status == 200
      assert freezing.readline() == b'\n'
      _wait_for_freeze_to_queue(database)
      assert _legacy_append(url, trail_id, 'append behind freeze', offset=2)[0] == 503
      assert (
        _response(
          url,
          'POST',
          f'/v2/admin/trails/{source["id"]}/import/rows',
          token='admin',
          payload={'offset': 0, 'records': [imported_record]},
        )[0]
        == 503
      )
      assert database.execute('SELECT frozen FROM transition').fetchone() == (False,)
      release.set()
      assert json.loads(freezing.read()) == {
        'result': {'frozen': True, 'serving': 'legacy', 'final': False}
      }
    assert inflight.result(timeout=10)[0] == 200
    client.unfreeze()
    assert client.check(source['id'])[0]['extent'] == 0
    assert legacy.get_trail(trail_id)['extent'] == 2


def test_sweep_only_runs_on_unfrozen_legacy(provisioned):
  sweeps = []

  def sweep():
    sweeps.append(True)
    return ['expired-trail']

  with TransitionStore(provisioned, workers=1) as transition:
    assert transition.sweep_legacy(sweep) == ['expired-trail']
    transition.freeze()
    assert transition.sweep_legacy(sweep) == []
    transition.cutover({'starts': {}, 'pointers': {}})
    transition.unfreeze()
    assert transition.sweep_legacy(sweep) == []
  assert len(sweeps) == 1


def test_writes_fail_closed_when_state_cannot_be_read(provisioned, tmp_path):
  legacy = LegacyLocalStore(tmp_path)
  request = _legacy_start(lulid())
  with _dual_server(legacy, provisioned) as url:
    _statements(provisioned, DROP_TRANSITION)
    assert _response(url, 'POST', '/v1/trails', payload=request)[0] == 503
    assert _response(url, 'POST', '/v2/trails', payload=start_request())[0] == 503
    assert _response(url, 'GET', '/health', token='unknown')[0] == 200
  assert legacy.list_trails()['trails'] == []


@pytest.mark.parametrize('missing', ['transition', 'transition_starts', 'transition_pointers'])
def test_dual_server_must_open_all_tables_before_listening(
  provisioned, tmp_path, monkeypatch, missing
):
  with psycopg.connect(make_conninfo(**provisioned)) as database:
    database.execute(sql.SQL('DROP TABLE {}').format(sql.Identifier(missing)))
  secrets = _secrets(
    tmp_path,
    {'trails': {'backend': 'postgres', 'connection': provisioned, 'legacy': {'backend': 'local'}}},
  )
  monkeypatch.setattr(server.web, 'run_app', lambda *args, **kwargs: pytest.fail('server listened'))
  with (
    credentials.as_default_store(secrets),
    pytest.raises((psycopg.errors.UndefinedTable, TransientUnavailable), match='transition'),
  ):
    server.main(['trails-server', '--host', '127.0.0.1', '--trails-allow-no-auth'])


def test_standalone_server_starts_without_transition_tables(
  postgres_database, tmp_path, monkeypatch
):
  secrets = _secrets(
    tmp_path,
    {
      'trails': {'backend': 'postgres', 'connection': postgres_database},
      'trails_tokens': {
        'tokens': {'recorder': {'token': ALL_PERMISSIONS, 'permissions': ['write']}}
      },
    },
  )

  def listen(app, **kwargs):
    with serve(app) as url:
      assert _response(url, 'POST', '/v2/trails', payload=start_request())[0] == 201
      assert _response(url, 'GET', '/v1/trails')[0] == 404
      assert _response(url, 'POST', '/v2/admin/freeze')[0] == 404
      assert (
        _response(url, 'POST', '/v2/trails', token='unknown', payload=start_request())[0] == 401
      )

  monkeypatch.setattr(server.web, 'run_app', listen)
  with credentials.as_default_store(secrets):
    server.main(['trails-server'])


def test_dual_server_opens_both_stores_from_credentials(provisioned, tmp_path, monkeypatch):
  secrets = _secrets(
    tmp_path,
    {
      'trails': {'backend': 'postgres', 'connection': provisioned, 'legacy': {'backend': 'local'}},
    },
  )
  monkeypatch.setattr('bro.trails.legacy.store.local_root', lambda: tmp_path / 'legacy')
  entries = tmp_path / 'entries.json'
  entries.write_text(
    json.dumps(
      [
        {'group': 'bro.trail_projectors', 'name': 'bro'},
        {'group': 'bro.trail_formats', 'name': 'bro'},
        {'group': 'bro.llm.wires', 'name': 'responses'},
      ]
    )
  )

  def listen(app, **kwargs):
    with serve(app) as url:
      assert _response(url, 'POST', '/v1/trails', payload=_legacy_start(lulid()))[0] == 201
      assert _response(url, 'GET', '/v2/trails')[1]['trails'] == []
      with NetworkStore(url, 'admin') as operator:
        assert operator.freeze()['frozen']
      assert _response(url, 'POST', '/v1/trails', payload=_legacy_start(lulid()))[0] == 503

  monkeypatch.setattr(server.web, 'run_app', listen)
  with credentials.as_default_store(secrets):
    server.main(
      ['trails-server', '--host', '127.0.0.1', '--trails-allow-no-auth', '--entries', str(entries)]
    )


def test_failed_cutover_rolls_back_the_file_and_leaves_legacy_serving(provisioned):
  pointer_id = lulid()
  with psycopg.connect(make_conninfo(**provisioned)) as database:
    database.execute('INSERT INTO transition_pointers VALUES (%s, 0, 0)', (pointer_id,))
  with TransitionStore(provisioned, workers=1) as transition:
    frozen = transition.freeze()
    with pytest.raises(psycopg.errors.UniqueViolation):
      transition.cutover(
        {
          'starts': {lulid(): record_sha256('start')},
          'pointers': {pointer_id: {'step': 12, 'index': 2}},
        }
      )
    assert transition.transition() == frozen
    with psycopg.connect(make_conninfo(**provisioned)) as database:
      assert database.execute('SELECT * FROM transition_starts').fetchall() == []
    assert transition.reset() == frozen
    with psycopg.connect(make_conninfo(**provisioned)) as database:
      assert database.execute('SELECT * FROM transition_pointers').fetchall() == []


def test_dual_server_refuses_a_proxied_legacy_backend_before_listening(
  provisioned, tmp_path, monkeypatch
):
  secrets = _secrets(
    tmp_path,
    {
      'trails': {
        'backend': 'postgres',
        'connection': provisioned,
        'legacy': {'base_url': 'https://legacy.example.test', 'token': 'legacy-token'},
      },
    },
  )
  monkeypatch.setattr(server.web, 'run_app', lambda *args, **kwargs: pytest.fail('server listened'))
  with credentials.as_default_store(secrets), pytest.raises(ValueError, match='dynamo or local'):
    server.main(['trails-server', '--host', '127.0.0.1', '--trails-allow-no-auth'])
