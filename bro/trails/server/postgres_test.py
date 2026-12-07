import json
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from shutil import copytree
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow

from bro.trails.contract_test_helper import (
  Clock,
  LocalFactory,
  Projection,
  StoreContract,
  StoreFactory,
  clock as clock,
  projection as projection,
  start_request,
  transfer_between,
)
from bro.trails.local import LocalStore
from bro.trails.model import Fold, RowEntry, StoredHeader, trail_sha256
from bro.trails.network import NetworkStore
from bro.trails.server import postgres
from bro.trails.server.loopback_test_helper import ALL_PERMISSIONS, NetworkFactory, serve_store
from bro.trails.server.postgres import PostgresStore
from bro.trails.server.postgres_test_helper import (
  PostgresCluster,
  postgres_cluster as postgres_cluster,
  postgres_database as postgres_database,
)
from bro.trails.store import (
  AppendConflict,
  InvalidRequest,
  TrailCollision,
  TrailsStore,
  TransientUnavailable,
  build_store,
)
from bro.trails.transfer import export_trails, import_layout


@dataclass
class PostgresFactory:
  cluster: PostgresCluster
  projection: Projection
  clock: Clock
  patch: pytest.MonkeyPatch
  cleanup: ExitStack

  def __call__(self, name: str) -> TrailsStore:
    connection = self.cleanup.enter_context(self.cluster.database())
    return PostgresStore(connection, workers=2, projector_for=self.projection.get, clock=self.clock)

  def after_index_refresh(self, store: TrailsStore, callback: Callable[[], None]) -> None:
    assert isinstance(store, PostgresStore)
    refresh = store._refresh_index

    def after(trail_id: str, deadline: float) -> None:
      refresh(trail_id, deadline)
      callback()

    self.patch.setattr(store, '_refresh_index', after)


@pytest.fixture
def postgres_factory(
  postgres_cluster: PostgresCluster,
  projection: Projection,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
) -> Iterator[StoreFactory]:
  with ExitStack() as cleanup:
    yield PostgresFactory(postgres_cluster, projection, clock, monkeypatch, cleanup)


@pytest.fixture(params=['postgres', 'network-postgres'])
def stores(
  request: pytest.FixtureRequest, postgres_factory: StoreFactory
) -> Iterator[StoreFactory]:
  with ExitStack() as cleanup:
    if request.param == 'postgres':
      yield postgres_factory
    else:
      yield NetworkFactory(postgres_factory, postgres_factory.after_index_refresh, cleanup)


class TestPostgresContract(StoreContract):
  stamped_without_projector_errors = (TransientUnavailable, InvalidRequest)


_LOCAL_KINDS = ('local', 'network-local')
_POSTGRES_KINDS = ('postgres', 'network-postgres')


@pytest.mark.parametrize(
  ('source', 'destination'),
  [
    (source, destination)
    for source, destination in product(_LOCAL_KINDS + _POSTGRES_KINDS, repeat=2)
    if source != destination and (source in _POSTGRES_KINDS or destination in _POSTGRES_KINDS)
  ],
)
def test_transfer_between_stores(
  postgres_factory: StoreFactory,
  tmp_path: Path,
  projection: Projection,
  clock: Clock,
  monkeypatch: pytest.MonkeyPatch,
  source: str,
  destination: str,
) -> None:
  local = LocalFactory(tmp_path, projection, clock, monkeypatch)
  with ExitStack() as cleanup:
    factories: dict[str, StoreFactory] = {
      'local': local,
      'network-local': NetworkFactory(local, local.after_index_refresh, cleanup),
      'postgres': postgres_factory,
      'network-postgres': NetworkFactory(
        postgres_factory, postgres_factory.after_index_refresh, cleanup
      ),
    }
    transfer_between(factories[source], factories[destination], tmp_path)


def test_two_starts_and_two_appenders(postgres_database: dict[str, str]) -> None:
  request = start_request()
  trail_id = request['id']
  starting = Barrier(2, timeout=10)
  appending = Barrier(2, timeout=10)
  with PostgresStore(postgres_database, workers=2) as store, ThreadPoolExecutor(2) as workers:

    def start(_: int) -> bool:
      starting.wait()
      return store.start_trail(request)['created']

    assert sorted(workers.map(start, range(2))) == [False, True]

    def append(text: str) -> str | None:
      appending.wait()
      try:
        assert store.append_records(trail_id, 0, [text])['appended'] == 1
      except AppendConflict as error:
        assert error.extent == 1
        return None
      return text

    winners = [text for text in workers.map(append, ['first', 'second']) if text is not None]
    assert len(winners) == 1
    assert [row['record'] for row in store.get_rows(trail_id)['rows']] == winners


