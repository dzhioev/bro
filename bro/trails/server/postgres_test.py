import json
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import product
from multiprocessing import get_context
from os import getpid
from pathlib import Path
from queue import Queue
from selectors import DefaultSelector
from shutil import copytree
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any, Literal, cast

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import DictRow
from psycopg.types.json import Json

from bro.base import credentials
from bro.llm import wires
from bro.trails.admin import main as trails_main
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
from bro.trails.model import Fold, PermissionDenied, Record, RowEntry, StoredHeader, trail_sha256
from bro.trails.network import NetworkStore
from bro.trails.projectors import Message, Projector, empty_fold, message
from bro.trails.search import SearchQuery
from bro.trails.server import postgres, reindexer
from bro.trails.server.loopback_test_helper import ALL_PERMISSIONS, NetworkFactory, serve_store
from bro.trails.server.postgres import PostgresStore
from bro.trails.server.postgres_schema import apply_revisions, read_revisions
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
from bro.trails.transfer import export_trails, exported_header, import_layout


@dataclass
class PostgresFactory:
  cluster: PostgresCluster
  projection: Projection
  clock: Clock
  cleanup: ExitStack

  def __call__(self, name: str) -> TrailsStore:
    connection = self.cleanup.enter_context(self.cluster.database())
    return PostgresStore(connection, workers=2, projector_for=self.projection.get, clock=self.clock)


@pytest.fixture
def postgres_factory(
  postgres_cluster: PostgresCluster,
  projection: Projection,
  clock: Clock,
) -> Iterator[StoreFactory]:
  with ExitStack() as cleanup:
    yield PostgresFactory(postgres_cluster, projection, clock, cleanup)


@pytest.fixture(params=['postgres', 'network-postgres'])
def stores(
  request: pytest.FixtureRequest, postgres_factory: StoreFactory
) -> Iterator[StoreFactory]:
  with ExitStack() as cleanup:
    if request.param == 'postgres':
      yield postgres_factory
    else:
      yield NetworkFactory(postgres_factory, cleanup)


