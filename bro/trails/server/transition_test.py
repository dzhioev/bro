import http.client
import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bro.base import args, credentials
from bro.base.lulid import lulid
from bro.native.run_log import STEP_KINDS, RunFork, RunLog
from bro.trails import admin, network, transition_file
from bro.trails.contract_test_helper import start_request
from bro.trails.legacy import conversion
from bro.trails.legacy.local import LocalStore as LegacyLocalStore
from bro.trails.legacy.model import StartRequest
from bro.trails.legacy.network import NetworkStore as LegacyNetworkStore
from bro.trails.legacy.recording_test_helper import LegacyRecording
from bro.trails.legacy.store import (
  AppendConflict as LegacyAppendConflict,
  InvalidRequest as LegacyInvalidRequest,
  TrailCollision as LegacyCollision,
  TransientUnavailable as LegacyTransientUnavailable,
)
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
from bro.trails.record.session import ManagedSession
from bro.trails.server import postgres, server, v2
from bro.trails.server.dynamo_test_helper import emulated_dynamo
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
    recording = LegacyRecording.create(client, StartRequest.from_wire(_legacy_start(trail_id)))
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
    assert _response(url, 'POST', '/v2/list', payload={})[1]['trails'] == []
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
      assert _response(url, 'POST', path, payload=payload)[0] == 400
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
      assert _response(url, 'POST', '/v2/list', payload={})[1]['trails'] == []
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


@pytest.fixture
def recording_session(tmp_path, monkeypatch):
  monkeypatch.setenv('RIDE_SESSION_DIR', str(tmp_path / 'session'))
  monkeypatch.setenv('RIDE_BRO', 'dev')
  monkeypatch.setenv('BRO_HOLD', 'attended')
  monkeypatch.delenv('RIDE_SUMMONER', raising=False)
  return ManagedSession(
    workspace='workspace-rc',
    host='host-rc',
    host_tree='/home/dev/tree',
    boxed=True,
    ride_command='ride along workspace-rc',
    repo='/source/bro',
    repo_url='https://example.test/dev/bro',
    branch='workspace-rc',
    base_sha='abc',
  )


def _run_log(path: Path, *, fork: RunFork | None = None) -> RunLog:
  writer = RunLog(path)
  writer.start('dev', {'type': 'openai', 'model': 'gpt-5'}, 'system prompt', fork, False, 'ask')
  return writer


def _call(writer: RunLog, call_id: str, *, tools: list) -> int:
  return writer.step(
    'llm_call',
    {
      'request': {'tools': tools},
      'response': {
        'id': 'response',
        'model': 'gpt-5',
        'status': 'completed',
        'usage': {'input_tokens': 12, 'output_tokens': 8},
        'output': [
          {
            'type': 'reasoning',
            'summary': [
              {'type': 'summary_text', 'text': 'first'},
              {'type': 'summary_text', 'text': 'second'},
            ],
          },
          {'type': 'function_call', 'name': 'summon', 'call_id': call_id, 'arguments': '{}'},
          {'type': 'function_call', 'name': 'summon', 'call_id': 'other-call', 'arguments': '{}'},
        ],
      },
    },
    wire='responses',
    turn_index=0,
    call_index=1,
  )


def _step_lines(path: Path) -> list[str]:
  return [line for line in path.read_text().splitlines() if json.loads(line)['kind'] in STEP_KINDS]


def _start_payload(trail_id: str, **changes) -> dict:
  return {**_legacy_start(trail_id), 'body': {'records': []}, **changes}


def _cut_over(operator: NetworkStore, *, starts: dict[str, str] | None = None) -> None:
  operator.freeze()
  operator.cutover({'starts': {} if starts is None else starts, 'pointers': {}})
  operator.unfreeze()


def _named_native_start(path: Path, session: ManagedSession, **pointers) -> StartRequest:
  opened = json.loads(path.read_text().splitlines()[0])
  return StartRequest.from_wire(
    _start_payload(
      lulid(),
      **{name: opened[name] for name in ('bro', 'version', 'surface', 'hold', 'interactive')},
      native={'llm': opened['recipe'], 'ride_command': session.ride_command},
      location=session.location,
      git=session.git,
      **pointers,
    )
  )


