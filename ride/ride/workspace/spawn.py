"""broker spawner adapters for container and host-process launches.

`DockerSpawner` unwraps a broker-free `ride.workspace.docker.Launch`, adds
`BROKER_UPSTREAM` (the provisioned channel under the container-facing host name)
and `BROKER_MISSION`, and runs the shared blocking container prepare off-loop. A TTY root attaches with inherited stdio
and host-log redirection; a headless root inherits separate stdout and stderr;
a headless child captures merged output in a bounded ring and can remove its
workspace after a clean exit when the workspace records itself throwaway — a
failed or killed child's stays on disk for inspection. The neutral launch owns
the complete docker inputs, including the explicit env snapshot.

`ProcessSpawner` adds the provisioned channel's loopback address and mission id
to the launch's explicit environment.
An interactive root inherits stdio and gets signal and host-log handling;
a headless child owns a process group, captures bounded merged output, requires
private-credential cleanup, and removes its throwaway workspace or joined-member
records only after a clean exit.

`ExecSpawner` runs a joined member inside its boxed party's running container
behind a `docker exec` client. The client's death does not end the process
inside, so spawn completes only once the member's process record (written ahead
of the session command) or the client's exit is seen, and a kill signals
through the container after checking the recorded start time against its
`/proc` — a late kill finds no target and never a reused pid.
"""

import asyncio
import contextlib
import json
import os
import shutil
import signal
import stat
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from bro.base import log
from bro.broker.brotocol import Talk, encode_talk
from bro.broker.environment import BROKER_CHANNEL, BROKER_MISSION, BROKER_TALK, BROKER_UPSTREAM
from bro.broker.spawn import ChildHandle, LaunchSpec, RingBuffer, Spawner
from bro.broker.transport import Provisioned
from bro.broker.transports.tcp import LOCAL_HOST
from bro.monitor import PROCESS_FILENAME, workspace_session_dir
from ride.credential_applier import CredentialApplier
from ride.workspace.docker import (
  CONTAINER_BROKER_HOST,
  DETACH_FLAG,
  Launch as DockerLaunch,
  MemberExec,
  container_running,
  member_kill_argv,
  prepare_container,
  prepare_member_exec,
  suspend_until_continued,
)
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace

DEFAULT_RING_BYTES = 1 << 16  # 64 KiB — a full traceback + context, bounded

_DRAIN_CHUNK = 65536
# seconds a process child gets to end on SIGTERM before its group is SIGKILLed:
# room for do-ride's Claude path to flush a transcript and finish its own exit grace
PROCESS_TERM_GRACE = 30.0


@dataclass(frozen=True)
class DockerLaunchSpec(LaunchSpec):
  """broker adapter around a supervision-neutral container launch."""

  launch: DockerLaunch
  capture_output: bool = True
  ring_bytes: int = DEFAULT_RING_BYTES


@dataclass(frozen=True)
class ProcessLaunchSpec(LaunchSpec):
  """A process launch with an explicit full environment snapshot and supervision policy."""

  command: list[str]
  cwd: str
  env: dict[str, str]
  interactive: bool = True
  capture_output: bool = False
  ring_bytes: int = DEFAULT_RING_BYTES
  workspace: Optional[str] = None
  party_workspace: Optional[str] = None
  records_directory: Optional[str] = None
  cleanup_directory: Optional[str] = None

  def __post_init__(self) -> None:
    if self.interactive and self.capture_output:
      raise ValueError('an interactive process launch cannot capture its inherited streams')
    if not self.capture_output and (
      self.workspace is not None
      or self.party_workspace is not None
      or self.records_directory is not None
      or self.cleanup_directory is not None
    ):
      raise ValueError('process child cleanup requires captured headless supervision')
    if self.workspace is not None and self.records_directory is not None:
      raise ValueError('a process child cannot own a workspace and party-member records')
    if (self.party_workspace is None) != (self.records_directory is None):
      raise ValueError('party workspace and member records must be set together')


@dataclass(frozen=True)
class ExecLaunchSpec(LaunchSpec):
  """broker adapter around a supervision-neutral member exec."""

  launch: MemberExec
  party_workspace: str
  records_directory: str
  ring_bytes: int = DEFAULT_RING_BYTES


