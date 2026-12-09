import asyncio
import math
import os
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Literal, Optional, Protocol, cast

import bro.llm.mcp as llm_mcp
from bro import spells as spell_store, turn_end
from bro.base import log, spawn
from bro.base.condition import StringVariable, Variables
from bro.base.offload import off_loop
from bro.base.text_window import DEFAULT_LIMIT
from bro.harness import Harness, Service, SessionEndReason
from bro.monitor import session_dir, trail_pointer
from bro.native import dev_mcp, loop
from bro.native.jobs import Job, JobStatus, Registry
from bro.native.recorder import session_recorder
from bro.native.run_log import (
  RUNS,
  UnsupportedFormat,
  continuable,
  new_path,
  private_directory,
  read,
)
from bro.native.wake_queue import WakeQueue
from bro.workspace.launch_facts import Launches, LaunchFacts, resume_notice, trail_resume_notice
from ride.harness import ContainerExtras, RuntimeImage
from ride.scope import ScopeRecipe
from ride.workspace.model import Workspace
from ride.workspace.store import ScopedSecrets

if TYPE_CHECKING:
  from bro.bro import BaseBro, LiveRun
  from bro.llm.llm import Recipe
  from bro.mcp import Reach
  from bro.trails.history import History
  from bro.trails.record.restoring import RestoredRecord
  from ride.do_ride import SessionRun
  from ride.session import SessionSpec


class _NativeRun(Protocol):
  @property
  def wake_queue(self) -> WakeQueue: ...

  @property
  def registry(self) -> Registry: ...

  @property
  def brash_policy(self) -> Optional[Path]: ...


_JOB_WAIT_CAP_SECONDS = 3600.0
_FOREGROUND_WAIT_SECONDS = 45.0

_JOB_DESCRIPTION = (
  'start a shell command line as one supervised job (merged stdout and stderr, continuously '
  'spooled output). under this persona’s finite command list the line runs in brash, which starts '
  'only the commands the list admits and stops at the first it refuses, exiting 126 with the '
  'refusal in the output; unrestricted personas run it in `bash -c`. `fg` waits for exit and '
  'returns tail-kept output; if its timeout or other job news ends the wait first, the job becomes '
  '`bg` and the result names its id and `poll` continuation; so does a job that prints nothing for '
  f'{turn_end.PATIENCE_SECONDS / 60:g} minutes. `timeout_seconds` bounds the wait, never the command. '
  '`bg` returns immediately and reports only its exit through this run’s notifications. '
  '`timeout_seconds` is capped at '
  f'{_JOB_WAIT_CAP_SECONDS:g} and a clamp is named in the result. output is bounded by `limit` '
  'lines and the shared byte cap, with skipped/pending markers.'
)

_POLL_DESCRIPTION = (
  'read currently unread output from a job without blocking. the default is a head read: oldest '
  'lines first, advancing only past what it returned and leaving the rest behind a pending '
  'marker. `tail=true` jumps to the end, keeps the last `limit` lines, and announces the skipped '
  'middle, which is not delivered later. every result starts with `running` or '
  '`exited (code N)`. output is bounded by `limit` lines and the shared byte cap.'
)

_KILL_DESCRIPTION = (
  'terminate a job’s command and its descendants with SIGTERM, escalating to SIGKILL after '
  'the grace period; one it may not kill is named in the job’s output and waited for. waits for '
  'and consumes the exit it forces, so no later exit notification '
  'follows; unread output remains available to `poll`, and unread watch output remains eligible '
  'for notification delivery.'
)

_JOBS_DESCRIPTION = (
  'list every job in this service registry with its id, mode, command, running/exited state, '
  'exit code, and count of unread output lines.'
)


def _bounded_wait(seconds: float, field: str) -> tuple[float, Optional[str]]:
  if not math.isfinite(seconds) or seconds <= 0:
    raise ValueError(f'{field} must be a finite positive number')
  if seconds <= _JOB_WAIT_CAP_SECONDS:
    return seconds, None
  return _JOB_WAIT_CAP_SECONDS, f'{field} {seconds:g} clamped to {_JOB_WAIT_CAP_SECONDS:g}'


async def _wait_for_foreground_job(
  job: Job,
  *,
  wake_queue: WakeQueue,
  timeout_seconds: float,
  limit: int,
) -> str:
  wait_seconds, clamp_note = _bounded_wait(timeout_seconds, 'timeout_seconds')
  deadline = time.monotonic() + wait_seconds
  silent = False
  try:
    with wake_queue.waiter() as cancelled:
      while True:
        if await off_loop(
          wake_queue.wait, min(deadline, job.last_active() + turn_end.PATIENCE_SECONDS), cancelled
        ):
          break
        now = time.monotonic()
        if now >= deadline:
          break
        if now >= job.last_active() + turn_end.PATIENCE_SECONDS:
          silent = True
          break
  except asyncio.CancelledError:
    job.become_background()
    raise

  result, became_background = job.settle_foreground(limit)
  if became_background:
    result = f'{result}\n{job.id} continues in bg mode; read on with poll(id={job.id!r})'
    if silent:
      result = f'{result}\n{job.id} printed nothing for {turn_end.PATIENCE_SECONDS / 60:g} minutes'
  if clamp_note is not None:
    result = f'{result}\n[{clamp_note}]'
  return result