def _append_native(recording: LegacyRecording, path: Path, *, tools: list | None = None) -> None:
  records = [{'run_log': 1, 'body': line} for line in _step_lines(path)[recording.extent :]]
  recording.append(records, tools={tools_sha256(tools): tools} if tools is not None else None)


def _start_claude(client, transcript: Path, line: str, **pointers) -> LegacyRecording:
  recording = LegacyRecording.create(
    client,
    StartRequest.from_wire(
      _start_payload(
        lulid(),
        harness='claude',
        interactive=True,
        surface='ride',
        native={
          'llm': {'model': 'claude'},
          'segment': transcript.stem,
          'ride_command': 'ride along',
          'harness_version': 'unknown',
        },
        **pointers,
      )
    ),
  )
  recording.append([line])
  return recording


def test_landing_two_recorders_write_through_cutover_adapter(
  provisioned, tmp_path, recording_session, caplog, capsys
):
  session = recording_session
  native_log = tmp_path / 'native.jsonl'
  writer = _run_log(native_log)
  tools = [{'name': 'summon', 'description': 'start a session'}]
  first = _call(writer, 'first-call', tools=tools)
  legacy = LegacyLocalStore(tmp_path / 'legacy')
  with (
    _dual_server(legacy, provisioned) as url,
    LegacyNetworkStore(url, 'write') as recorder_client,
    NetworkStore(url, 'read') as reader,
    NetworkStore(url, 'admin') as operator,
    credentials.as_default_store(
      _secrets(tmp_path, {'trails': {'base_url': url, 'token': 'admin'}})
    ),
  ):
    _cut_over(operator)
    recorder = LegacyRecording.create(recorder_client, _named_native_start(native_log, session))
    _append_native(recorder, native_log, tools=tools)
    native_id = recorder.trail_id
    assert reader.get_tool(tools_sha256(tools)) == tools
    native_header = reader.get_trail(native_id)
    assert native_header['record'] == {'format': 'bro', 'version': 2, 'id': native_id}
    assert native_header['run'].get('location') == session.location
    assert native_header['run'].get('git') == session.git
    assert native_header['run'].get('launch') == session.ride_command
    assert native_header['run'].get('recipe') == {'type': 'openai', 'model': 'gpt-5'}
    assert (
      f'recorder start trail_id={native_id!r} host={session.host!r} workspace={session.workspace!r}'
      in caplog.text
    )

    def summoned_at(step: int, index: int) -> dict:
      return {'trail_id': native_id, 'step_id': step, 'index': index}

    child_log = tmp_path / 'fork.jsonl'
    child_writer = _run_log(child_log, fork=RunFork(run=native_log.stem, step=first))
    child_writer.end('ok')
    child = LegacyRecording.create(
      recorder_client,
      _named_native_start(
        child_log,
        session,
        forked_from={'trail_id': native_id, 'step_id': first, 'kind': 'resume'},
        summoned_by=summoned_at(first, 2),
      ),
    )
    _append_native(child, child_log)
    child.end('ok')
    child_header = reader.get_trail(child.trail_id)
    assert child_header.get('forked_from') == {
      'trail_id': native_id,
      'step': first,
      'kind': 'resume',
    }
    assert child_header.get('summoned_by') == {
      'trail_id': native_id,
      'step': first,
      'call_id': 'first-call',
    }

    projects = tmp_path / 'projects'
    projects.mkdir()
    transcript = projects / 'claude-id.jsonl'
    lines = [
      json.dumps({'type': 'user', 'uuid': 'u1', 'message': {'role': 'user', 'content': 'hi'}})
    ]
    claude = _start_claude(
      recorder_client, transcript, lines[0], summoned_by=summoned_at(first + 1, 2)
    )
    claude_id = claude.trail_id
    assert reader.get_trail(claude_id)['record'] == {
      'format': 'claude',
      'version': 1,
      'id': transcript.stem,
    }
    assert reader.get_trail(claude_id).get('summoned_by') == {'trail_id': native_id}
    waiting = operator.complete()
    assert waiting['pointers_pending'] == waiting['versions_pending'] == 1
    assert waiting['pointers_resolved'] == waiting['versions_declared'] == 0

    second = _call(writer, 'late-call', tools=tools)
    assert second == first + 1
    writer.end('ok')
    _append_native(recorder, native_log)
    recorder.end('ok')
    release = '2.3.45'
    lines += [
      json.dumps(
        {
          'type': 'user',
          'uuid': f'u{i}',
          'version': version,
          'message': {'role': 'user', 'content': f'line {i}'},
        }
      )
      for i, version in enumerate((release, '3.4.56'), 2)
    ]
    claude.append(lines[1:])
    claude.end('ok')

    dropped = lulid()
    assert (
      _response(
        url,
        'POST',
        '/v1/trails',
        payload=_start_payload(dropped, summoned_by=summoned_at(first, 1)),
      )[0]
      == 201
    )
    assert reader.get_trail(dropped).get('summoned_by') == {'trail_id': native_id}

    assert admin.main(['trails', 'complete']) == 0
    completed = json.loads(capsys.readouterr().out)
    assert completed['pointers_resolved'] == completed['versions_declared'] == 1
    assert completed['pointers_pending'] == completed['versions_pending'] == 0
    claude_header = reader.get_trail(claude_id)
    assert claude_header.get('summoned_by') == {
      'trail_id': native_id,
      'step': second,
      'call_id': 'late-call',
    }
    assert claude_header['run'].get('harness_version') == release
    assert operator.complete()['pointers_resolved'] == 0
    assert operator.complete()['versions_declared'] == 0

    for trail_id, expected in ((native_id, _step_lines(native_log)), (claude_id, lines)):
      rows = reader.get_rows(trail_id)['rows']
      assert [row['record'] for row in rows] == expected
      assert [row['sha256'] for row in rows] == [record_sha256(line) for line in expected]
      end = reader.get_trail(trail_id)['end']
      assert end is not None and 'reason' in end and end['reason'] == 'ok'
    index = reader.get_trail(native_id)['index']
    assert index is not None and index['kinds']['llm_call'] == 2
    assert [
      item.get('content')
      for item in reader.get_messages(claude_id, types=['user_input'])['messages']
    ] == [
      'hi',
      'line 2',
      'line 3',
    ]
    assert not list(legacy.iter_trails())