def _broker_launch(
  launch: DockerLaunch, channel: Provisioned, mission: str, talk: Talk
) -> DockerLaunch:
  """Add the provisioned broker upstream and the peer's mission id to a neutral container launch."""
  env = dict(launch.env)
  env.pop(BROKER_CHANNEL, None)
  env[BROKER_UPSTREAM] = channel.host_endpoint.address(CONTAINER_BROKER_HOST)
  env[BROKER_MISSION] = mission
  env[BROKER_TALK] = encode_talk(talk)
  return replace(launch, env=env)


async def _force_remove(container_id: str) -> None:
  # --rm removes the container on its process's exit; -f also covers a wedged one.
  # best-effort: a teardown race (already gone) is not an error.
  process = await asyncio.create_subprocess_exec(
    'docker',
    'rm',
    '-f',
    container_id,
    stdout=asyncio.subprocess.DEVNULL,
    stderr=asyncio.subprocess.DEVNULL,
  )
  await process.wait()


async def _stop_container(container_id: str) -> None:
  process = await asyncio.create_subprocess_exec(
    'docker',
    'stop',
    '--time',
    str(int(PROCESS_TERM_GRACE)),
    container_id,
    stdout=asyncio.subprocess.DEVNULL,
    stderr=asyncio.subprocess.DEVNULL,
  )
  await process.wait()
  # Stopping a created container can succeed before its pending start reaches Docker.
  await _force_remove(container_id)


class _DockerChild(ChildHandle):
  def __init__(
    self,
    container_id: str,
    process: asyncio.subprocess.Process,
    ring_bytes: int,
    workspace: Optional[Workspace],
    party_name: str,
    party_members: 'PartyMembers',
  ):
    self._container_id = container_id
    self._process = process
    self._ring = RingBuffer(ring_bytes)
    self._drain = asyncio.create_task(self._drain_output())
    self._workspace = workspace  # a derived throwaway workspace, removed on a clean exit
    self._party_name = party_name
    self._party_members = party_members
    self._stopping: asyncio.Task[None] | None = None

  async def _drain_output(self) -> None:
    assert self._process.stdout is not None  # carries stderr too (merged at spawn)
    while True:
      chunk = await self._process.stdout.read(_DRAIN_CHUNK)
      if len(chunk) == 0:
        return
      self._ring.write(chunk)

  def _detach_workspace(self) -> Optional[Workspace]:
    # wait() and kill() can both get here (the timeout path kills, then the attach
    # exits); the swap runs synchronously on the one loop, so the workspace is
    # settled exactly once — a kill's keep decision holds even when the attach
    # later exits 0.
    workspace, self._workspace = self._workspace, None
    return workspace

  async def _remove_workspace(self, workspace: Workspace) -> None:
    # best-effort: a child's dirs must never break lifecycle routing
    try:
      # remove() shells out (image discovery, root-escalated rm); keep it off the loop
      await asyncio.to_thread(workspace.remove)
    except (RuntimeError, OSError) as e:
      log.warning('could not remove broker child workspace %s: %s', workspace.name, e)

  async def wait(self) -> int:
    code = await self._process.wait()
    await self._drain  # let the final output land in the ring before tail() is read
    if self._stopping is not None:
      await asyncio.shield(self._stopping)
    await self._party_members.end(self._party_name)
    workspace = self._detach_workspace()
    if workspace is not None:
      if code == 0 and not _credential_operations(workspace):
        await self._remove_workspace(workspace)
      else:
        workspace.record_session_end(code)
        log.info('child exited with code %d; keeping workspace %s', code, workspace.name)
    return code

  async def _stop(self) -> None:
    workspace = self._detach_workspace()
    try:
      await self._party_members.end(self._party_name)
    finally:
      await _stop_container(self._container_id)
    if workspace is not None:
      workspace.record_session_end(None)
      log.info('child killed; keeping workspace %s', workspace.name)

  async def kill(self) -> None:
    if self._stopping is None:
      self._stopping = asyncio.create_task(self._stop())
    await asyncio.shield(self._stopping)

  def output_tail(self) -> str:
    return self._ring.tail().decode('utf-8', errors='replace')


