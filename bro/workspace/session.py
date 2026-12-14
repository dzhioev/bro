"""in-session control of a managed session.

A managed session is supervised by `do-ride`, which exports
`RIDE_RUNNER_PID` (its own pid) next to the harness process; session-owned
processes end the session by signaling that pid, leaving in the session's state
dir the status the session is to report.
"""

import contextlib
import json
import os
import signal
import subprocess
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from bro.monitor import SESSION_DIR_ENV, session_dir

FILENAME = 'exit-status'


def terminate_session(status: int) -> None:
  """end the running session from a session-owned process, `status` becoming the
  session's own exit status: SIGTERM `do-ride` (`RIDE_RUNNER_PID`),
  which ends the harness process it supervises and survives to run its
  teardown. raises outside a managed session."""
  session = session_dir()
  if session is None:
    raise RuntimeError(f'{SESSION_DIR_ENV} is unset: this is no managed session')
  session.mkdir(parents=True, exist_ok=True)
  (session / FILENAME).write_text(str(status))
  os.kill(int(os.environ['RIDE_RUNNER_PID']), signal.SIGTERM)


def requested_exit_status() -> Optional[int]:
  """the status a session-owned process asked this session to report, or None
  when none did."""
  requested = _requested_path()
  if requested is None or not requested.is_file():
    return None
  return int(requested.read_text())


def clear_requested_exit_status() -> None:
  """drop what an earlier run in this workspace asked for, so only this
  session's own request is read."""
  requested = _requested_path()
  if requested is not None:
    requested.unlink(missing_ok=True)


def _requested_path() -> Optional[Path]:
  session = session_dir()
  return session / FILENAME if session is not None else None


HARNESS_PROCESS_RECORD_ENV = 'RIDE_HARNESS_PROCESS_RECORD'
_harness_process_record: ContextVar[Path | None] = ContextVar(
  'harness_process_record', default=None
)


def process_identity(pid: int) -> tuple[int, str] | None:
  if Path('/proc/self/stat').is_file():
    try:
      fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
      return None
    return int(fields[1]), f'linux-ticks:{fields[19].decode("ascii")}'
  result = subprocess.run(
    ['ps', '-o', 'ppid=,lstart=', '-p', str(pid)], capture_output=True, text=True
  )
  if result.returncode == 1 and not result.stdout and not result.stderr:
    return None
  result.check_returncode()
  parent, started = result.stdout.split(maxsplit=1)
  return int(parent), f'ps:{started.strip()}'


@contextlib.contextmanager
def record_harness_processes() -> Iterator[None]:
  path = os.environ.pop(HARNESS_PROCESS_RECORD_ENV, None)
  token = _harness_process_record.set(None if path is None else Path(path))
  try:
    yield
  finally:
    _harness_process_record.reset(token)


def _discard_unreported_harness(process: subprocess.Popen) -> None:
  with contextlib.suppress(ProcessLookupError):
    process.kill()
  process.wait()


def report_harness_process(process: subprocess.Popen) -> None:
  record = _harness_process_record.get()
  if record is None:
    return
  with contextlib.ExitStack() as rollback:
    rollback.callback(_discard_unreported_harness, process)
    identity = process_identity(process.pid)
    if identity is None:
      if process.poll() is not None:
        return
      raise RuntimeError(f'cannot identify harness process {process.pid}')
    temporary = record.with_suffix('.tmp')
    temporary.write_text(json.dumps({'pid': process.pid, 'start_time': identity[1]}))
    temporary.replace(record)
    rollback.pop_all()