def test_running_recorder_retries_start_by_digest_and_sends_held_batch(
  provisioned, tmp_path, monkeypatch, recording_session
):
  log = tmp_path / 'running.jsonl'
  writer = _run_log(log)
  legacy = LegacyLocalStore(tmp_path / 'legacy')
  original_start = legacy.start_trail
  requests: list[StartRequest] = []

  def capture(start: StartRequest) -> dict:
    requests.append(start)
    return original_start(start)

  monkeypatch.setattr(legacy, 'start_trail', capture)
  monkeypatch.setattr('bro.trails.legacy.network._HARD_RETRY_DELAYS_SECONDS', ())
  with (
    _dual_server(legacy, provisioned) as url,
    LegacyNetworkStore(url, 'write') as client,
    NetworkStore(url, 'read') as reader,
    NetworkStore(url, 'admin') as operator,
  ):
    recorder = LegacyRecording.create(client, _named_native_start(log, recording_session))
    _append_native(recorder, log)
    [request] = requests
    trail_id = request.id
    assert trail_id is not None
    digest = legacy.get_trail(trail_id)['start_sha256']
    assert digest == request.start_sha256
    [first] = _step_lines(log)
    operator.freeze()
    writer.step('user_input', 'held through the cutover', turn_index=1)
    with pytest.raises(LegacyTransientUnavailable, match='HTTP 503'):
      _append_native(recorder, log)
    assert legacy.get_trail(trail_id)['extent'] == 1

    converted = start_request()
    converted['id'] = trail_id
    converted['record']['id'] = trail_id
    converted['record']['format'] = 'bro'
    converted['record']['version'] = 2
    converted['run']['harness'] = 'bro'
    converted['run']['version'] = 'conversion-fill'
    with LocalStore(tmp_path / 'converted') as source:
      source.start_trail(converted)
      source.append_records(trail_id, 0, [first])
      header = exported_header(source.get_trail(trail_id))
    assert operator.begin_import(header)['created']
    operator.import_rows(trail_id, 0, [first])
    operator.seal_import(trail_id, trail_sha256([record_sha256(first)]))
    operator.cutover({'starts': {trail_id: digest}, 'pointers': {}})
    operator.unfreeze()

    assert client.start_trail(request) == {
      'id': trail_id,
      'started_at': header['started_at'],
      'extent': 1,
      'created': False,
    }
    with pytest.raises(LegacyCollision):
      client.start_trail(replace(request, surface='different'))
    _append_native(recorder, log)
    assert legacy.get_trail(trail_id)['extent'] == 1
    assert reader.get_trail(trail_id)['run'].get('version') == 'conversion-fill'
    assert [row['record'] for row in reader.get_rows(trail_id)['rows']] == _step_lines(log)
    held = {'run_log': 1, 'body': _step_lines(log)[1]}
    assert client.append_records(trail_id, 1, [held]) == {
      'extent': 2,
      'appended': 0,
      'duplicate': True,
    }
    with pytest.raises(LegacyAppendConflict) as error:
      client.append_records(trail_id, 1, [{**held, 'body': 'other record'}])
    assert (error.value.expected, error.value.actual) == (1, 2)
    assert client.append_records(trail_id, 2, []) == {'extent': 2, 'appended': 0}
    old_liveness = reader.get_trail(trail_id)['last_alive_at']
    client.keepalive(trail_id)
    assert reader.get_trail(trail_id)['last_alive_at'] > old_liveness