def _ledger(config: dict[str, str]) -> list[tuple[int, int]]:
  with psycopg.connect(make_conninfo(**config)) as connection:
    return connection.execute(
      'SELECT revision, floor FROM schema_revisions ORDER BY revision'
    ).fetchall()


def test_two_stores_migrate_the_same_empty_database(
  postgres_cluster: PostgresCluster,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  ready = Barrier(2, timeout=10)
  apply_revisions = postgres.apply_revisions

  def together(*args: Any) -> None:
    ready.wait()
    apply_revisions(*args)

  def open_store(config: dict[str, str]) -> None:
    with PostgresStore(config, workers=1) as store:
      assert store.check() == []

  monkeypatch.setattr(postgres, 'apply_revisions', together)
  with postgres_cluster.database(empty=True) as config, ThreadPoolExecutor(2) as workers:
    list(workers.map(open_store, [config, config]))
    assert _ledger(config) == [(1, 1)]


@pytest.mark.parametrize('floor', [1, 2])
def test_schema_revision_and_compatibility_floor(
  postgres_database: dict[str, str],
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  floor: int,
) -> None:
  original = postgres.SCHEMA_DIRECTORY
  newer = tmp_path / 'schema'
  copytree(original, newer)
  statement = (
    'CREATE TABLE added (a integer)' if floor == 1 else 'ALTER TABLE trails DROP record_id'
  )
  (newer / '0002_change.sql').write_text(f'-- floor: {floor}\n{statement};\n')
  with monkeypatch.context() as patch:
    patch.setattr(postgres, 'SCHEMA_DIRECTORY', newer)
    for _ in range(2):
      with PostgresStore(postgres_database, workers=1):
        assert _ledger(postgres_database) == [(1, 1), (2, floor)]
  if floor == 1:
    with PostgresStore(postgres_database, workers=1) as older:
      assert older.start_trail(start_request())['created']
  else:
    with pytest.raises(ValueError, match='server schema revision 1.*database revision 2.*floor 2'):
      PostgresStore(postgres_database, workers=1)


def test_existing_empty_schema_ledger_is_revision_zero(postgres_cluster: PostgresCluster) -> None:
  with postgres_cluster.database(empty=True) as config:
    with psycopg.connect(make_conninfo(**config)) as connection:
      connection.execute("""
        CREATE TABLE schema_revisions (revision integer PRIMARY KEY, floor integer NOT NULL,
                                       applied_at timestamptz NOT NULL)
      """)
    with PostgresStore(config, workers=1) as store:
      assert store.start_trail(start_request())['created']
    assert _ledger(config) == [(1, 1)]


def test_bytewise_listing_and_exact_json(postgres_database: dict[str, str], clock: Clock) -> None:
  with PostgresStore(postgres_database, workers=1, clock=clock) as store:
    request = start_request()
    run = {**request['run'], 'launch': 'contains\x00nul', 'recipe': {'z': 1, 'a': 2}}
    expected = json.loads(json.dumps(run))
    for trail_id in ('Z', 'a', 'A', 'z', '0'):
      header = cast(
        StoredHeader,
        {
          **request,
          'id': trail_id,
          'schema': 1,
          'started_at': '2026-11-30T12:00:00.000000Z',
          'last_alive_at': '2026-11-30T12:00:00.000000Z',
          'end': None,
          'extent': 0,
          'tools': [],
          'run': run,
        },
      )
      store.begin_import(header)
      store.seal_import(trail_id, trail_sha256(()))
    ordered = list(store.iter_trails(limit=2))
    assert [header['id'] for header in ordered] == ['z', 'a', 'Z', 'A', '0']
    assert ordered[0]['run'] == expected
    assert list(ordered[0]['run'].get('recipe', {})) == ['z', 'a']
    with psycopg.connect(make_conninfo(**postgres_database)) as database:
      saved = database.execute("SELECT run::text FROM trails WHERE id = 'z'").fetchone()
      collations = database.execute("""
        SELECT a.attname, c.collname FROM pg_attribute a JOIN pg_collation c ON a.attcollation = c.oid
        WHERE a.attrelid = 'trails'::regclass AND a.attname IN ('id', 'started_at')
      """).fetchall()
    assert dict(collations) == {'id': 'C', 'started_at': 'C'}
    assert saved is not None and '\\u0000' in saved[0]
    assert saved[0].index('"z"') < saved[0].index('"a"')


def test_lost_connection_is_transient_and_replaced(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  with PostgresStore(postgres_database, workers=1) as store:
    trail_id = store.start_trail(start_request())['id']
    header = store._header
    terminated: list[int] = []

    def disconnect(database: psycopg.Connection[DictRow], trail_id: str):
      pid = database.info.backend_pid
      with psycopg.connect(make_conninfo(**postgres_database)) as administrator:
        assert administrator.execute(
          'SELECT pg_terminate_backend(%s, 5000)', (pid,)
        ).fetchone() == (True,)
      terminated.append(pid)
      return header(database, trail_id)

    with monkeypatch.context() as patch:
      patch.setattr(store, '_header', disconnect)
      with pytest.raises(TransientUnavailable):
        store.get_trail(trail_id)
    assert store.get_trail(trail_id)['id'] == trail_id
    with store._transaction(read=True) as database:
      assert database.info.backend_pid != terminated[0]


def test_iam_mints_a_token_for_each_connection(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  requests = []
  passwords = []

  def mint(**arguments: Any) -> str:
    requests.append(arguments)
    return f'token-{len(requests)}'

  def client(service: str, *, region_name: str) -> SimpleNamespace:
    assert (service, region_name) == ('rds', 'example-region')
    return SimpleNamespace(generate_db_auth_token=mint)

  connect = psycopg.Connection.connect

  def redirect(conninfo: str = '', **kwargs: Any) -> psycopg.Connection:
    parsed = conninfo_to_dict(conninfo)
    assert parsed['sslmode'] == 'verify-full'
    passwords.append(parsed['password'])
    return connect(make_conninfo(**postgres_database), **kwargs)

  monkeypatch.setitem(sys.modules, 'boto3', SimpleNamespace(client=client))
  monkeypatch.setattr(psycopg.Connection, 'connect', staticmethod(redirect))
  with PostgresStore(
    {
      'host': 'example.test',
      'port': 5433,
      'dbname': 'trails',
      'user': 'writer',
      'sslmode': 'verify-full',
    },
    iam_region='example-region',
    workers=1,
  ) as store:
    with store._transaction() as database:
      database.close()
    assert store.check() == []
  assert passwords == ['token-1', 'token-2']
  assert requests == [{'DBHostname': 'example.test', 'Port': 5433, 'DBUsername': 'writer'}] * 2


@pytest.mark.parametrize(
  'invalid',
  [
    {'connection': None},
    {'connection': {'dbname': 'trails', 'user': 'writer'}},
    {'connection': {'host': 'db', 'dbname': 'trails', 'user': 'writer', 'typo': 1}},
    {'connection': {'host': 'db', 'dbname': 'trails', 'user': 'writer', 'port': False}},
    {'iam_region': None},
    {'iam_region': ''},
    {'iam_region': 'region'},
    {
      'iam_region': 'region',
      'connection': {
        'host': 'db',
        'dbname': 'trails',
        'user': 'writer',
        'password': 'provided',
        'sslmode': 'verify-full',
      },
    },
    {'extra': True},
  ],
)
def test_refuses_invalid_credentials(invalid: dict) -> None:
  with pytest.raises(InvalidRequest):
    build_store(
      {
        'backend': 'postgres',
        'connection': {'host': 'db', 'dbname': 'trails', 'user': 'writer'},
        **invalid,
      }
    )


def test_local_postgres_round_trip(postgres_database: dict[str, str], tmp_path: Path) -> None:
  request = start_request()
  trail_id = request['id']
  with (
    LocalStore(tmp_path / 'local') as source,
    build_store({'backend': 'postgres', 'connection': postgres_database}) as remote,
    LocalStore(tmp_path / 'returned') as returned,
  ):
    harness = 'harness\x00' + 'x' * 3000
    bro = 'bro\x00name'
    request['run'] = {**request['run'], 'harness': harness, 'bro': bro}
    request['record'] = {**request['record'], 'id': 'record\x00id', 'version': 2**80}
    source.start_trail(request)
    source.append_records(trail_id, 0, ['\x00', 'a\u2028b', 'a\nb'])
    source.end_trail(trail_id, 'ok')
    export_trails(source, [trail_id], tmp_path / 'outgoing')
    import_layout(tmp_path / 'outgoing', remote)
    export_trails(remote, [trail_id], tmp_path / 'incoming')
    import_layout(tmp_path / 'incoming', returned)
    assert source.check() == remote.check() == returned.check()
    assert remote.get_trail(trail_id) == returned.get_trail(trail_id) == source.get_trail(trail_id)
    assert remote.list_trails(harness=harness, bro=bro)['trails'] == [source.get_trail(trail_id)]
    assert not remote.list_trails(harness=harness + 'x')['trails']


def test_export_snapshot_survives_replacement(postgres_database: dict[str, str]) -> None:
  request = start_request()
  trail_id = request['id']
  with PostgresStore(postgres_database, workers=2) as store:
    store.start_trail(request)
    store.append_records(trail_id, 0, ['original'] * 300)
    with store.export_snapshot(trail_id) as (header, rows):
      assert header['extent'] == 300
      assert next(rows)['record'] == 'original'
      store.delete_trail(trail_id)
      store.start_trail(request)
      store.append_records(trail_id, 0, ['replacement'] * 300)
      assert [row['record'] for row in rows] == ['original'] * 299
    assert store.get_row(trail_id, 0)['record'] == 'replacement'


def test_newer_index_survives_older_store_operations(postgres_database: dict[str, str]) -> None:
  older = Projection(revision=9)
  newer = Projection(revision=10)
  with (
    PostgresStore(postgres_database, workers=1, projector_for=newer.get) as writer,
    PostgresStore(postgres_database, workers=1, projector_for=older.get) as store,
  ):
    trail_id = writer.start_trail(start_request())['id']
    writer.append_records(trail_id, 0, ['first'])
    stamp = writer.get_trail(trail_id)['index']
    first = writer.get_row(trail_id, 0)
    assert stamp is not None
    assert first['index'] is not None

    assert store.append_records(trail_id, 1, ['second'])['extent'] == 2
    assert store.list_trails()['trails'][0]['index'] == stamp
    header = store.get_trail(trail_id)
    assert header['extent'] == 2
    assert header['index'] == stamp
    first_read, second = store.get_rows(trail_id)['rows']
    assert first_read == first
    assert second['record'] == 'second'
    assert second['index'] is None
    with pytest.raises(InvalidRequest, match=stamp['by']):
      store.reindex(trail_id)
    assert store.reindex_stale() == []

    with serve_store(store) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
      with pytest.raises(TransientUnavailable, match=f'503.*{stamp["by"]}'):
        client.get_messages(trail_id, limit=1)
      assert store.list_trails()['trails'][0]['index'] == stamp
      assert store.get_rows(trail_id)['rows'] == [first, second]


def test_lazy_refresh_rechecks_stamp_after_another_server_reindexes(
  postgres_database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
  older = Projection(revision=1)
  newer = Projection(revision=2)
  with (
    PostgresStore(postgres_database, workers=1, projector_for=older.get) as store,
    PostgresStore(postgres_database, workers=1, projector_for=newer.get) as writer,
  ):
    trail_id = store.start_trail(start_request())['id']
    writer.append_records(trail_id, 0, ['first'])
    refresh = store._refresh_index
    rebuilt_stamps = []

    def reindex_then_refresh(trail_id: str, deadline: float) -> None:
      writer.reindex(trail_id)
      rebuilt_stamps.append(writer.get_trail(trail_id)['index'])
      refresh(trail_id, deadline)

    monkeypatch.setattr(store, '_refresh_index', reindex_then_refresh)
    stamp = store.get_trail(trail_id)['index']
    assert rebuilt_stamps == [stamp]


@pytest.mark.parametrize('messages', [False, True])
def test_stalled_projector_does_not_hold_read_or_trail_lock(
  postgres_database: dict[str, str],
  projection: Projection,
  monkeypatch: pytest.MonkeyPatch,
  messages: bool,
) -> None:
  entered = Event()
  release = Event()
  finished = Event()
  original = projection.fold

  def stall(state: Fold, step: int, record: str) -> tuple[Fold, RowEntry]:
    entered.set()
    with ExitStack() as cleanup:
      cleanup.callback(finished.set)
      assert release.wait(10), 'test did not release the projector'
      return original(state, step, record)

  with PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first'])
    stamp = store.get_trail(trail_id)['index']
    projection.revision += 1
    with ThreadPoolExecutor(1) as executor, ExitStack() as signals, monkeypatch.context() as patch:
      signals.callback(release.set)
      patch.setattr(postgres, '_INDEX_TIMEOUT_SECONDS', 1.0)
      patch.setattr(projection, 'fold', stall)
      if messages:

        def read() -> None:
          with pytest.raises(TransientUnavailable, match='trails reindex'):
            store.get_messages(trail_id)
      else:

        def read() -> None:
          assert store.get_trail(trail_id)['index'] == stamp

      pending = executor.submit(read)
      assert entered.wait(5), 'projector did not start'
      pending.result(timeout=5)
      assert not finished.is_set()
      assert store.list_trails()['trails'][0]['index'] == stamp
      store.keepalive(trail_id)
      release.set()
      assert finished.wait(5), 'projector did not finish after release'
    assert store.reindex(trail_id)['through'] == 1


@pytest.mark.parametrize('fault', ['entry', 'stamp-shape', 'stamp-json'])
def test_unpersistable_projection_does_not_lose_records(
  postgres_database: dict[str, str],
  projection: Projection,
  monkeypatch: pytest.MonkeyPatch,
  fault: str,
) -> None:
  fold = projection.fold

  def broken(state: Fold, step: int, record: str) -> tuple[Fold, RowEntry]:
    state, entry = fold(state, step, record)
    if fault == 'entry':
      return state, cast(RowEntry, {**entry, 'kind': 0})
    if fault == 'stamp-shape':
      return {**state, 'turns': -1}, entry
    return {**state, 'state': float('inf')}, entry

  with PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first'])
    initial = store.get_trail(trail_id)['index']
    with monkeypatch.context() as patch:
      patch.setattr(projection, 'fold', broken)
      assert store.append_records(trail_id, 1, ['second'])['extent'] == 2
      assert store.get_trail(trail_id)['index'] == initial
      assert store.get_row(trail_id, 1)['record'] == 'second'
      with pytest.raises(TransientUnavailable, match='trails reindex'):
        store.get_messages(trail_id)
      assert store.list_trails()['trails'][0]['index'] == initial
    assert [event.get('content') for event in store.get_messages(trail_id)['messages']] == [
      'first',
      'second',
    ]


def test_live_prepared_queries_survive_an_additive_revision(
  postgres_database: dict[str, str],
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  newer = tmp_path / 'schema'
  copytree(postgres.SCHEMA_DIRECTORY, newer)
  (newer / '0002_added.sql').write_text("""-- floor: 1
  ALTER TABLE trails ADD COLUMN spare text;
  ALTER TABLE rows ADD COLUMN spare text;
  """)
  with PostgresStore(postgres_database, workers=1) as older:
    trail_id = older.start_trail(start_request())['id']
    older.append_records(trail_id, 0, ['first'])
    for _ in range(10):
      assert older.get_row(trail_id, 0)['record'] == 'first'
      assert older.list_trails()['trails'][0]['id'] == trail_id
    with older._transaction(read=True) as database:
      prepared = [
        row['statement'] for row in database.execute('SELECT statement FROM pg_prepared_statements')
      ]
      assert any('FROM trails AS t' in statement for statement in prepared)
      assert any('FROM rows AS r' in statement for statement in prepared)
    with monkeypatch.context() as patch:
      patch.setattr(postgres, 'SCHEMA_DIRECTORY', newer)
      with PostgresStore(postgres_database, workers=1):
        pass
    assert older.get_row(trail_id, 0)['record'] == 'first'
    assert older.list_trails()['trails'][0]['id'] == trail_id
    older.append_records(trail_id, 1, ['next'])
    assert older.get_row(trail_id, 1)['record'] == 'next'


def test_duplicate_admission_reads_only_the_possible_tail(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  with PostgresStore(postgres_database, workers=1) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first', 'tail'])
    statements = []
    execute = cast(Callable[..., Any], psycopg.Connection.execute)

    def record_queries(database, statement, *args, **kwargs):
      text = statement.as_string(database) if not isinstance(statement, str) else statement
      if 'FROM rows' in text:
        statements.append(text)
      return execute(database, statement, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, 'execute', record_queries)
    with pytest.raises(TrailCollision):
      store.import_rows(trail_id, 0, ['stale'])
    with pytest.raises(AppendConflict):
      store.append_records(trail_id, 0, ['stale'])
    assert not statements
    for append in (store.import_rows, store.append_records):
      assert append(trail_id, 1, ['tail']).get('duplicate')
    assert len(statements) == 2
    assert all('SELECT sha256 FROM rows' in statement for statement in statements)


def test_check_detects_corruption_and_missing_steps(postgres_database: dict[str, str]) -> None:
  with PostgresStore(postgres_database, workers=1) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['one', 'two', 'three'])
    [original] = store.check(trail_id)
    assert original['ok']
    with psycopg.connect(make_conninfo(**postgres_database)) as database:
      database.execute('UPDATE rows SET record = %s WHERE step = 0', (b'corrupt',))
    assert store.check(trail_id) == [{**original, 'ok': False}]
    with psycopg.connect(make_conninfo(**postgres_database)) as database:
      database.execute('DELETE FROM rows WHERE step = 1')
    [damaged] = store.check(trail_id)
    assert not damaged['ok'] and damaged['digest'] != original['digest']
