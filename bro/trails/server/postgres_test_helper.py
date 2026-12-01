"""Wheel-backed PostgreSQL clusters and disposable test databases."""

import fcntl
import hashlib
import os
import subprocess
import tarfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import postgresql_binaries
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bro.base import log
from bro.trails.server.postgres import PostgresStore

_TEMPLATE = 'trails_template'
_STARTUP_TIMEOUT = 30


class PostgresUnavailable(RuntimeError):
  pass


def _binaries() -> Path:
  package = Path(postgresql_binaries.__file__).parent
  (archive,) = package.glob('postgresql-*.tar.gz')
  with archive.open('rb') as stream:
    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
  cache = Path(os.environ.get('XDG_CACHE_HOME', Path.home() / '.cache')) / 'bro-postgres-binaries'
  cache.mkdir(mode=0o700, parents=True, exist_ok=True)
  target = cache / digest
  directory = archive.name.removesuffix('.tar.gz')
  with (cache / f'{digest}.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if not target.exists():
      with TemporaryDirectory(dir=cache) as staging:
        with tarfile.open(archive) as contents:
          contents.extractall(staging, filter='data')
        (Path(staging) / directory).rename(target)
  return target / 'bin'


def _run(*arguments: str | Path) -> str:
  return subprocess.run(
    arguments,
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    check=True,
    timeout=_STARTUP_TIMEOUT + 5,
  ).stdout


@dataclass(frozen=True)
class PostgresCluster:
  socket: Path

  def connection(self, database: str = 'postgres') -> dict[str, str]:
    return {'host': str(self.socket), 'dbname': database, 'user': 'postgres'}

  def _execute(self, statement: sql.Composed) -> None:
    with psycopg.connect(make_conninfo(**self.connection()), autocommit=True) as connection:
      connection.execute(statement)

  def create_template(self) -> None:
    self._create(_TEMPLATE, 'template0')
    with PostgresStore(self.connection(_TEMPLATE), workers=1):
      pass

  def _create(self, database: str, template: str) -> None:
    self._execute(
      sql.SQL('CREATE DATABASE {} TEMPLATE {}').format(
        sql.Identifier(database),
        sql.Identifier(template),
      )
    )

  @contextmanager
  def database(self, *, empty: bool = False) -> Iterator[dict[str, str]]:
    database = f'test_{uuid4().hex}'
    self._create(database, 'template0' if empty else _TEMPLATE)
    try:
      yield self.connection(database)
    finally:
      self._execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))


@contextmanager
def cluster(*, auth_rules: tuple[str, ...] = ()) -> Iterator[PostgresCluster]:
  if os.geteuid() == 0:
    raise PostgresUnavailable('postgres tests require a non-root user')
  binaries = _binaries()
  with TemporaryDirectory(prefix='pg-', dir='/tmp') as temporary, ExitStack() as cleanup:
    root = Path(temporary)
    data = root / 'data'
    server_log = root / 'postgres.log'
    control = (binaries / 'pg_ctl', '-D', data, '-w', '-t', str(_STARTUP_TIMEOUT))

    def stop() -> None:
      if (data / 'postmaster.pid').is_file():
        _run(*control, '-m', 'immediate', 'stop')

    cleanup.callback(stop)
    try:
      _run(
        binaries / 'initdb',
        '-D',
        data,
        '--username=postgres',
        '--auth=trust',
        '--encoding=UTF8',
        '--no-locale',
      )
      if auth_rules:
        hba = data / 'pg_hba.conf'
        hba.write_text('\n'.join((*auth_rules, hba.read_text())))
      _run(*control, '-l', server_log, '-o', f"-h '' -k {root} -c fsync=off", 'start')
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
      output = error.stdout if isinstance(error, subprocess.CalledProcessError) else str(error)
      if server_log.is_file():
        output = f'{output}\n{server_log.read_text()}'
      raise PostgresUnavailable(output.strip()) from error
    yield PostgresCluster(root)


@pytest.fixture(scope='session')
def postgres_cluster() -> Iterator[PostgresCluster]:
  with cluster() as running:
    running.create_template()
    yield running


@pytest.fixture
def postgres_database(postgres_cluster: PostgresCluster) -> Iterator[dict[str, str]]:
  with postgres_cluster.database() as connection:
    yield connection


def probe() -> int:
  try:
    with cluster():
      pass
  except PostgresUnavailable as error:
    log.error('%s', error)
    return 77
  return 0


if __name__ == '__main__':
  raise SystemExit(probe())