def test_old_recorder_refusals_name_the_installation_and_log_location(
  provisioned, tmp_path, caplog
):
  location = {'host': 'old-host', 'workspace': 'old-workspace'}
  legacy = LegacyLocalStore(tmp_path / 'legacy')
  with (
    _dual_server(legacy, provisioned) as url,
    NetworkStore(url, 'admin') as operator,
    LegacyNetworkStore(url, 'write') as client,
  ):
    start = start_request()
    trail_id = start['id']
    start['run']['location'] = location
    with LocalStore(tmp_path / 'converted') as source:
      source.start_trail(start)
      header = exported_header(source.get_trail(trail_id))
    operator.begin_import(header)
    operator.seal_import(trail_id, trail_sha256([]))
    _cut_over(operator)

    base = _start_payload(trail_id, location=location)
    for payload in (
      {key: value for key, value in base.items() if key != 'id'},
      {**base, 'lineage': {}, 'location': {'host': 'request-host'}},
      {**base, 'body': {'records': ['old']}},
    ):
      status, answer = _response(url, 'POST', '/v1/trails', payload=payload, token='write')
      assert status == 400 and 'update the installation' in answer['error']
    for operation in (
      lambda: client.append_records(trail_id, 0, []),
      lambda: client.end_trail(trail_id, 'ok'),
      lambda: client.keepalive(trail_id),
    ):
      with pytest.raises(LegacyInvalidRequest, match='update the installation'):
        operation()
    missing = lulid()
    with pytest.raises(LegacyInvalidRequest, match='update the installation'):
      client.keepalive(missing)
    events = [
      record.getMessage().split('recorder ', 1)[1]
      for record in caplog.records
      if 'recorder update-required' in record.getMessage()
    ]
    assert events == [
      "update-required trail_id=None host='old-host' workspace='old-workspace'",
      f"update-required trail_id={trail_id!r} host='request-host' workspace='old-workspace'",
      *[f"update-required trail_id={trail_id!r} host='old-host' workspace='old-workspace'"] * 4,
      f'update-required trail_id={missing!r} host=None workspace=None',
    ]