def _job_tools(live_run: _NativeRun) -> list[llm_mcp.Tool]:
  def start(command: str) -> Job:
    if len(command.strip()) == 0:
      raise ValueError('command must be non-empty')
    return live_run.registry.start(command, 'bg', live_run.brash_policy)

  async def job(
    command: str,
    mode: Literal['fg', 'bg'] = 'fg',
    timeout_seconds: float = _FOREGROUND_WAIT_SECONDS,
    limit: int = DEFAULT_LIMIT,
  ) -> str:
    started = await off_loop(start, command)
    if mode != 'fg':
      return f'started {started.id} ({mode})'
    # no await between this claim and the wait: an interrupt before it must leave a bg job
    started.become_foreground()
    return await _wait_for_foreground_job(
      started, wake_queue=live_run.wake_queue, timeout_seconds=timeout_seconds, limit=limit
    )

  def poll(id: str, limit: int = DEFAULT_LIMIT, tail: bool = False) -> str:
    return live_run.registry.get(id).poll(limit, tail=tail)

  async def kill(id: str) -> str:
    target = live_run.registry.get(id)
    return await off_loop(target.kill)

  def jobs() -> list[JobStatus]:
    return [entry.status() for entry in live_run.registry.values()]

  return [
    llm_mcp.FunctionTool(job, name='job', description=_JOB_DESCRIPTION),
    llm_mcp.FunctionTool(poll, name='poll', description=_POLL_DESCRIPTION),
    llm_mcp.FunctionTool(kill, name='kill', description=_KILL_DESCRIPTION),
    llm_mcp.FunctionTool(jobs, name='jobs', description=_JOBS_DESCRIPTION),
  ]


def _resume_notice(launches: Launches, facts: LaunchFacts, resume_log: Path) -> str:
  from bro.native.fork import Continuation

  continuation = Continuation.prepare(read(resume_log))
  for segment, bound in reversed(continuation.segments):
    if bound > 0:
      if segment.opened.get('restored', False):
        return trail_resume_notice()
      index = launches.baseline(segment.path.stem, bound + 1)
      return resume_notice(facts, None if index is None else launches.entries[index].facts)
  return resume_notice(facts, None)


def _session_options(
  spec: 'SessionRun', resume_log: Optional[Path], notice: Optional[str]
) -> list[str]:
  from ride.do_ride import encode_resolved_recipe

  options = [
    '--resolved-recipe',
    encode_resolved_recipe(spec.resolved_recipe),
    '--hold',
    spec.hold,
    '--activity-file',
    str(spec.activity_file),
  ]
  if resume_log is not None:
    options.extend(['--fork', str(resume_log)])
  if notice is not None:
    options.extend(['--resume-notice', notice])
  return options