class _HostLogRedirect:
  """point this process's stdout/stderr fds at the session host log while an
  interactive child owns the terminal.

  The child inherits the real terminal fds at spawn, so only this process's later
  output moves: mid-session host lines (summon lifecycle, broker warnings) and the
  inherited-fd output of spawner shell-outs (a mid-session `docker build` for a
  spawned child) land in the file instead of painting over the child's raw-mode UI.
  Both fds move because a shell-out is free to write progress to either. When
  stderr is not a terminal the flip is a no-op — headless consumers read those
  lines from stderr, and there is no screen to corrupt. When anything was written
  during the span, `restore()` points at it with one line (path + line count) on
  the restored terminal."""

  def __init__(self, path: Path):
    self._path = path
    self._saved: Optional[tuple[int, int]] = None
    self._file_fd = -1
    self._start_size = 0

  def flip(self) -> None:
    if not os.isatty(2):
      return
    sys.stdout.flush()
    sys.stderr.flush()
    self._path.parent.mkdir(parents=True, exist_ok=True)
    # kept open until restore(), and O_RDWR rather than O_WRONLY: the post-session
    # line count fstat+preads through this fd — valid even if the file is unlinked
    # meanwhile
    self._file_fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    self._start_size = os.fstat(self._file_fd).st_size
    self._saved = (os.dup(1), os.dup(2))
    os.dup2(self._file_fd, 1)
    os.dup2(self._file_fd, 2)

  def restore(self) -> None:
    if self._saved is None:
      return
    saved_stdout, saved_stderr = self._saved
    self._saved = None
    sys.stdout.flush()
    sys.stderr.flush()
    os.dup2(saved_stdout, 1)
    os.dup2(saved_stderr, 2)
    os.close(saved_stdout)
    os.close(saved_stderr)
    appended = os.fstat(self._file_fd).st_size - self._start_size
    if appended > 0:
      line_count = os.pread(self._file_fd, appended, self._start_size).count(b'\n')
      noun = 'line' if line_count == 1 else 'lines'
      log.info('session host log: %s (%d %s this session)', self._path, line_count, noun)
    os.close(self._file_fd)
    self._file_fd = -1


class _AttachedHandle(ChildHandle):
  """base handle for an interactive root: the child owns the inherited stdio.

  While attached, SIGINT is forwarded to the child rather than left to raise
  KeyboardInterrupt inside the event loop — an interrupt is meant for the session, and
  unwinding the loop would tear down the broker under it. The child and this process
  share the foreground process group (the child must keep reading the controlling
  TTY), so on a group-wide TTY interrupt the child may also receive the signal
  directly; the forward only matters for a signal targeted at the launcher. For the
  same span — child spawn to child exit — host output is redirected to `host_log`
  (`_HostLogRedirect`). `wait()` restores default SIGINT handling and the real fds
  once the child exits, then runs the subtype's `_on_exited` teardown.
  `output_tail()` is empty — the streams belong to the TTY."""

  def __init__(self, process: asyncio.subprocess.Process, host_log: Optional[Path] = None):
    self._process = process
    self._interrupt_forwarded = False
    self._loop = asyncio.get_running_loop()
    self._loop.add_signal_handler(signal.SIGINT, self._forward_sigint)
    self._redirect = _HostLogRedirect(host_log) if host_log is not None else None
    if self._redirect is not None:
      self._redirect.flip()

  def _forward_sigint(self) -> None:
    if self._process.returncode is None:
      self._interrupt_forwarded = True
      self._process.send_signal(signal.SIGINT)

  async def wait(self) -> int:
    try:
      return await self._wait_child()
    finally:
      self._loop.remove_signal_handler(signal.SIGINT)
      if self._redirect is not None:
        self._redirect.restore()
      await self._on_exited()

  async def _wait_child(self) -> int:
    return await self._process.wait()

  async def _on_exited(self) -> None:
    """subtype teardown, run after the child exits and before `wait()` returns."""

  def output_tail(self) -> str:
    return ''