class TestPostgresContract(StoreContract):
  pass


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
  source: str,
  destination: str,
) -> None:
  local = LocalFactory(tmp_path, projection, clock)
  with ExitStack() as cleanup:
    factories: dict[str, StoreFactory] = {
      'local': local,
      'network-local': NetworkFactory(local, cleanup),
      'postgres': postgres_factory,
      'network-postgres': NetworkFactory(postgres_factory, cleanup),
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
    assert _ledger(config) == [
      (change.number, change.floor) for change in read_revisions(postgres.SCHEMA_DIRECTORY)
    ]


@pytest.mark.parametrize('backward_compatible', [True, False])
def test_schema_revision_and_compatibility_floor(
  postgres_database: dict[str, str],
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  backward_compatible: bool,
) -> None:
  original = postgres.SCHEMA_DIRECTORY
  revisions = read_revisions(original)
  latest = revisions[-1].number
  following = latest + 1
  floor = latest if backward_compatible else following
  newer = tmp_path / 'schema'
  copytree(original, newer)
  statement = (
    'CREATE TABLE added (a integer)' if backward_compatible else 'ALTER TABLE trails DROP record_id'
  )
  (newer / f'{following:04d}_change.sql').write_text(f'-- floor: {floor}\n{statement};\n')
  with monkeypatch.context() as patch:
    patch.setattr(postgres, 'SCHEMA_DIRECTORY', newer)
    for _ in range(2):
      with PostgresStore(postgres_database, workers=1):
        assert _ledger(postgres_database) == [
          *((change.number, change.floor) for change in revisions),
          (following, floor),
        ]
  if backward_compatible:
    with PostgresStore(postgres_database, workers=1) as older:
      assert older.start_trail(start_request())['created']
  else:
    with pytest.raises(
      ValueError,
      match=rf'server schema revision {latest}.*database revision {following}.*floor {floor}',
    ):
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
    assert _ledger(config) == [
      (change.number, change.floor) for change in read_revisions(postgres.SCHEMA_DIRECTORY)
    ]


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
  older = Projection(fold_revision=9)
  newer = Projection(fold_revision=10)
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
    rebuilt = store.reindex(trail_id)
    assert rebuilt['index'] is not None and rebuilt['index'].get('refused')
    assert rebuilt['index']['build'] == stamp['build']
    assert rebuilt['search'] is not None and rebuilt['search']['current']

    with serve_store(store) as url, NetworkStore(url, ALL_PERMISSIONS) as client:
      assert client.get_messages(trail_id, limit=1)['messages'][0].get('content') == 'first'
      assert store.list_trails()['trails'][0]['index'] == stamp
      assert store.get_rows(trail_id)['rows'] == [first, second]


def test_lazy_refresh_rechecks_stamp_after_another_server_reindexes(
  postgres_database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
  older = Projection(fold_revision=1)
  newer = Projection(fold_revision=2)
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


def test_stalled_projector_does_not_hold_read_or_trail_lock(
  postgres_database: dict[str, str],
  projection: Projection,
  monkeypatch: pytest.MonkeyPatch,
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
    projection.fold_revision += 1
    with ThreadPoolExecutor(1) as executor, ExitStack() as signals, monkeypatch.context() as patch:
      signals.callback(release.set)
      patch.setattr(postgres, '_INDEX_TIMEOUT_SECONDS', 1.0)
      patch.setattr(projection, 'fold', stall)

      def read() -> None:
        rebuilding = store.get_trail(trail_id)['index']
        assert rebuilding is not None and stamp is not None
        assert rebuilding['build'] != stamp['build']
        assert rebuilding['through'] == 0 and 'failed' not in rebuilding

      pending = executor.submit(read)
      assert entered.wait(5), 'projector did not start'
      pending.result(timeout=5)
      assert not finished.is_set()
      rebuilding = store.list_trails()['trails'][0]['index']
      assert rebuilding is not None and rebuilding['through'] == 0
      store.keepalive(trail_id)
      release.set()
      assert finished.wait(5), 'projector did not finish after release'
    rebuilt = store.reindex(trail_id)['index']
    assert rebuilt is not None and rebuilt['through'] == 1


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
      assert store.list_trails()['trails'][0]['index'] == initial
      failed = store.get_trail(trail_id)['index']
      assert failed is not None and initial is not None
      assert failed['through'] == initial['through'] and failed['build'] == initial['build']
      assert 'failed' in failed and failed['failed']['step'] == 1
      assert store.get_row(trail_id, 1)['record'] == 'second'
      assert [event.get('content') for event in store.get_messages(trail_id)['messages']] == [
        'first',
        'second',
      ]
      assert store.list_trails()['trails'][0]['index'] == failed
    assert [event.get('content') for event in store.get_messages(trail_id)['messages']] == [
      'first',
      'second',
    ]


def test_release_a_queries_survive_the_search_revision(postgres_cluster: PostgresCluster) -> None:
  revisions = read_revisions(postgres.SCHEMA_DIRECTORY)
  select = 'SELECT by, through, summary FROM trail_index WHERE trail_id = %s'
  insert = """
      INSERT INTO trail_index (trail_id, by, through, summary) VALUES (%s, %s, 0, %s)
      ON CONFLICT (trail_id) DO UPDATE SET by = EXCLUDED.by, through = EXCLUDED.through,
        summary = EXCLUDED.summary
    """
  trail_id = start_request()['id']
  with postgres_cluster.database(empty=True) as config:
    with psycopg.connect(make_conninfo(**config), autocommit=True) as release_a:
      with release_a.transaction():
        apply_revisions(release_a, revisions[:1])
      release_a.execute(
        """
        INSERT INTO trails (id, record_format, record_version, record_id, harness, run,
          started_at, last_alive_at, extent) VALUES (%s, 'fixture', 1, %s, %s, %s, %s, %s, 0)
        """,
        (
          trail_id,
          b'record',
          b'fixture',
          Json(start_request()['run']),
          '2026-12-01T00:00:00.000000Z',
          '2026-12-01T00:00:00.000000Z',
        ),
      )
      args = (trail_id, 'fixture@1', Json(empty_fold()))
      release_a.execute(insert, args, prepare=True)
      initial = release_a.execute(select, (trail_id,), prepare=True).fetchone()
      with PostgresStore(config, workers=1, projector_for=Projection().get) as store:
        with release_a.transaction():
          apply_revisions(release_a, revisions[:1])
        first = store.get_trail(trail_id)['index']
        assert first is not None
        release_a.execute(insert, args, prepare=True)
        assert release_a.execute(select, (trail_id,), prepare=True).fetchone() == initial
        assert store.get_trail(trail_id)['index'] == first
        with release_a.transaction():
          release_a.execute('DELETE FROM trail_index WHERE trail_id = %s', (trail_id,))
          release_a.execute(insert, args, prepare=True)
        rebuilt = store.get_trail(trail_id)['index']
        assert rebuilt is not None and rebuilt['build'] != first['build']
        assert release_a.execute(select, (trail_id,), prepare=True).fetchone() == initial


def test_live_prepared_queries_survive_an_additive_revision(
  postgres_database: dict[str, str],
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  newer = tmp_path / 'schema'
  copytree(postgres.SCHEMA_DIRECTORY, newer)
  latest = read_revisions(newer)[-1].number
  (newer / f'{latest + 1:04d}_added.sql').write_text(f"""-- floor: {latest}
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


def _entries(config: dict[str, str]) -> list[tuple]:
  with psycopg.connect(make_conninfo(**config)) as reader:
    return reader.execute("""
      SELECT step, position, type, tool_name, call_id, event, text
      FROM search_entries ORDER BY trail_id, step, position
    """).fetchall()


def test_append_writes_entries_and_both_stamps(postgres_database: dict[str, str]) -> None:
  fixture = Projection()
  call_id = 'long\0' * 3000

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None
    return replace(
      projector,
      messages=lambda step, text: [
        message(step, None, 'harness_event'),
        message(step, None, 'tool_call', tool_name='tool\0name', call_id=call_id, arguments=text),
        message(step, None, 'notification', event='event\0name', content=text),
      ],
    )

  with PostgresStore(postgres_database, workers=1, projector_for=projector_for) as store:
    trail_id = store.start_trail(start_request())['id']
    before = store.get_trail(trail_id)
    assert before['index'] is not None and before['search'] is not None
    assert before['index']['through'] == before['search']['through'] == 0
    assert before['index']['build'] != before['search']['build']
    store.append_records(trail_id, 0, ['payload\0'])
    # Listing reads the committed stamps without healing them.
    after = store.list_trails()['trails'][0]
    assert after['index'] is not None and after['search'] is not None
    assert after['index']['through'] == after['search']['through'] == after['extent'] == 1
    assert after['index']['build'] == before['index']['build']
    assert after['search']['build'] == before['search']['build']
    assert _entries(postgres_database) == [
      (0, 1, 'tool_call', b'tool\0name', call_id.encode(), None, 'payload\ufffd'),
      (0, 2, 'notification', None, None, b'event\0name', 'payload\ufffd'),
    ]


def test_export_strips_both_stamps_and_import_builds_its_own(
  postgres_database: dict[str, str], tmp_path: Path
) -> None:
  with (
    PostgresStore(postgres_database, workers=1, projector_for=Projection().get) as source,
    LocalStore(tmp_path / 'imported', projector_for=Projection().get) as destination,
  ):
    trail_id = source.start_trail(start_request())['id']
    source.append_records(trail_id, 0, ['input'])
    served = source.get_trail(trail_id)
    assert served['index'] is not None and served['search'] is not None
    assert {'index', 'search'}.isdisjoint(exported_header(served))
    layout = tmp_path / 'export'
    export_trails(source, [trail_id], layout)
    stored = json.loads((layout / 'trails' / trail_id / 'header.json').read_text())
    assert {'index', 'search'}.isdisjoint(stored)
    import_layout(layout, destination)
    assert destination.check(trail_id) == source.check(trail_id)
    index = destination.get_trail(trail_id)['index']
    assert index is not None and index['build'] != served['index']['build']


@pytest.mark.parametrize('table', ['row_index', 'search_entries'])
def test_database_refusal_rolls_back_only_the_affected_append_derivation(
  postgres_database: dict[str, str], table: str
) -> None:
  with (
    PostgresStore(postgres_database, workers=1, projector_for=Projection().get) as store,
    psycopg.connect(make_conninfo(**postgres_database), autocommit=True) as observer,
  ):
    trail_id = store.start_trail(start_request())['id']
    observer.execute(sql.SQL('ALTER TABLE {} ADD CHECK (step = 0)').format(sql.Identifier(table)))
    observer.execute(sql.SQL('LISTEN {}').format(sql.Identifier(reindexer.REINDEX_CHANNEL)))
    assert store.append_records(trail_id, 0, ['first', 'second'])['extent'] == 2
    with closing(observer.notifies(timeout=2, stop_after=1)) as notifications:
      assert next(notifications).payload == trail_id
    header = store.list_trails()['trails'][0]
    assert header['index'] is not None and header['search'] is not None
    assert (header['index']['through'], header['search']['through']) == (
      (0, 2) if table == 'row_index' else (2, 0)
    )
    assert 'failed' not in header['index'] and 'failed' not in header['search']
    assert observer.execute(
      sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table))
    ).fetchone() == (0,)
    assert [event.get('content') for event in store.get_messages(trail_id)['messages']] == [
      'first',
      'second',
    ]


def test_build_chunks_replace_only_committed_search_steps(
  postgres_database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
  fixture = Projection()
  building = False

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None

    def messages(step: int, text: str) -> list[Message]:
      if not building:
        return [message(step, None, 'user_input', content=text)]
      if step == 0:
        return []
      raise ValueError('broken message')

    return replace(projector, messages=messages)

  monkeypatch.setattr(postgres, 'BUILD_CHUNK_BYTES', 5)
  with PostgresStore(postgres_database, workers=1, projector_for=projector_for) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['multibyte é', 'next'])
    original = store.get_trail(trail_id)['search']
    building = True
    rebuilt = store.reindex(trail_id)
    search = rebuilt['search']
    assert original is not None and search is not None
    assert search['build'] != original['build'] and search['through'] == 1
    assert search.get('failed') == {'step': 1, 'error': 'broken message'}
    assert [entry[-1] for entry in _entries(postgres_database)] == ['next']
    building = False
    store.append_records(trail_id, 2, ['tail'])
    assert [entry[-1] for entry in _entries(postgres_database)] == ['next']
    repaired = store.reindex(trail_id)['search']
    assert repaired is not None and repaired['current'] and 'failed' not in repaired
    assert repaired['build'] != search['build']
    assert [entry[-1] for entry in _entries(postgres_database)] == ['multibyte é', 'next', 'tail']


def test_unencodable_search_text_does_not_lose_records(postgres_database: dict[str, str]) -> None:
  fixture = Projection()

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None
    return replace(
      projector,
      messages=lambda step, text: [
        message(step, None, 'user_input', content='\ud800' if step == 1 else text),
      ],
    )

  with PostgresStore(postgres_database, workers=1, projector_for=projector_for) as store:
    trail_id = store.start_trail(start_request())['id']
    assert store.append_records(trail_id, 0, ['first', 'second'])['extent'] == 2
    assert [row['record'] for row in store.get_rows(trail_id)['rows']] == ['first', 'second']
    assert not _entries(postgres_database)
    search = store.reindex(trail_id)['search']
    assert search is not None and search['through'] == 0
    assert 'failed' in search and search['failed']['step'] == 1
    assert not _entries(postgres_database)


def test_database_refusal_names_the_rejected_step(postgres_database: dict[str, str]) -> None:
  with (
    PostgresStore(postgres_database, workers=1, projector_for=Projection().get) as store,
    psycopg.connect(make_conninfo(**postgres_database), autocommit=True) as controls,
  ):
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first', 'second'])
    preceding = _entries(postgres_database)
    controls.execute(
      'ALTER TABLE search_entries ADD CONSTRAINT reject_second CHECK (step <> 1) NOT VALID'
    )
    rebuilt = store.reindex(trail_id)
    search = rebuilt['search']
    assert search is not None and search['through'] == 0
    assert (failed := search.get('failed')) is not None and failed['step'] == 1
    assert 'reject_second' in failed['error']
    assert _entries(postgres_database) == preceding


@pytest.mark.parametrize('failure', ['projector', 'database', 'query_canceled', 'out_of_memory'])
def test_first_failed_chunk_keeps_new_build(
  postgres_database: dict[str, str],
  projection: Projection,
  failure: Literal['projector', 'database', 'query_canceled', 'out_of_memory'],
) -> None:
  with (
    PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store,
    psycopg.connect(make_conninfo(**postgres_database)) as sql_client,
  ):
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first'])
    prior = store.get_trail(trail_id)['index']
    assert prior is not None
    if failure == 'projector':
      projection.failing = True
    elif failure == 'database':
      sql_client.execute('ALTER TABLE row_index ADD CHECK (step <> 0) NOT VALID')
      sql_client.commit()
    else:
      sql_client.execute(
        sql.SQL("""
        CREATE FUNCTION test_unavailable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE {}; END; $$;
        CREATE TRIGGER test_unavailable BEFORE INSERT ON row_index
        FOR EACH ROW EXECUTE FUNCTION test_unavailable();
      """).format(sql.SQL(failure))
      )
      sql_client.commit()

    rebuilt = store.reindex(trail_id)
    index, search = rebuilt['index'], rebuilt['search']
    assert index is not None and search is not None
    assert not index['current'] and search['current']
    assert index['build'] != prior['build'] and index['through'] == 0
    assert ('failed' in index) == (failure in ('projector', 'database'))
    assert sql_client.execute('SELECT count(*) FROM row_index').fetchone() == (0,)
    if failure == 'projector':
      assert index.get('failed') == {'step': 0, 'error': 'broken projector'}
      projection.failing = False
      # An identical release skips the failure; a newer one can try it again.
      active = store.get_trail(trail_id)['index']
      assert active is not None and active.get('failed') == index.get('failed')
      projection.fold_revision += 1
      repaired = store.get_trail(trail_id)['index']
      assert repaired is not None and repaired['build'] != index['build']
      assert repaired['through'] == 1 and 'failed' not in repaired
    elif failure in ('query_canceled', 'out_of_memory'):
      sql_client.execute('DROP TRIGGER test_unavailable ON row_index')
      sql_client.commit()
      repaired = store.get_trail(trail_id)['index']
      assert repaired is not None and repaired['build'] == index['build']
      assert repaired['through'] == 1 and 'failed' not in repaired


@pytest.mark.parametrize('wire', [123, '\ud800'])
def test_invalid_wire_marker_is_an_ordinary_projection_failure(
  postgres_database: dict[str, str], wire: object
) -> None:
  fixture = Projection()

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None
    return replace(
      projector,
      messages=lambda step, text: [
        message(step, None, 'harness_event', missing_wire=wire),
      ],
    )

  with PostgresStore(postgres_database, workers=1, projector_for=projector_for) as store:
    trail_id = store.start_trail(start_request())['id']
    assert store.append_records(trail_id, 0, ['record'])['extent'] == 1
    rebuilt = store.reindex(trail_id)
    index, search = rebuilt['index'], rebuilt['search']
    assert index is not None and index['current']
    assert search is not None and search['through'] == 0
    assert (failed := search.get('failed')) is not None
    assert failed['step'] == 0 and 'missing_wire' not in failed
    assert store.get_trail(trail_id)['search'] == {
      'by': search['by'],
      'build': search['build'],
      'through': 0,
      'failed': failed,
    }


def test_decoder_availability_unblocks_the_same_search_build(
  postgres_database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
  fixture = Projection()
  wire = 'fixture-wire'
  decoder_present = False
  attempts = []

  def decoder(name: str) -> wires.DecodeSide:
    assert name == wire
    if not decoder_present:
      raise wires.WireUnavailable(name)
    return cast(wires.DecodeSide, object())

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None

    def messages(step: int, text: str) -> list[Message]:
      attempts.append(step)
      if step == 1 and not decoder_present:
        return [message(step, None, 'harness_event', missing_wire=wire)]
      return [message(step, None, 'user_input', content=text)]

    return replace(projector, messages=messages)

  monkeypatch.setattr(wires.registry, 'get', decoder)
  with PostgresStore(postgres_database, workers=1, projector_for=projector_for) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first', 'second'])
    failed = store.reindex(trail_id)['search']
    assert failed is not None and (failure := failed.get('failed')) is not None
    assert failure.get('missing_wire') == wire
    assert failure['step'] == 1 and wire in failure['error']
    attempts.clear()
    store._build(trail_id, 'search')
    assert not attempts
    monkeypatch.setattr(postgres, 'BUILD_CHUNK_ROWS', 1)
    decoder_present = True
    assert store._build_chunk(trail_id, 'search', failed['build'], None, None) == (1, False)
    intermediate = store.get_trail(trail_id)['search']
    assert intermediate == {
      'by': failed['by'],
      'build': failed['build'],
      'through': 1,
      'failed': failure,
    }
    decoder_present = False
    store._build(trail_id, 'search')
    assert attempts == [0]
    decoder_present = True
    store._build(trail_id, 'search')
    repaired = store.get_trail(trail_id)['search']
    assert repaired is not None and repaired['build'] == failed['build']
    assert repaired['through'] == 2 and 'failed' not in repaired
    assert [entry[-1] for entry in _entries(postgres_database)] == ['first', 'second']


def test_newer_search_survives_an_older_server_and_a_server_without_projector(
  postgres_database: dict[str, str],
) -> None:
  fixture = Projection()

  def projector_for(record: Record) -> Projector | None:
    projector = fixture.get(record)
    assert projector is not None
    return replace(projector, messages_revision=projector.messages_revision + 1)

  with (
    PostgresStore(postgres_database, workers=1, projector_for=projector_for) as writer,
    PostgresStore(postgres_database, workers=1, projector_for=fixture.get) as older,
    PostgresStore(postgres_database, workers=1, projector_for=lambda _: None) as no_projector,
  ):
    trail_id = writer.start_trail(start_request())['id']
    writer.append_records(trail_id, 0, ['first'])
    original = writer.get_trail(trail_id)['search']
    assert original is not None
    for offset, store in enumerate((older, no_projector), 1):
      store.append_records(trail_id, offset, ['not covered'])
      assert store.get_trail(trail_id)['search'] == original
      with serve_store(store) as url, NetworkStore(url, 'admin') as client:
        rebuilt = client.reindex(trail_id)
      assert rebuilt['search'] == {**original, 'current': False, 'refused': True}
      index = rebuilt['index']
      assert index is not None
      assert index['current'] == (store is older)
    assert [entry[-1] for entry in _entries(postgres_database)] == ['first']


def test_reindex_cli_reports_both_outcomes_with_an_admin_only_token(
  postgres_database: dict[str, str],
  projection: Projection,
  tmp_path: Path,
  capsys: pytest.CaptureFixture[str],
) -> None:
  with PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first'])
    with serve_store(store) as url:
      secrets = tmp_path / 'creds'
      secrets.mkdir()
      (secrets / 'trails.cred').write_text(json.dumps({'base_url': url, 'token': 'admin'}))
      with credentials.as_default_store(
        credentials.Store(credentials.default_registry(), tmp_path, {})
      ):
        assert trails_main(['trails', 'reindex']) == 0
        rebuilt = json.loads(capsys.readouterr().out)
        assert rebuilt['trail_id'] == trail_id
        assert rebuilt['index']['current'] and rebuilt['search']['current']

        projection.failing = True
        assert trails_main(['trails', 'reindex', trail_id]) == 1
        failed = json.loads(capsys.readouterr().out)
        assert not failed['index']['current'] and failed['search']['current']
        assert failed['index']['failed']['step'] == 0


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


def _completed_scans(store: PostgresStore, monkeypatch: pytest.MonkeyPatch) -> Queue[None]:
  completed: Queue[None] = Queue()
  scan = store._scan_reindex

  def observe(session: reindexer.ReindexSession) -> None:
    scan(session)
    completed.put(None)

  monkeypatch.setattr(store, '_scan_reindex', observe)
  return completed


def test_reindexer_catches_up_both_derivations_newest_first_and_reports_over_v2(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
  capsys: pytest.CaptureFixture[str],
) -> None:
  older = Projection(fold_revision=1, messages_revision=1)
  clock = Clock()
  newer = Projection(fold_revision=2, messages_revision=2)
  entered, release = Event(), Event()
  visited: list[str] = []
  record = reindexer.ReindexSession.record

  def observe(session: reindexer.ReindexSession, trail_id: str, *, rebuilt: bool) -> None:
    record(session, trail_id, rebuilt=rebuilt)
    visited.append(trail_id)
    if len(visited) == 1:
      entered.set()
      assert release.wait(10), 'test did not release the reindexer'

  monkeypatch.setattr(reindexer.ReindexSession, 'record', observe)
  with (
    PostgresStore(postgres_database, workers=1, projector_for=older.get, clock=clock) as writer,
    PostgresStore(postgres_database, workers=1, projector_for=newer.get) as store,
  ):
    oldest = writer.start_trail(start_request())['id']
    clock.now += timedelta(seconds=1)
    newest = writer.start_trail(start_request())['id']
    for trail_id in (oldest, newest):
      writer.append_records(trail_id, 0, ['first'])
    before = store.index_report()
    assert before['index']['older'] == before['search']['older'] == 2
    assert before['reindexer'] is None
    completed = _completed_scans(store, monkeypatch)
    with (
      serve_store(store, background_reindex=True) as url,
      ExitStack() as cleanup,
      NetworkStore(url, 'read') as reader,
    ):
      cleanup.callback(release.set)
      assert entered.wait(10), 'reindexer did not publish its first trail'
      monkeypatch.setattr('bro.trails.admin.default_store', lambda: NetworkStore(url, 'read'))
      assert trails_main(['trails', 'index']) == 0
      during = json.loads(capsys.readouterr().out)
      for derivation in ('index', 'search'):
        assert during[derivation]['current'] == during[derivation]['older'] == 1
      assert during['reindexer']['trail'] == newest
      assert during['reindexer']['rebuilt'] == 1
      assert during['reindexer']['holder'].endswith(f'/pid {getpid()}')
      assert during['reindexer']['rows_per_second'] > 0
      with NetworkStore(url, 'admin') as admin, pytest.raises(PermissionDenied):
        admin.index_report()
      release.set()
      completed.get(timeout=10)
      after = reader.index_report()
      assert visited == [newest, oldest]
      assert after['index']['current'] == after['search']['current'] == 2
      assert after['reindexer'] is not None and after['reindexer']['rebuilt'] == 2
    assert writer.index_report()['reindexer'] is None


@pytest.mark.parametrize('wake', ['socket', 'pending', 'interval'])
def test_reindexer_finds_appends_with_and_without_notification(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
  wake: Literal['socket', 'pending', 'interval'],
) -> None:
  projection = Projection()
  with (
    PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store,
    PostgresStore(postgres_database, workers=1, projector_for=lambda _: None) as writer,
  ):
    trail_id = store.start_trail(start_request())['id']
    waiting, appended, interval_elapsed = Event(), Event(), Event()
    wait_for_scan = reindexer._wait_for_scan

    def wait(database, wakeup, deadline):
      waiting.set()
      assert appended.wait(10), 'test did not append against the idle reindexer'
      wait_for_scan(database, wakeup, deadline)

    class ObservedSelector(DefaultSelector):
      def select(self, timeout=None):
        waiting.set()
        return super().select(timeout)

    if wake == 'socket':
      monkeypatch.setattr(reindexer, 'DefaultSelector', ObservedSelector)
    else:
      monkeypatch.setattr(reindexer, '_wait_for_scan', wait)
    if wake == 'interval':
      monkeypatch.setattr(
        reindexer,
        'monotonic',
        lambda: reindexer._SCAN_SECONDS if interval_elapsed.is_set() else 0.0,
      )
    completed = _completed_scans(store, monkeypatch)
    with serve_store(store, background_reindex=True), ExitStack() as cleanup:
      cleanup.callback(appended.set)
      completed.get(timeout=10)
      assert waiting.wait(10), 'reindexer did not enter its wait for another scan'
      if wake == 'interval':
        monkeypatch.setattr(reindexer, 'REINDEX_CHANNEL', 'unheard_test_append')
      writer.append_records(trail_id, 0, ['record left behind'])
      if wake != 'socket':
        assert store.index_report()['index']['behind'] == 1
        interval_elapsed.set()
        appended.set()
      completed.get(timeout=10)
      after = store.index_report()
      assert after['index']['current'] == after['search']['current'] == 1


def test_reindexer_skips_active_failure_until_revisions_change(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  projection = Projection(failing=True)
  fold = projection.fold
  attempts: list[str] = []

  def observe(state: Fold, step: int, record: str):
    attempts.append(record)
    return fold(state, step, record)

  monkeypatch.setattr(projection, 'fold', observe)
  with (
    PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store,
    PostgresStore(postgres_database, workers=1, projector_for=lambda _: None) as writer,
  ):
    trail_id = store.start_trail(start_request())['id']
    writer.append_records(trail_id, 0, ['first'])
    completed = _completed_scans(store, monkeypatch)
    with serve_store(store, background_reindex=True):
      completed.get(timeout=10)
      failed = store.index_report()
      assert failed['index']['failed'] == 1 and failed['search']['current'] == 1
      assert attempts == ['first']
      writer.append_records(trail_id, 1, ['second'])
      completed.get(timeout=10)
      assert store.index_report()['index']['failed'] == 1
      assert attempts == ['first']
      projection.fold_revision += 1
      projection.failing = False
      writer.append_records(trail_id, 2, ['third'])
      completed.get(timeout=10)
      report = store.index_report()
      assert report['index']['current'] == report['search']['current'] == 1
      assert report['index']['failed'] == 0
      assert attempts == ['first', 'first', 'second', 'third']


def _reindexer_contender(config, events, retry, stop) -> None:
  acquire = reindexer._acquire
  reindexer._RETRY_SECONDS = 0.0

  def observe(database):
    acquired = acquire(database)
    if not acquired:
      events.send(('waiting', database.info.backend_pid))
      assert retry.wait(10), 'test did not release the contender to retry'
    return acquired

  def scan(session):
    scan_store(session)
    events.send(('scanned', session.database.info.backend_pid))

  reindexer._acquire = observe
  projection = Projection()
  with PostgresStore(config, workers=1, projector_for=projection.get) as store:
    scan_store = store._scan_reindex
    store._scan_reindex = scan
    with serve_store(store, background_reindex=True):
      assert stop.wait(20), 'test did not stop the contender'


def test_another_server_process_takes_over_without_waiting_on_a_snapshot(
  postgres_database: dict[str, str],
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  context = get_context('spawn')
  events, outgoing = context.Pipe(duplex=False)
  retry, stop = context.Event(), context.Event()
  contender = context.Process(
    target=_reindexer_contender, args=(postgres_database, outgoing, retry, stop)
  )
  projection = Projection()

  def join() -> None:
    retry.set()
    stop.set()
    contender.join(10)
    if contender.is_alive():
      contender.kill()
      contender.join()
      pytest.fail('reindexer contender did not stop')

  with events, outgoing, ExitStack() as cleanup:
    with PostgresStore(postgres_database, workers=1, projector_for=projection.get) as holder:
      completed = _completed_scans(holder, monkeypatch)
      with serve_store(holder, background_reindex=True):
        completed.get(timeout=10)
        contender.start()
        cleanup.callback(join)
        assert events.poll(10), 'second server did not return from trying the lock'
        state, backend_pid = events.recv()
        assert state == 'waiting'
        with psycopg.connect(make_conninfo(**postgres_database)) as database:
          assert database.execute(
            'SELECT state, backend_xmin FROM pg_stat_activity WHERE pid = %s', (backend_pid,)
          ).fetchone() == ('idle', None)
    retry.set()
    assert events.poll(10), 'second server did not start reindexing'
    assert events.recv() == ('scanned', backend_pid)
    with PostgresStore(postgres_database, workers=1) as observer:
      progress = observer.index_report()['reindexer']
      assert progress is not None and progress['holder'].endswith(f'/pid {contender.pid}')
  assert contender.exitcode == 0


def test_index_report_counts_retained_search_entries_as_older_until_replaced(
  postgres_database: dict[str, str],
  projection: Projection,
) -> None:
  with PostgresStore(postgres_database, workers=1, projector_for=projection.get) as store:
    trail_id = store.start_trail(start_request())['id']
    store.append_records(trail_id, 0, ['first', 'second'])
    projection.messages_revision += 1
    build = store._prepare_build(trail_id, 'search', force=False, deadline=None, connection=None)
    assert build is not None
    report = store.index_report()
    assert report['index']['current'] == 1
    assert report['search']['older'] == 1 and report['search']['rows_behind'] == 0
    assert store._build_chunk(trail_id, 'search', build, None, None) == (2, True)
    assert store.index_report()['search']['current'] == 1


def test_search_without_trigrams_pages_to_the_end_without_preparing_statements(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  search = postgres_search.search
  checked = []

  def inspect(database, *args, **kwargs):
    with monkeypatch.context() as patch:
      patch.setattr(database, 'prepare_threshold', 0)
      before = database.execute('SELECT name FROM pg_prepared_statements', prepare=False).fetchall()
      page = search(database, *args, **kwargs)
      after = database.execute('SELECT name FROM pg_prepared_statements', prepare=False).fetchall()
      assert before == after
      checked.append(page['next'])
      return page

  monkeypatch.setattr(postgres_search, 'search', inspect)
  projection = Projection()
  with PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store:
    trail = store.start_trail(start_request())['id']
    store.append_records(trail, 0, [f'row {number:05d}' for number in range(8)])
    pages = search_pages(store, {'pattern': '[0-9]{5}'}, limit=2)
    assert [hit['step'] for page in pages for hit in page['hits']] == list(range(8))
    assert checked[-1] is None and len(checked) > 1


def test_search_cancellation_halves_batches_and_skips_a_single_slow_trail(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  projection = Projection()
  clock = Clock()
  with PostgresStore(
    postgres_database, workers=2, projector_for=projection.get, clock=clock
  ) as store:
    ordered = []
    for _ in range(4):
      trail = store.start_trail(start_request())['id']
      store.append_records(trail, 0, ['target'])
      ordered.insert(0, trail)
      clock.now += timedelta(seconds=1)
    slow = ordered[0]
    hanging = postgres_search._KEYS.replace(
      'SELECT batch.ordinality',
      'WITH pause AS MATERIALIZED (SELECT pg_sleep(10)) SELECT batch.ordinality',
      1,
    ).replace(
      'WHERE e.trail_id = ANY(%s)',
      'WHERE (SELECT count(*) FROM pause) = 1 AND e.trail_id = ANY(%s)',
    )
    from bro.trails.server import postgres

    monkeypatch.setattr(postgres, '_STATEMENT_TIMEOUT_MS', 10)
    scan = postgres_search._scan_batch
    sizes = []

    def suspend_selected_batch(database, walk, batch, *args, **kwargs):
      sizes.append(len(batch))
      with monkeypatch.context() as patch:
        if batch[0].trail.id == slow:
          patch.setattr(postgres_search, '_KEYS', hanging)
        return scan(database, walk, batch, *args, **kwargs)

    monkeypatch.setattr(postgres_search, '_scan_batch', suspend_selected_batch)
    pages = search_pages(store, {'pattern': 'target'})
    assert sizes[:3] == [4, 2, 1]
    assert [item for page in pages for item in page['skipped']] == [{'trail_id': slow}]
    assert [hit['trail_id'] for page in pages for hit in page['hits']] == ordered[1:]


def test_busy_search_refuses_without_occupying_the_recording_worker_and_network_retries(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.base import retry
  from bro.trails.network import NetworkStore
  from bro.trails.server import postgres_search
  from bro.trails.server.loopback_test_helper import http_connection, http_request

  started, release, retrying = Event(), Event(), Event()
  search = postgres_search.search

  def block_first(*args, **kwargs):
    if not started.is_set():
      started.set()
      assert release.wait(10)
    return search(*args, **kwargs)

  def wait_for_worker(_: float):
    retrying.set()
    first.result(timeout=10)

  monkeypatch.setattr(postgres_search, 'search', block_first)
  monkeypatch.setattr(retry, 'sleep', wait_for_worker)
  projection = Projection()
  with (
    PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store,
    serve_store(store) as url,
    NetworkStore(url, ALL_PERMISSIONS) as client,
    http_connection(url) as connection,
    ExitStack() as cleanup,
  ):
    executor = cleanup.enter_context(ThreadPoolExecutor(2))
    cleanup.callback(release.set)
    query: SearchQuery = {'pattern': 'target'}
    first = executor.submit(client.search, query)
    assert started.wait(10)
    with http_request(connection, 'POST', '/v2/search', payload={'query': query}) as response:
      assert response.status == 503
      response.read()
    trail = client.start_trail(start_request())['id']
    client.append_records(trail, 0, ['target'])
    second = executor.submit(client.search, query)
    assert retrying.wait(10)
    release.set()
    for result in (first, second):
      assert [hit['trail_id'] for hit in result.result(timeout=10)['hits']] == [trail]


def test_search_coverage_does_not_count_a_prefix_extended_during_matching(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails.search import Walk

  projection = Projection()
  with PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store:
    trail = store.start_trail(start_request())['id']
    store.append_records(trail, 0, ['target first'])
    projection.fail_messages_at = 1
    store.append_records(trail, 1, ['target second'])
    projection.fail_messages_at = None
    match = Walk.match

    def extend_prefix(self, entry, pattern):
      assert store._build(trail, 'search')
      return match(self, entry, pattern)

    with monkeypatch.context() as patch:
      patch.setattr(Walk, 'match', extend_prefix)
      page = store.search({'pattern': 'target'})
    assert [hit['step'] for hit in page['hits']] == [0]
    assert page['next'] is None
    assert page['coverage']['behind'] == 1 and page['coverage']['rows_behind'] == 1
    assert [hit['step'] for hit in store.search({'pattern': 'target'})['hits']] == [0, 1]


def test_search_named_discovery_resumes_without_reading_a_shared_ancestor_twice(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails import search
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  ticks = 0.0
  fetched: list[str] = []
  named_headers = postgres_search._named_headers

  def advance_lookup(database, walk, names):
    nonlocal ticks
    rows = named_headers(database, walk, names)
    fetched.extend(names)
    ticks += 3.0
    return rows

  projection = Projection()
  clock = Clock()
  with PostgresStore(
    postgres_database, workers=2, projector_for=projection.get, clock=clock
  ) as store:
    parent = store.start_trail(start_request())['id']
    store.append_records(parent, 0, ['target'])
    children = []
    for _ in range(5):
      clock.now += timedelta(seconds=1)
      child = store.start_trail(
        start_request(edge={'kind': 'branch', 'trail_id': parent, 'step': 0})
      )['id']
      children.append(child)
      store.append_records(child, 0, ['target'])
    monkeypatch.setattr(search, 'HEADER_WINDOW', 2)
    monkeypatch.setattr(search, 'monotonic', lambda: ticks)
    monkeypatch.setattr(postgres_search, '_named_headers', advance_lookup)
    query: SearchQuery = {'pattern': 'target', 'trails': children, 'chain': True}
    pages = search_pages(store, query, limit=1)
    assert pages[0]['hits'] == pages[1]['hits'] == []
    assert fetched == [*children, parent]
    assert [hit['trail_id'] for page in pages for hit in page['hits']] == [
      parent,
      *reversed(children),
    ]


def test_search_metadata_uses_remaining_budget_and_defers_coverage_without_losing_it(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails import search
  from bro.trails.server import postgres_search

  ticks = 0.0
  scan_batch = postgres_search._scan_batch
  metadata = postgres_search._metadata
  budgets = []

  def exhaust_budget(database, walk, *args):
    nonlocal ticks
    scan_batch(database, walk, *args)
    ticks = walk.deadline

  @contextmanager
  def observe_timeout(database, walk):
    with metadata(database, walk):
      row = database.execute(
        "SELECT setting::integer AS milliseconds FROM pg_settings WHERE name = 'statement_timeout'",
        prepare=False,
      ).fetchone()
      assert row is not None
      budgets.append(row['milliseconds'])
      assert 0 < row['milliseconds'] <= walk.remaining_seconds() * 1000
      yield

  projection = Projection()
  with PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store:
    trails = [store.start_trail(start_request())['id'] for _ in range(2)]
    for trail in trails:
      store.append_records(trail, 0, ['target'])
    monkeypatch.setattr(search, 'monotonic', lambda: ticks)
    monkeypatch.setattr(postgres_search, '_metadata', observe_timeout)
    monkeypatch.setattr(postgres_search, '_scan_batch', exhaust_budget)
    query: SearchQuery = {'pattern': 'target'}
    first = store.search(query)
    [first_hit] = first['hits']
    assert first_hit['trail_id'] in trails
    assert first['coverage']['trails'] == 0 and first['next'] is not None
    assert first['reached'] is None
    assert first['budget_exhausted']
    store.reindex(first_hit['trail_id'])
    monkeypatch.setattr(postgres_search, '_scan_batch', scan_batch)
    last = store.search(query, first['next'])
    assert {hit['trail_id'] for hit in last['hits']} == set(trails) - {first_hit['trail_id']}
    assert last['next'] is None
    assert last['reached'] is not None
    assert not last['budget_exhausted']
    assert last['coverage']['current'] == last['coverage']['older'] == 1
    assert not last['skipped']
    assert len(budgets) >= 3


def test_search_cancellation_skips_every_remaining_segment_of_the_same_trail(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  projection = Projection()
  clock = Clock()
  with PostgresStore(
    postgres_database, workers=2, projector_for=projection.get, clock=clock
  ) as store:
    root = store.start_trail(start_request())['id']
    store.append_records(root, 0, ['target'] * 3)
    children = []
    for bound in (2, 0):
      clock.now += timedelta(seconds=1)
      child = store.start_trail(
        start_request(edge={'kind': 'branch', 'trail_id': root, 'step': bound})
      )['id']
      children.append(child)
      store.append_records(child, 0, ['target'])
    scan = postgres_search._scan_batch

    def cancel_first_segment(database, walk, batch, *args):
      if any(segment.trail.id == root and segment.upper == 0 for segment in batch):
        raise psycopg.errors.QueryCanceled('test cancellation')
      return scan(database, walk, batch, *args)

    monkeypatch.setattr(postgres_search, '_scan_batch', cancel_first_segment)
    pages = search_pages(store, {'pattern': 'target', 'chain': True, 'trails': children})
    assert [hit['trail_id'] for page in pages for hit in page['hits']] == children[::-1]
    assert [item for page in pages for item in page['skipped']] == [{'trail_id': root}]
    assert sum(page['coverage']['trails'] for page in pages) == len(children)


@pytest.mark.parametrize('cancel_stamp', [False, True])
def test_search_resumes_inside_a_selected_trail_before_reading_more_headers(
  postgres_database, monkeypatch: pytest.MonkeyPatch, cancel_stamp: bool
) -> None:
  from bro.trails import search
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  ticks = 0.0
  headers = postgres_search._headers
  yielded = []
  stamp_lookup = postgres_search._states
  bound_statement = postgres_search._statement_timeout
  stamp_budget = None
  cancelled = False

  def observe_timeout(database, milliseconds):
    nonlocal stamp_budget
    stamp_budget = milliseconds
    return bound_statement(database, milliseconds)

  def cancel_sliver(database, batch, projector_for):
    nonlocal cancelled
    if cancel_stamp and stamp_budget == 1:
      cancelled = True
      raise psycopg.errors.QueryCanceled('test cancellation')
    return stamp_lookup(database, batch, projector_for)

  def spend_budget_on_headers(database, walk):
    nonlocal ticks
    for trail in headers(database, walk):
      yielded.append(trail.location.id)
      ticks = walk.deadline - (0.0015 if cancel_stamp else 0.0005)
      yield trail

  projection = Projection()
  with PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store:
    trail = store.start_trail(start_request())['id']
    store.append_records(trail, 0, ['target'])
    monkeypatch.setattr(search, 'monotonic', lambda: ticks)
    monkeypatch.setattr(postgres_search, '_headers', spend_budget_on_headers)
    monkeypatch.setattr(postgres_search, '_states', cancel_sliver)
    monkeypatch.setattr(postgres_search, '_statement_timeout', observe_timeout)
    deferred, completed = search_pages(store, {'pattern': 'target'})
    assert deferred['hits'] == [] and deferred['next'] is not None
    assert [hit['trail_id'] for hit in completed['hits']] == yielded == [trail]
    assert completed['coverage']['current'] == 1 and completed['next'] is None
    assert cancelled is cancel_stamp


def test_search_keeps_hits_when_the_minimum_window_leaving_lookup_is_cancelled(
  postgres_database, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails import search
  from bro.trails.server import postgres_search

  ticks = 0.0
  cancelled = False
  metadata = postgres_search._metadata
  scan = postgres_search._scan_batch

  def leave_a_sliver(database, walk, *args):
    nonlocal ticks
    scan(database, walk, *args)
    ticks = walk.deadline - 0.0015

  @contextmanager
  def cancel_when_spent(database, walk):
    nonlocal cancelled
    with metadata(database, walk):
      if walk.pending and walk.remaining_seconds() < 0.002:
        cancelled = True
        raise psycopg.errors.QueryCanceled('test cancellation')
      yield

  projection = Projection()
  with PostgresStore(postgres_database, workers=2, projector_for=projection.get) as store:
    trail = store.start_trail(start_request())['id']
    store.append_records(trail, 0, ['target'])
    monkeypatch.setattr(search, 'HEADER_WINDOW', 1)
    monkeypatch.setattr(search, 'monotonic', lambda: ticks)
    monkeypatch.setattr(postgres_search, '_metadata', cancel_when_spent)
    monkeypatch.setattr(postgres_search, '_scan_batch', leave_a_sliver)
    query: SearchQuery = {'pattern': 'target'}
    first = store.search(query)
    assert cancelled
    assert [hit['trail_id'] for hit in first['hits']] == [trail]
    assert first['reached'] is None and first['coverage']['trails'] == 0
    assert first['next'] is not None
    final = store.search(query, first['next'])
    assert final['hits'] == [] and final['next'] is None
    assert final['coverage']['current'] == 1


@pytest.mark.parametrize('named', [False, True])
def test_search_keeps_header_progress_when_a_minimum_window_is_cancelled(
  postgres_database, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
  from bro.trails import search
  from bro.trails.contract_test_helper import search_pages
  from bro.trails.server import postgres_search

  ticks = 0.0
  cancelled = False
  passed = search.Walk.passed
  named_headers = postgres_search._named_headers
  metadata = postgres_search._metadata

  def pass_rejected(self, segment):
    nonlocal ticks
    passed(self, segment)
    if not segment.selected and not named:
      ticks = self.deadline - 0.0015

  def read_named(database, walk, names):
    nonlocal ticks
    result = named_headers(database, walk, names)
    if not cancelled:
      ticks = walk.deadline - 0.0015
    return result

  @contextmanager
  def cancel_when_spent(database, walk):
    nonlocal cancelled
    with metadata(database, walk):
      if walk.remaining_seconds() < 0.002:
        cancelled = True
        raise psycopg.errors.QueryCanceled('test cancellation')
      yield

  projection = Projection()
  clock = Clock()
  with PostgresStore(
    postgres_database, workers=2, projector_for=projection.get, clock=clock
  ) as store:
    selected = store.start_trail(start_request())['id']
    store.append_records(selected, 0, ['target'])
    clock.now += timedelta(seconds=1)
    request = start_request()
    request['run']['bro'] = 'other'
    excluded = store.start_trail(request)['id']
    monkeypatch.setattr(search, 'HEADER_WINDOW', 1)
    monkeypatch.setattr(search, 'monotonic', lambda: ticks)
    monkeypatch.setattr(search.Walk, 'passed', pass_rejected)
    monkeypatch.setattr(postgres_search, '_named_headers', read_named)
    monkeypatch.setattr(postgres_search, '_metadata', cancel_when_spent)
    query: SearchQuery = {'pattern': 'target', 'bro': 'dev'}
    if named:
      query['trails'] = [excluded, selected]
    pages = search_pages(store, query)
    assert cancelled
    assert pages[0]['hits'] == [] and pages[0]['next'] is not None
    assert [hit['trail_id'] for page in pages for hit in page['hits']] == [selected]


def test_rewind_search_and_show_name_the_same_postgres_step_over_loopback(
  postgres_database, tmp_path
):
  import os
  import subprocess

  from bro.base.spawn import console_script

  request = start_request()
  trail = request['id']
  request['run']['harness'] = 'bro'
  request['record'] = {'format': 'bro', 'version': 2, 'id': trail}
  records = [
    json.dumps({'at': '2026-11-30T12:00:00Z', 'kind': 'user_input', 'body': text})
    for text in ('first message', 'found over loopback')
  ]
  with PostgresStore(postgres_database, workers=2) as store, serve_store(store) as url:
    with NetworkStore(url, ALL_PERMISSIONS) as writer:
      writer.start_trail(request)
      writer.append_records(trail, 0, records)
    secrets = tmp_path / 'creds'
    secrets.mkdir()
    (secrets / 'trails.cred').write_text(json.dumps({'base_url': url, 'token': ALL_PERMISSIONS}))
    environment = {**os.environ, 'BRO_STORE': str(tmp_path)}

    def rewind(*args: str) -> subprocess.CompletedProcess[str]:
      return subprocess.run(
        [console_script('rewind'), *args],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
      )

    hit = rewind('search', 'loopback', trail)
    assert hit.stdout == f'{trail}:1:user_input:found over loopback\n' and not hit.stderr
    shown = rewind('show', trail)
    assert '\n1 USER 2026-11-30 12:00:00\n  found over loopback\n' in shown.stdout
