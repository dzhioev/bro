import json
import os
import re
import select
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bro.base import spawn
from bro.monitor import trail_pointer
from bro.native.recorder import session_recorder
from bro.native.run_log_test_helper import session_environment
from bro.trails.server.postgres_test_helper import cluster


def _plain_store(directory: Path, **entries: dict) -> Path:
  material = directory / 'creds'
  material.mkdir(parents=True, mode=0o700)
  for name, entry in entries.items():
    path = material / f'{name}.cred'
    path.write_text(json.dumps(entry))
    path.chmod(0o600)
  return directory


def _stop_server(process: subprocess.Popen) -> None:
  if process.poll() is not None:
    return
  spawn.terminate_group(process)
  try:
    process.wait(timeout=10)
  except subprocess.TimeoutExpired:
    spawn.kill_group(process)
    process.wait()


@contextmanager
def _server(store: Path) -> Iterator[str]:
  with spawn.popen(
    [spawn.console_script('trails-server'), '--host', '127.0.0.1', '--port', '0'],
    env={**os.environ, 'BRO_STORE': str(store), 'PYTHONUNBUFFERED': '1'},
    stdout=subprocess.PIPE,
  ) as process:
    try:
      assert process.stdout is not None
      assert select.select([process.stdout], [], [], 30)[0], 'trails-server did not listen'
      # aiohttp reports the bound address only after the listener starts.
      line = process.stdout.readline().decode()
      address = re.fullmatch(r'======== Running on (http://127\.0\.0\.1:\d+) ========\n', line)
      assert address is not None, line
      yield address[1]
    finally:
      _stop_server(process)


def test_record_and_rewind_through_standalone_postgres_service(tmp_path: Path) -> None:
  password = 'test-password'
  with cluster(auth_rules=('local trails trails scram-sha-256',)) as postgres:
    with psycopg.connect(make_conninfo(**postgres.connection()), autocommit=True) as admin:
      admin.execute('CREATE ROLE trails LOGIN')
      admin.execute(sql.SQL('ALTER ROLE trails PASSWORD {}').format(sql.Literal(password)))
      admin.execute('CREATE DATABASE trails')
    with psycopg.connect(make_conninfo(**postgres.connection('trails'))) as admin:
      admin.execute('GRANT USAGE, CREATE ON SCHEMA public TO trails')

    service = _plain_store(
      tmp_path / 'server',
      trails={
        'backend': 'postgres',
        'connection': {**postgres.connection('trails'), 'user': 'trails', 'password': password},
      },
      trails_tokens={
        'tokens': {
          'recorder': {'token': 'test-writer', 'permissions': ['write']},
          'reader': {'token': 'test-reader', 'permissions': ['read']},
        },
      },
    )
    with _server(service) as base_url:
      writer = _plain_store(
        tmp_path / 'writer', trails={'base_url': base_url, 'token': 'test-writer'}
      )
      reader = _plain_store(
        tmp_path / 'reader', trails={'base_url': base_url, 'token': 'test-reader'}
      )
      run_log = tmp_path / 'runs' / 'example.jsonl'
      recorder_log = tmp_path / 'recorder.log'
      prompt = 'Trails example'
      env = session_environment(tmp_path)
      with session_recorder(run_log, recorder_log, {**env, 'BRO_STORE': str(writer)}) as recorder:
        spawn.run(
          [
            spawn.console_script('bro'),
            'run',
            '--llm',
            'echo:echo',
            '--run-log',
            run_log,
            'bro',
            prompt,
          ],
          env={**os.environ, 'BRO_STORE': str(writer)},
          timeout=30,
          check=True,
        )
      assert recorder.returncode == 0, recorder_log.read_text()
      identifier = trail_pointer.read(Path(env['RIDE_SESSION_DIR']) / trail_pointer.FILENAME)
      assert identifier is not None, recorder_log.read_text()
      conversation = spawn.run(
        [spawn.console_script('rewind'), 'show', identifier, '--no-pager'],
        env={**os.environ, 'BRO_STORE': str(reader)},
        timeout=30,
        capture_output=True,
        text=True,
      )
      assert conversation.returncode == 0, conversation.stderr
      assert prompt in conversation.stdout