class _AttachedRoot(_AttachedHandle):
  """handle for the interactive container root: the docker client owns the stdio.

  A client exit is ambiguous: the container may have exited (the client's code is its
  exit code), or the user hit Ctrl+Z — the client's detach key — and the container
  lives on. `_wait_child` tells them apart by the container's running state (the
  client exits 0 either way), suspends the session Ctrl+Z-style, and re-attaches on
  resume. A forwarded SIGINT also exits the client with 0, so ending the session on
  interrupt rides the remembered forward, not the exit code."""

  def __init__(
    self,
    container_id: str,
    process: asyncio.subprocess.Process,
    host_log: Optional[Path] = None,
  ):
    super().__init__(process, host_log)
    self._container_id = container_id

  async def _wait_child(self) -> int:
    while True:
      code = await self._process.wait()
      if code != 0 or self._interrupt_forwarded:
        return code
      if not await asyncio.to_thread(container_running, self._container_id):
        return code
      await asyncio.to_thread(suspend_until_continued, self._container_id)
      self._process = await asyncio.create_subprocess_exec(
        'docker', 'attach', DETACH_FLAG, self._container_id
      )

  async def _on_exited(self) -> None:
    # a tty attach runs with docker's sig-proxy off, so the client can die (e.g. a
    # SIGINT targeted at it) while the container lives on. Client exit ends the
    # session either way; force-remove so the container follows — a no-op on the
    # normal path, where the container already exited and --rm is removing it.
    await _force_remove(self._container_id)

  async def kill(self) -> None:
    await _force_remove(self._container_id)


class _AttachedProcess(_AttachedHandle):
  """handle for the interactive host root: the child process itself owns the stdio."""

  async def kill(self) -> None:
    if self._process.returncode is None:
      self._process.kill()
      await self._process.wait()


class _HeadlessProcess(ChildHandle):
  """handle for a non-interactive host root with inherited, separate streams."""

  def __init__(self, process: asyncio.subprocess.Process):
    self._process = process

  async def wait(self) -> int:
    return await self._process.wait()

  async def kill(self) -> None:
    if self._process.returncode is None:
      self._process.kill()
      await self._process.wait()

  def output_tail(self) -> str:
    return ''


def _remove_member_directory(parent: int, name: str, descriptor: int) -> None:
  original = os.fstat(descriptor)

  def check_identity() -> None:
    if not os.path.samestat(os.stat(name, dir_fd=parent, follow_symlinks=False), original):
      raise ValueError(f'{name} changed during member settlement')

  check_identity()
  with os.scandir(descriptor) as entries:
    for entry in entries:
      if stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
        shutil.rmtree(entry.name, dir_fd=descriptor)
      else:
        os.unlink(entry.name, dir_fd=descriptor)
  check_identity()
  os.rmdir(name, dir_fd=parent)


def _adopt_member_trails(records: int, *, keep_records: bool) -> None:
  from bro.trails.directory import open_directory
  from bro.trails.local import LocalStore
  from bro.trails.store import local_root
  from bro.trails.transfer import import_layout

  with contextlib.ExitStack() as stack:
    try:
      trails = stack.enter_context(open_directory('trails', parent=records))
      source = stack.enter_context(open_directory('store', parent=trails))
    except FileNotFoundError:
      return
    with LocalStore(local_root(), allow_external_parents=True) as store:
      import_layout(source, store)
    if keep_records:
      _remove_member_directory(trails, 'store', source)


def _settle_member_records(records: Path, *, keep_records: bool) -> None:
  from bro.trails.directory import open_directory
  from bro.trails.store import ToolNotFound, TrailCollision, TrailNotFound

  try:
    with (
      open_directory(records.parent.parent) as workspace,
      open_directory(records.parent.name, parent=workspace) as party,
      open_directory(records.name, parent=party) as member,
    ):
      _adopt_member_trails(member, keep_records=keep_records)
      if not keep_records:
        _remove_member_directory(party, records.name, member)
  except (OSError, ValueError, RuntimeError, ToolNotFound, TrailCollision, TrailNotFound) as error:
    log.warning('could not settle party member records %s: %s', records, error)