def test_adapter_validates_declarations_and_record_envelopes(provisioned, tmp_path):
  with (
    _dual_server(LegacyLocalStore(tmp_path), provisioned) as url,
    LegacyNetworkStore(url, 'write') as client,
    NetworkStore(url, 'read') as reader,
    NetworkStore(url, 'admin') as operator,
  ):
    with pytest.raises(InvalidRequest, match='complete requires the postgres store'):
      operator.complete()
    _cut_over(operator)
    trail_id = lulid()
    for change in (
      {'harness': 'other'},
      {'subject': 'not declared'},
      {'native': {'llm': {}, 'segment': 'wrong-for-native'}},
      {'body': {'records': [], 'unknown': True}},
      {'hold': []},
      {'forked_from': {'trail_id': lulid(), 'step_id': 0}},
    ):
      assert (
        _response(url, 'POST', '/v1/trails', payload=_start_payload(trail_id, **change))[0] == 400
      )
    assert _response(url, 'POST', '/v2/admin/complete', token='write')[0] == 403
    known_release = '2.7.4'
    summoner = lulid()
    request = StartRequest.from_wire(
      _start_payload(
        trail_id,
        harness='claude',
        native={'llm': {}, 'segment': 'claude-record', 'harness_version': known_release},
        summoned_by={'trail_id': summoner, 'step_id': 42},
      )
    )
    assert client.start_trail(request)['created']
    header = reader.get_trail(trail_id)
    assert header['run'].get('harness_version') == known_release
    assert header.get('summoned_by') == {'trail_id': summoner}
    with pytest.raises(LegacyInvalidRequest, match='record shape'):
      client.append_records(trail_id, 0, [{'run_log': 1, 'body': 'bad for Claude'}])
    raw = 'not JSON, but the recorder text is opaque'
    assert client.append_records(trail_id, 0, [raw])['appended'] == 1
    assert reader.get_row(trail_id, 0)['record'] == raw
    assert operator.complete()['versions_declared'] == 0


def test_deleting_an_adapted_trail_detaches_its_legacy_recorder(provisioned, tmp_path):
  with (
    _dual_server(LegacyLocalStore(tmp_path), provisioned) as url,
    LegacyNetworkStore(url, 'write') as legacy,
    NetworkStore(url, 'write') as writer,
    NetworkStore(url, 'admin') as operator,
  ):
    _cut_over(operator)
    request = start_request()
    trail_id = request['id']
    old = StartRequest.from_wire(
      _start_payload(trail_id, summoned_by={'trail_id': lulid(), 'step_id': 0, 'index': 1})
    )
    assert legacy.start_trail(old)['created']
    assert operator.complete()['pointers_pending'] == 1

    operator.delete_trail(trail_id)
    assert writer.start_trail(request)['created']
    with pytest.raises(LegacyCollision):
      legacy.start_trail(old)
    with pytest.raises(LegacyInvalidRequest, match='update the installation'):
      legacy.append_records(trail_id, 0, [{'run_log': 1, 'body': 'from the deleted trail'}])
    assert operator.complete()['pointers_pending'] == 0


def test_repeating_a_start_is_retryable_when_the_winner_is_deleted(
  provisioned, tmp_path, monkeypatch
):
  with (
    _dual_server(LegacyLocalStore(tmp_path), provisioned) as url,
    NetworkStore(url, 'admin') as operator,
  ):
    _cut_over(operator)
    trail_id = lulid()
    payload = _start_payload(trail_id)
    assert _response(url, 'POST', '/v1/trails', payload=payload)[0] == 201
    repeat = TransitionStore._repeat_start

    def delete_before_lock(store, database, repeated_id, digest):
      assert repeated_id == trail_id
      operator.delete_trail(repeated_id)
      return repeat(store, database, repeated_id, digest)

    monkeypatch.setattr(TransitionStore, '_repeat_start', delete_before_lock)
    assert _response(url, 'POST', '/v1/trails', payload=payload)[0] == 503
    assert _response(url, 'POST', '/v1/trails', payload=payload)[0] == 201


