import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bro.base import credentials, spawn
from bro.native import run_log
from bro.native.run_log_test_helper import echo_call, open_log, session_environment
from bro.native.trail_recorder import Recorder
from bro.trails.record.session import managed_session
from bro.trails.server.postgres_test_helper import (
  PostgresCluster,
  postgres_cluster as postgres_cluster,
)
from bro.trails.store import default_store


def _plain_store(path: Path, **material: dict) -> Path:
  directory = path / 'creds'
  directory.mkdir(mode=0o700, parents=True)
  for name, value in material.items():
    (directory / f'{name}.cred').write_text(json.dumps(value), encoding='utf-8')
  return path


@asynccontextmanager
async def _running_server(store: Path) -> AsyncIterator[str]:
  process = await asyncio.create_subprocess_exec(
    spawn.console_script('trails-server'),
    '--host',
    '127.0.0.1',
    '--port',
    '0',
    env={**os.environ, 'BRO_STORE': str(store), 'PYTHONUNBUFFERED': '1'},
    stdout=asyncio.subprocess.PIPE,
  )
  try:
    assert process.stdout is not None
    banner = await asyncio.wait_for(process.stdout.readline(), timeout=30)
    address = re.fullmatch(rb'======== Running on (http://127\.0\.0\.1:\d+) ========\n', banner)
    assert address is not None, banner
    yield address[1].decode()
  finally:
    if process.returncode is None:
      process.terminate()
      try:
        await asyncio.wait_for(process.wait(), timeout=10)
      except TimeoutError:
        process.kill()
        await process.wait()


@pytest.mark.asyncio
async def test_standalone_postgres_records_and_rewinds(
  postgres_cluster: PostgresCluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  for name, value in session_environment(tmp_path).items():
    monkeypatch.setenv(name, value)
  session = managed_session()
  assert session is not None
  log = open_log(tmp_path / 'run.jsonl')
  log.step('user_input', 'How many moons does Mars have?', turn_index=1)
  echo_call(log, text='Mars has two moons.')
  log.end('ok')

  with postgres_cluster.database(empty=True) as connection:
    server_store = _plain_store(
      tmp_path / 'server',
      trails={'backend': 'postgres', 'connection': connection},
      trails_tokens={
        'tokens': {
          'recorder': {'token': 'recorder-token', 'permissions': ['write']},
          'reader': {'token': 'reader-token', 'permissions': ['read']},
        }
      },
    )
    async with _running_server(server_store) as url:
      writer_store = _plain_store(
        tmp_path / 'writer', trails={'base_url': url, 'token': 'recorder-token'}
      )
      reader_store = _plain_store(
        tmp_path / 'reader', trails={'base_url': url, 'token': 'reader-token'}
      )
      with (
        credentials.as_default_store(
          credentials.Store(credentials.default_registry(), writer_store, {})
        ),
        default_store() as store,
      ):
        recorder = Recorder(log.path, store, session=session, log_path=tmp_path / 'recorder.log')
        assert recorder.tick(final=True)
        assert recorder.recording is not None
        trail_id = recorder.recording.trail_id

      expected = [
        (entry.step_number, entry.line.encode('utf-8'))
        for entry in run_log.read(log.path).entries
        if entry.step_number is not None
      ]
      async with await psycopg.AsyncConnection.connect(make_conninfo(**connection)) as database:
        rows = await database.execute(
          'SELECT step, record FROM rows WHERE trail_id = %s ORDER BY step', (trail_id,)
        )
        assert await rows.fetchall() == expected

      result = await spawn.run_async(
        [spawn.console_script('rewind'), 'show', trail_id],
        env={**os.environ, 'BRO_STORE': str(reader_store)},
        timeout=30,
      )
      assert result.returncode == 0, result.stderr
      assert 'How many moons does Mars have?' in result.stdout
      assert 'Mars has two moons.' in result.stdout
