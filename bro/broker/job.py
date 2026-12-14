"""job launch — a host command run as the worker process of a mission.

A job is the third answer shape: the host launches a process that does not
speak the protocol, observes it, and speaks on its behalf — no channel is
provisioned, and the outcome is derived from how the process ended
(`Dispatcher.job`). The command runs in its own process group so a kill takes
whatever children it spawned along.

Its whole run is collected into one directory, which is also the process's
working directory: `stdout` and `stderr` hold the two streams verbatim,
`status.json` records how the process ended, and `output/` is where the command
writes whatever it wants the requester to receive. That directory is the job's
answer, so nothing of the run is buffered for a tail.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bro.base import log
from bro.broker.execution import LocalExecution, WorkerExecution
from bro.broker.spawn import ChildHandle, StoppableChild

# the fixed layout of a run directory
OUTPUT_DIRECTORY = 'output'  # the job's own files, the ones the requester receives
STDOUT_FILE = 'stdout'
STDERR_FILE = 'stderr'
STATUS_FILE = 'status.json'


@dataclass(frozen=True)
class CommandJob:
  """one host command as a job: what to run and under which environment.

  `env` is the process's full environment — an explicit snapshot, never a live
  `os.environ` read. Where it runs is not the command's to choose: a job's cwd
  is the run directory it answers with."""

  command: tuple[str, ...]
  env: dict[str, str]


class _CommandHandle(StoppableChild):
  def __init__(self, process: asyncio.subprocess.Process):
    self._process = process
    self._signalled = False

  async def wait(self) -> int:
    code = await self._wait_for_exit()
    if self._stop_task is not None:
      await asyncio.shield(self._stop_task)
    return code

  async def _wait_for_exit(self) -> int:
    return await self._process.wait()

  async def _ask_to_end(self) -> None:
    try:
      self._process.terminate()
    except ProcessLookupError:
      return
    self._signalled = True

  async def _wait_for_graceful_exit(self) -> None:
    await self._wait_for_exit()
    if not self._signalled:
      return
    while True:
      try:
        os.killpg(self._process.pid, 0)
      except ProcessLookupError:
        return
      await asyncio.sleep(0.05)

  async def _force_end(self) -> None:
    with contextlib.suppress(ProcessLookupError):
      os.killpg(self._process.pid, signal.SIGKILL)

  def output_tail(self) -> str:
    return ''


async def launch(job: CommandJob, directory: Path) -> ChildHandle:
  """start the job's process in `directory` — its own session (= process group),
  each stream written to its run file — and return the handle the Runtime
  supervises."""
  (directory / OUTPUT_DIRECTORY).mkdir()
  with (
    (directory / STDOUT_FILE).open('wb') as out,
    (directory / STDERR_FILE).open('wb') as error,
  ):
    process = await asyncio.create_subprocess_exec(
      *job.command,
      cwd=directory,
      env=job.env,
      stdout=out,
      stderr=error,
      start_new_session=True,
    )
  return _CommandHandle(process)


def record_status(directory: Path, status: dict[str, Any]) -> None:
  """record how the run ended, so the collected directory says it on its own.
  The exit code cannot: a job killed at its deadline dies on a signal like any
  other crash."""
  (directory / STATUS_FILE).write_text(json.dumps(status, sort_keys=True) + '\n')


def remove_run(directory: Path) -> None:
  try:
    shutil.rmtree(directory)
  except OSError as error:
    log.warning('could not remove the job run directory %s: %s', directory, error)


def job_execution(job: CommandJob, grace_period: float) -> WorkerExecution[Path, None]:
  async def start(directory: Path) -> tuple[None, ChildHandle]:
    return None, await launch(job, directory)

  return LocalExecution(start, grace_period)