@pytest.fixture
def moving_store(provisioned, tmp_path):
  with emulated_dynamo() as (legacy, _, _, _):
    app = server.create_app(legacy, TOKENS, admin=legacy, v2_store=TransitionStore(provisioned))
    with (
      serve(app) as url,
      LegacyNetworkStore(url, ALL_PERMISSIONS) as recorder_client,
      NetworkStore(url, 'read') as reader,
      credentials.as_default_store(
        _secrets(tmp_path, {'trails': {'base_url': url, 'token': ALL_PERMISSIONS}})
      ),
    ):
      yield recorder_client, reader


def _trails(*arguments: str | Path) -> int | None:
  return args.run_cli('bro.trails.admin', ['trails', *map(str, arguments)])


def _migration_recorder(root, session, client, *, name='native', fork=None, **pointers):
  path = root / f'{name}.jsonl'
  writer = _run_log(path, fork=fork)
  recorder = LegacyRecording.create(client, _named_native_start(path, session, **pointers))
  return path, writer, recorder


def _stage_move(snapshot: Path, converted: Path, capsys) -> None:
  assert _trails('snapshot', '--all', '--jobs', '2', '-o', snapshot) == 0
  assert _trails('convert', snapshot, '-o', converted) == 0, (converted / 'report.json').read_text()
  assert _trails('check') == 0
  assert capsys.readouterr().out.endswith('0 trails checked\n')
  assert _trails('import', '--jobs', '2', converted / 'store') == 0
  assert _trails('check', '--against', converted / 'store') == 0
  assert _trails('cutover', converted / 'transition.json') == 0


def test_move_preserves_recorders_and_projects_converted_trails(
  moving_store, recording_session, tmp_path, monkeypatch, capsys
):
  legacy, reader = moving_store
  starts: dict[str, StartRequest] = {}
  start = legacy.start_trail

  def capture_start(request: StartRequest) -> dict:
    answer = start(request)
    starts[answer['id']] = request
    return answer

  monkeypatch.setattr(legacy, 'start_trail', capture_start)
  log, writer, recorder = _migration_recorder(tmp_path, recording_session, legacy)
  tools = [{'name': 'summon', 'description': 'start a session'}]
  parent_step = _call(writer, 'summon-call', tools=tools)
  _append_native(recorder, log, tools=tools)
  parent_id = recorder.trail_id

  child_log, child_writer, child = _migration_recorder(
    tmp_path,
    recording_session,
    legacy,
    name='native-fork',
    forked_from={'trail_id': parent_id, 'step_id': parent_step, 'kind': 'resume'},
    summoned_by={'trail_id': parent_id, 'step_id': parent_step, 'index': 2},
  )
  child_writer.end('ok')
  _append_native(child, child_log)
  child.end('ok')
  child_id = child.trail_id

  transcript = tmp_path / 'claude.jsonl'
  claude_line = json.dumps(
    {
      'type': 'user',
      'uuid': 'u1',
      'version': '2.3.45',
      'message': {'role': 'user', 'content': 'claude prompt'},
    }
  )
  claude = _start_claude(legacy, transcript, claude_line)
  frozen_lines = _step_lines(log)
  assert _trails('freeze') == 0
  writer.step('user_input', 'queued during the freeze', turn_index=1)
  with pytest.raises(LegacyTransientUnavailable, match='HTTP 503'):
    _append_native(recorder, log)
  assert recorder.extent == len(frozen_lines)

  _stage_move(tmp_path / 'snapshot', tmp_path / 'converted', capsys)

  def records(trail_id: str) -> list[str]:
    return [row['record'] for row in reader.get_rows(trail_id)['rows']]

  assert records(parent_id) == frozen_lines
  assert records(child_id) == _step_lines(child_log)
  assert records(claude.trail_id) == [claude_line]
  assert reader.get_tool(tools_sha256(tools)) == tools
  child_header = reader.get_trail(child_id)
  assert child_header.get('forked_from') == {
    'trail_id': parent_id,
    'step': parent_step,
    'kind': 'resume',
  }
  assert child_header.get('summoned_by') == {
    'trail_id': parent_id,
    'step': parent_step,
    'call_id': 'summon-call',
  }
  assert reader.get_messages(claude.trail_id)['messages'][0].get('content') == 'claude prompt'

  assert _trails('unfreeze') == 0
  repeated = legacy.start_trail(starts[parent_id])
  assert repeated['id'] == parent_id and repeated['created'] is False
  assert repeated['extent'] == len(frozen_lines)
  _append_native(recorder, log)
  assert records(parent_id) == _step_lines(log)
  assert reader.get_messages(parent_id)['messages'][-1].get('content') == 'queued during the freeze'