async def _settle_member(
  party_members: 'PartyMembers',
  member: ChildHandle,
  party_workspace: Optional[str],
  records: Optional[Path],
  code: Optional[int],
) -> None:
  """release a joined member's party registration and settle its records:
  removed after a clean exit, kept for inspection otherwise."""
  if party_workspace is not None:
    party_members.remove(party_workspace, member)
  if records is None:
    return
  await asyncio.to_thread(_settle_member_records, records, keep_records=code != 0)
  if code is None:
    log.info('party member killed; keeping records %s', records)
  elif code != 0:
    log.info('party member exited with code %d; keeping records %s', code, records)


class _ProcessChild(ChildHandle):
  """A process-group child with private and persistent-record teardown."""

  def __init__(
    self,
    process: asyncio.subprocess.Process,
    ring_bytes: int,
    workspace: Optional[Workspace],
    party_workspace: Optional[str],
    records_directory: Optional[Path],
    cleanup_directory: Optional[Path],
    workspace_lock: contextlib.ExitStack,
    party_members: 'PartyMembers',
    credential_applier: CredentialApplier | None = None,
  ):
    self._credential_applier = credential_applier
    self._process = process
    self._ring = RingBuffer(ring_bytes)
    self._drain = asyncio.create_task(self._drain_output())
    self._workspace = workspace
    self._party_workspace = party_workspace
    self._records_directory = records_directory
    self._cleanup_directory = cleanup_directory
    self._workspace_lock = workspace_lock
    self._party_members = party_members
    self._settlement: Optional[asyncio.Task[None]] = None
    self._killed = False

  async def _drain_output(self) -> None:
    assert self._process.stdout is not None
    while True:
      chunk = await self._process.stdout.read(_DRAIN_CHUNK)
      if len(chunk) == 0:
        return
      self._ring.write(chunk)

  def _detach_resources(
    self,
  ) -> tuple[Optional[Workspace], Optional[Path], Optional[Path], contextlib.ExitStack]:
    workspace, self._workspace = self._workspace, None
    records, self._records_directory = self._records_directory, None
    directory, self._cleanup_directory = self._cleanup_directory, None
    workspace_lock, self._workspace_lock = self._workspace_lock, contextlib.ExitStack()
    return workspace, records, directory, workspace_lock

  async def _remove_directory(self, directory: Path) -> None:
    await asyncio.to_thread(shutil.rmtree, directory)

  def _signal_process(self, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError):
      self._process.send_signal(signum)

  def _signal_group(self, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError):
      os.killpg(self._process.pid, signum)

  async def _settle_once(self, code: Optional[int]) -> None:
    if self._workspace is not None:
      await self._party_members.end(self._workspace.name)
    party_workspace, self._party_workspace = self._party_workspace, None
    workspace, records, directory, workspace_lock = self._detach_resources()
    with workspace_lock:
      if self._credential_applier is not None:
        await asyncio.to_thread(self._credential_applier.close)
      if directory is not None:
        await self._remove_directory(directory)
      await _settle_member(self._party_members, self, party_workspace, records, code)
      if workspace is None:
        return
      if code == 0 and not _credential_operations(workspace):
        try:
          await asyncio.to_thread(workspace.remove)
        except (RuntimeError, OSError) as error:
          log.warning('could not remove broker child workspace %s: %s', workspace.name, error)
        return
      workspace.record_session_end(code)
      if code is None:
        log.info('child killed; keeping workspace %s', workspace.name)
      else:
        log.info('child exited with code %d; keeping workspace %s', code, workspace.name)

  async def _settle(self, code: Optional[int]) -> None:
    if self._settlement is None:
      self._settlement = asyncio.create_task(self._settle_once(code))
    await asyncio.shield(self._settlement)

  async def wait(self) -> int:
    code = await self._process.wait()
    await self._drain
    await self._settle(None if self._killed else code)
    return code

  async def kill(self) -> None:
    self._killed = True
    self._signal_process(signal.SIGTERM)
    try:
      async with asyncio.timeout(PROCESS_TERM_GRACE):
        await self._process.wait()
        await asyncio.shield(self._drain)
    except TimeoutError:
      self._signal_group(signal.SIGKILL)
      await self._process.wait()
      await self._drain
    await self._settle(None)

  def output_tail(self) -> str:
    return self._ring.tail().decode('utf-8', errors='replace')