class BroHarness(Harness):
  name = 'bro'

  @property
  def llm_providers(self) -> tuple[str, ...]:
    return loop.known_names()

  def facts(self) -> Variables:
    return {
      'tool_name_rule': StringVariable(
        'In your tool list it is `namespace__tool`:\n'
        'replace `::` with `__` and call that wire name directly.'
      ),
      'skipped_permission_prompt_notice': StringVariable(''),
    }

  def prompt_instructions(self) -> str:
    return '\n'.join(
      [
        '## Skills',
        '',
        'Third-party skills load through `bro::skill`. A user message starting with `/<name>` '
        'requests that skill: call `bro::skill` with its name, then execute the returned '
        'instructions with the rest of the message as arguments. An empty body means the skill '
        'is unavailable.',
      ]
    )

  def can_end_session(self) -> bool:
    return True

  def serve(self, reach: 'Reach') -> Service:
    server_specs = ()
    if reach.files is not None:
      tool_names = () if reach.files.write else dev_mcp.READ_ONLY
      server_specs = (dev_mcp.toolset.manifest(*tool_names),)
    unserved = tuple(group.key.name for group in (reach.web, reach.delegation) if group is not None)
    return Service(server_specs=server_specs, unserved=unserved)

  def own_tools(self, bro: 'BaseBro', live_run: 'LiveRun | None') -> tuple[llm_mcp.Tool, ...]:
    tools = [spell_store.build_skill_tool()]
    if bro.reach().brash is None:
      return tuple(tools)
    if live_run is None:
      raise RuntimeError('job tools require a live run')
    tools.extend(_job_tools(cast(_NativeRun, live_run)))
    return tuple(tools)

  async def end_session(self, result: str, end_reason: SessionEndReason) -> str:
    from bro.bro import AnswerDelivered, BroRaised

    if end_reason == 'ok':
      raise AnswerDelivered(result)
    if end_reason == 'raised':
      raise BroRaised(result)
    raise ValueError(f'unsupported session end reason {end_reason!r}')

  def scope_recipe(self) -> ScopeRecipe:
    return _BRO_RUN_RECIPE

  def preflight_auth(self, spec: 'SessionSpec', scoped: ScopedSecrets) -> Optional[str]:
    del spec, scoped
    return None

  def session_exists(self, workspace: Workspace) -> bool:
    try:
      return continuable(workspace.path / 'session' / RUNS) is not None
    except UnsupportedFormat:
      return False

  def missing_session_error(self, workspace: Workspace) -> str:
    try:
      continuable(workspace.path / 'session' / RUNS)
    except UnsupportedFormat:
      return (
        f'cannot resume bro harness workspace {workspace.name!r}: '
        'its session records predate run log format 2'
      )
    return f'cannot resume bro harness workspace {workspace.name!r}: it holds no session run log'

  def read_subject(self, workspace: Workspace) -> str | None:
    from ride.session import resume_metadata

    data = resume_metadata(workspace)
    return None if data is None else data.get('subject')

  def history_refusal(self, history: 'History', recipe: 'Recipe | None' = None) -> str | None:
    from bro.native.restoring import history_refusal

    return history_refusal(history, recipe)

  def restored_records(
    self, workspace: Workspace, history: 'History'
  ) -> tuple['RestoredRecord', ...]:
    from bro.native.restoring import restored_records

    del workspace
    return restored_records(history)

  def prepare_session(self, run: 'SessionRun') -> None:
    del run

  def clean_cache(self, *, dry_run: bool = False) -> None:
    del dry_run

  def setup_runtime(self) -> None:
    pass

  def runtime_image(self) -> RuntimeImage:
    return RuntimeImage()

  def provision_bundle(self, root: Path, target: tuple[str, ...]) -> tuple[str, ...]:
    del root, target
    return ()

  def check_runtime(self) -> None:
    subprocess.run([spawn.console_script('bro'), '--version'], check=True)

  def run_session(self, spec: 'SessionRun', launch_facts: LaunchFacts) -> int:
    from ride.do_ride import run_agent

    try:
      executable = spawn.console_script('bro')
    except FileNotFoundError as error:
      log.error('%s', error)
      return 1
    directory = session_dir()
    if directory is None:
      raise RuntimeError('native session requires a session directory')
    resume_log = continuable(directory / RUNS) if spec.resume else None
    if spec.resume and resume_log is None:
      log.error('no bro harness session run log for workspace %s', spec.name)
      return 1
    run_log = new_path(directory / RUNS)
    if resume_log is not None and run_log.name <= resume_log.name:
      log.error(
        'cannot continue run log %s: the new run log %s would not sort after it',
        resume_log,
        run_log,
      )
      return 1
    private_directory(run_log.parent)
    try:
      launches = Launches.load(directory)
      notice = None if resume_log is None else _resume_notice(launches, launch_facts, resume_log)
      launches.register(run_log.stem, 0, launch_facts)
    except ValueError as error:
      log.error('%s', error)
      return 1
    verb = 'run' if spec.solo else 'chat'
    argv = [
      executable,
      verb,
      *_session_options(spec, resume_log, notice),
      '--run-log',
      str(run_log),
      '--',
      spec.bro,
      *([] if spec.prompt is None else [spec.prompt]),
    ]
    pointer = trail_pointer.path()
    if pointer is None:
      raise RuntimeError('native session requires a trail pointer path')
    pointer.unlink(missing_ok=True)
    recording = (
      nullcontext()
      if 'TRAILS_DISABLED' in os.environ
      else session_recorder(run_log, directory / 'bro' / 'session-recorder.log', os.environ)
    )
    with recording:
      env = dict(os.environ)
      env.pop('RIDE_SUMMONER', None)
      return run_agent(argv, env=env)

  def container_extras(
    self, spec: 'SessionSpec', workspace: Workspace, scoped: ScopedSecrets
  ) -> ContainerExtras:
    del spec, workspace, scoped
    return ContainerExtras(env={}, mounts=())

  def prepare_unboxed_env(
    self, spec: 'SessionSpec', records: Path, tree: Path, env: dict[str, str]
  ) -> None:
    del spec, records, tree, env

  def prepare_boxed_member_env(
    self, spec: 'SessionSpec', records: Path, member_root: PurePath, env: dict[str, str]
  ) -> None:
    del spec, records, member_root, env


BRO = BroHarness()
_BRO_RUN_RECIPE = ScopeRecipe(
  name='bro-run',
  harness=BRO,
  auth_secret=None,
  llm_key=True,
)