def test_move_normalises_legacy_header_times_in_parallel(moving_store, tmp_path):
  legacy, reader = moving_store
  parent, microseconds, seconds, child = [lulid() for _ in range(4)]
  instant = '2026-06-01T10:59:04.000000Z'
  cases = {
    parent: {'started_at': ('2026-06-01T10:59:04.000Z', instant)},
    microseconds: {
      'last_alive_at': ('2026-06-01T10:59:05.123456+00:00', '2026-06-01T10:59:05.123456Z'),
      'end.at': ('2026-06-01T10:59:06.654321+00:00', '2026-06-01T10:59:06.654321Z'),
    },
    seconds: {
      'last_alive_at': ('2026-06-01T10:59:05+00:00', '2026-06-01T10:59:05.000000Z'),
      'end.at': ('2026-06-01T10:59:06+00:00', '2026-06-01T10:59:06.000000Z'),
    },
    child: {},
  }
  with LegacyLocalStore(tmp_path / 'recorded') as recorded:
    for trail_id, times in cases.items():
      line = json.dumps(
        {
          'type': 'user',
          'uuid': trail_id,
          'timestamp': instant,
          'message': {'role': 'user', 'content': trail_id},
        }
      )
      edge = {'forked_from': {'trail_id': parent, 'step_id': 0}} if trail_id == child else {}
      request = StartRequest.from_wire(
        _start_payload(
          trail_id,
          harness='claude',
          native={
            'llm': {},
            'segment': trail_id,
            'ride_command': 'ride along',
            'harness_version': '2.3.45',
          },
          body={'records': [line]},
          **edge,
        )
      )
      recorded.start_trail(request)
      header = recorded.get_trail(trail_id)
      header.update(started_at=instant, last_alive_at=instant)
      for name, (original, _) in times.items():
        if name == 'end.at':
          header['end'] = {'reason': 'ok', 'at': original}
        else:
          header[name] = original
      legacy.import_trail(header, recorded.get_steps(trail_id)['steps'])

  snapshot, parallel, serial = (tmp_path / name for name in ('snapshot', 'parallel', 'serial'))
  assert _trails('snapshot', '--all', '--jobs', '2', '-o', snapshot) == 0
  assert _trails('convert', '--jobs', '2', snapshot, '-o', parallel) == 0, (
    parallel / 'report.json'
  ).read_text()
  assert _trails('convert', '--jobs', '1', snapshot, '-o', serial) == 0

  def files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob('*') if path.is_file()}

  assert files(parallel) == files(serial)
  report = json.loads((parallel / 'report.json').read_bytes())
  assert report['inventory_count'] == report['converted_count'] == len(cases)
  assert not any(report['blocking'].values())
  assert {
    (entry['trail_id'], entry['field'], entry['before'], entry['after'])
    for entry in report['notes']['fills']
    if entry['rule'] == 'legacy_header_time'
  } == {
    (trail_id, name, original, normalised)
    for trail_id, times in cases.items()
    for name, (original, normalised) in times.items()
  }

  assert _trails('import', '--jobs', '2', parallel / 'store') == 0
  assert _trails('check', '--against', parallel / 'store') == 0
  assert reader.get_trail(child).get('forked_from') == {
    'trail_id': parent,
    'step': 0,
    'kind': 'branch',
  }
  for trail_id, times in cases.items():
    converted = reader.get_trail(trail_id)
    for name, (_, normalised) in times.items():
      if name == 'end.at':
        assert converted['end'] == {'reason': 'ok', 'at': normalised}
      else:
        assert converted[name] == normalised