class PartyMembers:
  """the live joined members of each party, keyed by its workspace name — one
  registry shared by every spawner of a broker root, so a party's end reaches
  its members whichever spawner runs them."""

  def __init__(self):
    self._members: dict[str, dict[ChildHandle, str]] = {}
    self._ended: set[str] = set()

  def add(self, workspace: str, records: Path, member: ChildHandle) -> bool:
    if workspace in self._ended:
      return False
    self._members.setdefault(workspace, {})[member] = records.name
    return True

  def remove(self, workspace: str, member: ChildHandle) -> None:
    members = self._members.get(workspace)
    if members is None:
      return
    members.pop(member, None)
    if len(members) == 0:
      self._members.pop(workspace)

  async def end(self, workspace: str) -> None:
    if workspace in self._ended:
      return
    self._ended.add(workspace)
    members = self._members.pop(workspace, {})
    for name in members.values():
      log.warning('party %s ended; killing joined member %s', workspace, name)
    results = await asyncio.gather(
      *(member.kill() for member in members),
      return_exceptions=True,
    )
    errors = [result for result in results if isinstance(result, Exception)]
    if len(errors) > 0:
      raise ExceptionGroup(f'could not stop every member of party {workspace}', errors)


class _ExecChild(ChildHandle):
  """A boxed party member behind its `docker exec` client."""

  def __init__(
    self,
    container_id: str,
    process: asyncio.subprocess.Process,
    ring_bytes: int,
    record_path: Path,
    party_workspace: str,
    records_directory: Path,
    party_members: PartyMembers,
  ):
    self._container_id = container_id
    self._process = process
    self._ring = RingBuffer(ring_bytes)
    self._drain = asyncio.create_task(self._drain_output())
    self._record_path = record_path
    self._party_workspace: Optional[str] = party_workspace
    self._records_directory: Optional[Path] = records_directory
    self._party_members = party_members
    self._settlement: Optional[asyncio.Task[None]] = None
    self._killed = False

  async def _drain_output(self) -> None:
    assert self._process.stdout is not None
    while True:
      chunk = await self._process.stdout.read(_DRAIN_CHUNK)
      if len(chunk) == 0:
        return
      self._ring.write(chunk)

  async def wait_started(self) -> None:
    """block until the member's process record or the client's exit is seen —
    the handshake a kill's in-container signal needs (the record is host-visible
    through the party bind)."""
    while not self._record_path.exists() and self._process.returncode is None:
      await asyncio.sleep(0.05)

  def _member_process(self) -> Optional[tuple[int, str]]:
    """the recorded (pid, start ticks) of the process inside the container, or
    None once the member removed its record at exit."""
    try:
      text = self._record_path.read_text()
    except OSError:
      return None
    try:
      record = json.loads(text)
      pid, start_time = record['pid'], record['start_time']
    except (ValueError, KeyError, TypeError):
      pid, start_time = None, None
    prefix = 'linux-ticks:'
    if not isinstance(pid, int) or not isinstance(start_time, str):
      log.warning('unreadable member process record %s', self._record_path)
      return None
    if not start_time.startswith(prefix):
      log.warning('member process record %s carries no linux ticks', self._record_path)
      return None
    return pid, start_time.removeprefix(prefix)

  async def _signal_member(self, signal_name: str) -> None:
    member = self._member_process()
    if member is None:
      return
    pid, start_ticks = member
    process = await asyncio.create_subprocess_exec(
      *member_kill_argv(self._container_id, pid, start_ticks, signal_name),
      stdout=asyncio.subprocess.DEVNULL,
      stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:  # the party's container is gone, and the member with it
      log.verbose(
        'member %s signal exec failed: %s', signal_name, stderr.decode(errors='replace').strip()
      )

  async def _settle_once(self, code: Optional[int]) -> None:
    party_workspace, self._party_workspace = self._party_workspace, None
    records, self._records_directory = self._records_directory, None
    await _settle_member(self._party_members, self, party_workspace, records, code)

  async def _settle(self, code: Optional[int]) -> None:
    if self._settlement is None:
      self._settlement = asyncio.create_task(self._settle_once(code))
    await asyncio.shield(self._settlement)

  async def wait(self) -> int:
    code = await self._process.wait()
    await self._drain
    await self._settle(None if self._killed else code)
    return code

  async def kill(self) -> None:
    self._killed = True
    await self._signal_member('TERM')
    try:
      async with asyncio.timeout(PROCESS_TERM_GRACE):
        await self._process.wait()
        await asyncio.shield(self._drain)
    except TimeoutError:
      await self._signal_member('KILL')
      await self._process.wait()
      await self._drain
    await self._settle(None)

  def output_tail(self) -> str:
    return self._ring.tail().decode('utf-8', errors='replace')


class ExecSpawner(Spawner):
  def __init__(self, party_members: Optional[PartyMembers] = None, *, credentials=None):
    self._credentials = credentials
    self._party_members = party_members if party_members is not None else PartyMembers()

  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    assert isinstance(launch, ExecLaunchSpec)
    env = dict(launch.launch.env)
    env.pop(BROKER_CHANNEL, None)
    env[BROKER_UPSTREAM] = channel.host_endpoint.address(CONTAINER_BROKER_HOST)
    env[BROKER_MISSION] = mission
    env[BROKER_TALK] = encode_talk(talk)
    member_exec = replace(launch.launch, env=env)
    argv = await asyncio.to_thread(prepare_member_exec, member_exec)
    if self._credentials is not None:
      from ride.workspace.docker import member_store_dir

      self._credentials(
        mission,
        CredentialApplier(
          {**env, 'BRO_STORE': str(member_store_dir(member_exec.member))}, member_exec.container
        ),
      )
    process = await asyncio.create_subprocess_exec(
      *argv,
      stdin=asyncio.subprocess.DEVNULL,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.STDOUT,
    )
    records = Path(launch.records_directory)
    child = _ExecChild(
      member_exec.container,
      process,
      launch.ring_bytes,
      workspace_session_dir(records) / PROCESS_FILENAME,
      launch.party_workspace,
      records,
      self._party_members,
    )
    await child.wait_started()
    if not self._party_members.add(launch.party_workspace, records, child):
      await child.kill()
      raise ValueError(f'party {launch.party_workspace!r} ended before the member started')
    return child


class _HeadlessRoot(ChildHandle):
  """handle for a non-TTY container root with inherited, separate streams."""

  def __init__(self, container_id: str, process: asyncio.subprocess.Process):
    self._container_id = container_id
    self._process = process

  async def wait(self) -> int:
    code = await self._process.wait()
    await _force_remove(self._container_id)
    return code

  async def kill(self) -> None:
    await _force_remove(self._container_id)

  def output_tail(self) -> str:
    return ''


def _prepare_docker_spawn(
  launch: DockerLaunchSpec, channel: Provisioned, mission: str, talk: Talk
) -> tuple[str, Optional[Workspace]]:
  docker_launch = _broker_launch(launch.launch, channel, mission, talk)
  workspace = Workspace.ensure(docker_launch.name, docker_launch.attachments, Isolation.BOXED)
  container_id = prepare_container(docker_launch)
  if not workspace.metadata.throwaway:
    return container_id, None
  workspace.clear_session_end()
  return container_id, workspace


class DockerSpawner(Spawner):
  def __init__(
    self,
    host_log: Optional[Path] = None,
    party_members: Optional[PartyMembers] = None,
    *,
    credentials=None,
  ):
    self._credentials = credentials
    self._host_log = host_log
    self._party_members = party_members if party_members is not None else PartyMembers()

  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    assert isinstance(launch, DockerLaunchSpec)
    container_id, workspace = await asyncio.to_thread(
      _prepare_docker_spawn, launch, channel, mission, talk
    )
    if self._credentials is not None:
      from ride.workspace.docker import IMAGE_ENV

      self._credentials(
        mission,
        CredentialApplier(
          {**IMAGE_ENV, **launch.launch.env, 'BRO_STORE': '/home/ride/.bro'}, container_id
        ),
      )
    if launch.launch.tty:
      process = await asyncio.create_subprocess_exec(
        'docker', 'start', '-a', '-i', DETACH_FLAG, container_id
      )
      return _AttachedRoot(container_id, process, host_log=self._host_log)
    if not launch.capture_output:
      process = await asyncio.create_subprocess_exec('docker', 'start', '-a', container_id)
      return _HeadlessRoot(container_id, process)
    process = await asyncio.create_subprocess_exec(
      'docker',
      'start',
      '-a',
      container_id,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.STDOUT,
    )
    return _DockerChild(
      container_id,
      process,
      launch.ring_bytes,
      workspace,
      launch.launch.name,
      self._party_members,
    )


class _CleanupLease:
  def __init__(self, directory: Optional[Path]):
    self.directory = directory
    self.transferred = False

  def transfer(self) -> None:
    self.transferred = True


@contextlib.asynccontextmanager
async def _cleanup_on_failure(directory: Optional[Path]) -> AsyncIterator[_CleanupLease]:
  lease = _CleanupLease(directory)
  try:
    yield lease
  finally:
    if directory is not None and not lease.transferred:
      await asyncio.to_thread(shutil.rmtree, directory)


class ProcessSpawner(Spawner):
  def __init__(
    self,
    host_log: Optional[Path] = None,
    party_members: Optional[PartyMembers] = None,
    *,
    credentials=None,
  ):
    self._credentials = credentials
    self._host_log = host_log
    self._party_members = party_members if party_members is not None else PartyMembers()

  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle:
    assert isinstance(launch, ProcessLaunchSpec)
    env = dict(launch.env)
    env.pop(BROKER_CHANNEL, None)
    env[BROKER_UPSTREAM] = channel.host_endpoint.address(LOCAL_HOST)
    env[BROKER_MISSION] = mission
    env[BROKER_TALK] = encode_talk(talk)
    credential_applier = None
    if self._credentials is not None:
      credential_applier = CredentialApplier(env)
      self._credentials(mission, credential_applier)
    cleanup_directory = None if launch.cleanup_directory is None else Path(launch.cleanup_directory)
    records_directory = None if launch.records_directory is None else Path(launch.records_directory)
    async with _cleanup_on_failure(cleanup_directory) as cleanup:
      with contextlib.ExitStack() as workspace_lock:
        workspace = None if launch.workspace is None else Workspace.open(launch.workspace)
        if workspace is not None:
          if workspace.isolation is not Isolation.UNBOXED or not workspace.metadata.throwaway:
            raise ValueError(
              f'process child workspace {workspace.name!r} is not throwaway and unboxed'
            )
          workspace_lock.enter_context(workspace.hold_session_lock())
          workspace.clear_session_end()
        process = await asyncio.create_subprocess_exec(
          *launch.command,
          cwd=launch.cwd,
          env=env,
          stdout=asyncio.subprocess.PIPE if launch.capture_output else None,
          stderr=asyncio.subprocess.STDOUT if launch.capture_output else None,
          start_new_session=launch.capture_output,
        )
        if launch.interactive:
          return _AttachedProcess(process, self._host_log)
        if launch.capture_output:
          cleanup.transfer()
          child = _ProcessChild(
            process,
            launch.ring_bytes,
            workspace,
            launch.party_workspace,
            records_directory,
            cleanup_directory,
            workspace_lock.pop_all(),
            self._party_members,
            credential_applier=credential_applier,
          )
          if launch.party_workspace is not None:
            assert records_directory is not None
            if not self._party_members.add(launch.party_workspace, records_directory, child):
              await child.kill()
              raise ValueError(f'party {launch.party_workspace!r} ended before the member started')
          return child
        return _HeadlessProcess(process)


def _credential_operations(workspace: Workspace) -> bool:
  try:
    data = json.loads(workspace.resume_file.read_text())
  except FileNotFoundError:
    return False
  operation = data.get('override_operation', {})
  return operation.get('kind') == 'credentials' or (workspace.path / 'credential-receipts').is_dir()