def test_move_can_be_undone_before_unfreeze(moving_store, recording_session, tmp_path, capsys):
  legacy, reader = moving_store
  log, writer, recorder = _migration_recorder(tmp_path, recording_session, legacy)
  _append_native(recorder, log)
  trail_id = recorder.trail_id
  before = _step_lines(log)
  original = list(legacy.iter_steps(trail_id))
  assert _trails('freeze') == 0
  _stage_move(tmp_path / 'snapshot', tmp_path / 'converted', capsys)

  assert _trails('cutover', '--undo') == 0
  assert _trails('unfreeze') == 0

  assert list(legacy.iter_steps(trail_id)) == original
  writer.step('user_input', 'written to dynamo again', turn_index=1)
  _append_native(recorder, log)
  assert [row['body'] for row in legacy.iter_steps(trail_id)] == _step_lines(log)
  assert [row['record'] for row in reader.get_rows(trail_id)['rows']] == before


def test_move_repairs_a_conversion_but_cannot_replace_new_rows(
  moving_store, recording_session, tmp_path, monkeypatch, capsys
):
  legacy, reader = moving_store
  log, writer, recorder = _migration_recorder(tmp_path, recording_session, legacy)
  tools = [{'name': 'summon'}]
  _call(writer, 'repair-call', tools=tools)
  _append_native(recorder, log, tools=tools)
  trail_id = recorder.trail_id
  snapshot = tmp_path / 'snapshot'
  correct = tmp_path / 'correct'
  expected = _step_lines(log)
  convert_row = conversion.convert_row

  def add_trailing_space(row: dict, harness: str):
    converted = convert_row(row, harness)
    return replace(converted, record=converted.record + ' ')

  assert _trails('freeze') == 0
  with monkeypatch.context() as defective:
    defective.setattr(conversion, 'convert_row', add_trailing_space)
    _stage_move(snapshot, tmp_path / 'defective', capsys)
  assert _trails('unfreeze') == 0
  assert reader.get_row(trail_id, 0)['record'] == expected[0] + ' '
  assert _trails('convert', snapshot, '-o', correct) == 0
  assert _trails('check', '--against', correct / 'store') == 1
  assert _trails('import', correct / 'store') == 1

  exchange = network._exchange
  replies_lost = 0

  def lose_begin_reply(connection, method, path, headers, body, *, long):
    nonlocal replies_lost
    answer = exchange(connection, method, path, headers, body, long=long)
    if method == 'POST' and path.endswith('/import'):
      replies_lost += 1
      raise http.client.RemoteDisconnected('lost reply after replacing begin committed')
    return answer

  with monkeypatch.context() as disrupted:
    disrupted.setattr(network, '_exchange', lose_begin_reply)
    assert _trails('import', '--replace', correct / 'store') == 1
  assert replies_lost == 1
  assert reader.get_trail(trail_id)['extent'] == 0
  assert _trails('import', correct / 'store') == 0
  assert _trails('check', '--against', correct / 'store') == 0
  assert [row['record'] for row in reader.get_rows(trail_id)['rows']] == expected
  assert reader.get_tool(tools_sha256(tools)) == tools

  writer.step('user_input', 'recorded after cutover', turn_index=1)
  _append_native(recorder, log)
  current = reader.get_rows(trail_id)
  assert _trails('import', '--replace', correct / 'store') == 1
  assert f'cannot replace trail {trail_id}' in capsys.readouterr().err
  assert reader.get_rows(trail_id) == current
