"""Lifetime-owned command producers and their one session-local output store."""

import contextlib
import errno
import fcntl
import hashlib
import itertools
import json
import os
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional, Self

from bro import job_supervisor
from bro.base import log, spawn
from bro.base.credential_environment import overlay
from bro.base.text_window import format_size
from bro.monitor import SESSION_DIR_ENV, session_dir

WATCH_DIRNAME = 'watch'
OWNER_ENV = 'BRO_WATCH_OWNER'
PRODUCER_ENV = 'BRO_WATCH_PRODUCER'
PRODUCER_READY_FD_ENV = 'BRO_WATCH_READY_FD'
PRODUCER_OWNER_PATH_ENV = 'BRO_WATCH_OWNER_PATH'
PRODUCER_DIRECTORY_ENV = 'BRO_WATCH_DIRECTORY'
PRODUCER_SLUG_ENV = 'BRO_WATCH_SLUG'
PRODUCER_COMMAND_ENV = 'BRO_WATCH_COMMAND'
PRODUCER_POLICY_ENV = 'BRO_WATCH_BRASH_POLICY'
PRODUCER_JOURNAL_ENV = 'BRO_WATCH_JOURNAL'
SESSION_WATCH_COMMAND = 'mission watch'
BEAT_MISSES_ALLOWED = 3
RESTART_INTERVAL_SECONDS = 1.0
_QUIET_MARK = b'\x1f'
_CONTINUATION_MARK = b'\x16'
_COMMAND_SUFFIX = '.command'
_LOG_SUFFIX = '.log'
_TIMES_SUFFIX = '.times'
_OFFSET_SUFFIX = '.offset'
_PID_SUFFIX = '.pid'
_JOURNAL_SUFFIX = '.journal'
_JOURNAL_HEAD_SUFFIX = '.journal-head'
_JOURNAL_WAKE_SUFFIX = '.journal-wake'
_WAKE_ON_QUIET_SUFFIX = '.wake-on-quiet'
_BEAT_SUFFIX = '.beat'
_DIAGNOSTICS_SUFFIX = '.diagnostics'
_STALL_REPORTED_SUFFIX = '.beat-reported'
_NOTIFIED_FILENAME = '.notified'
_HANDLER_STACK_FILENAME = '.handlers'
_HANDLER_STATE_DIRNAME = 'handlers'
_LOCK_FILENAME = '.lock'
_OWNER_FILENAME = '.owner'
_TERM_GRACE_SECONDS = 5.0
_COMMAND_TAG_BYTES = 1_024
_READ_CHUNK_BYTES = 65_536
_LAST_LINE_BYTES = 4_096
# one record of a watch's `.times` file: the offset in its log a line starts at,
# and when the line's first byte arrived, in epoch milliseconds
_ARRIVAL = struct.Struct('<QQ')
_LINE_BREAK_ESCAPES = {
  '\n': r'\n',
  '\r': r'\r',
  '\v': r'\v',
  '\f': r'\f',
  '\x1c': r'\x1c',
  '\x1d': r'\x1d',
  '\x1e': r'\x1e',
  '\x85': r'\x85',
  '\u2028': r'\u2028',
  '\u2029': r'\u2029',
}


class WatchError(Exception):
  """A watch cannot be declared, found, or controlled."""


def _visible(text: str) -> str:
  return ''.join(_LINE_BREAK_ESCAPES.get(character, character) for character in text)


def _command_tag(command: str) -> str:
  visible = _visible(command)
  encoded = visible.encode()
  if len(encoded) <= _COMMAND_TAG_BYTES:
    return f'[{visible}] '
  digest = hashlib.sha256(encoded).hexdigest()[:12]
  suffix = f' [...{format_size(len(encoded))}; sha256:{digest}]'
  prefix_bytes = encoded[: _COMMAND_TAG_BYTES - len(suffix.encode())]
  prefix = prefix_bytes.decode(errors='ignore')
  return f'[{prefix}{suffix}] '


def quiet(line: str) -> str:
  """Mark one output line quiet: it never wakes a session on its own and is
  delivered, unmarked, in the first batch a waking line brings."""
  return f'{_QUIET_MARK.decode()}{line}'


def continued(line: str) -> str:
  """Mark one output line a continuation of the line before it: the two are one
  event. A continuation wakes the session exactly when the line it continues
  does, so a line already marked quiet or continued is refused."""
  if line.encode().startswith((_QUIET_MARK, _CONTINUATION_MARK)):
    raise ValueError('a continuation line is marked once, and never quiet')
  return f'{_CONTINUATION_MARK.decode()}{line}'


def _unmarked(data: bytes) -> bytes:
  return data[1:] if data.startswith((_QUIET_MARK, _CONTINUATION_MARK)) else data


def _signal_journal_change(path: Path) -> None:
  try:
    file_descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
  except OSError as error:
    if error.errno in (errno.ENOENT, errno.ENXIO):
      return
    raise
  with os.fdopen(file_descriptor, 'wb', buffering=0) as wake:
    with contextlib.suppress(BrokenPipeError):
      wake.write(b'1')


def _nonblank(command: str) -> str:
  if len(command.strip()) == 0:
    raise WatchError('a watch needs a non-empty command')
  return command


def slug(command: str | list[str]) -> str:
  """Return a readable, collision-resistant file stem for one command."""
  value = shlex.join(command) if isinstance(command, list) else _nonblank(command)
  readable = re.sub(r'[^A-Za-z0-9._-]+', '-', value).strip('-')[:80] or 'watch'
  digest = hashlib.sha256(value.encode()).hexdigest()[:12]
  return f'{readable}-{digest}'


def _process_start_time(process_id: int) -> Optional[str]:
  stat = Path(f'/proc/{process_id}/stat')
  if stat.is_file():
    try:
      fields = stat.read_text().rsplit(')', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
      return None
    if fields[0] == 'Z':
      return None
    return f'linux-ticks:{fields[19]}'
  process = subprocess.run(
    ['ps', '-o', 'state=,lstart=', '-p', str(process_id)],
    check=False,
    capture_output=True,
    text=True,
    start_new_session=True,
  )
  if process.returncode != 0:
    return None
  value = process.stdout.strip()
  if len(value) == 0 or value.split(maxsplit=1)[0].startswith('Z'):
    return None
  return f'ps:{value.split(maxsplit=1)[1]}'


@dataclass(frozen=True)
class ProcessIdentity:
  process_id: int
  start_time: str

  @classmethod
  def current(cls) -> Self:
    process_id = os.getpid()
    start_time = _process_start_time(process_id)
    if start_time is None:
      raise RuntimeError(f'cannot read start time for process {process_id}')
    return cls(process_id, start_time)

  @classmethod
  def read(cls, path: Path) -> Optional[Self]:
    try:
      value = json.loads(path.read_text())
    except FileNotFoundError:
      return None
    if not isinstance(value, dict) or set(value) != {'pid', 'start_time'}:
      raise WatchError(f'{path} carries a malformed producer identity')
    process_id = value['pid']
    start_time = value['start_time']
    if not isinstance(process_id, int) or not isinstance(start_time, str):
      raise WatchError(f'{path} carries a malformed producer identity')
    return cls(process_id, start_time)

  def write(self, path: Path) -> None:
    path.write_text(json.dumps({'pid': self.process_id, 'start_time': self.start_time}))

  def alive(self) -> bool:
    return _process_start_time(self.process_id) == self.start_time


@dataclass(frozen=True)
class Cursor:
  offset: int = 0

  @classmethod
  def read(cls, path: Path) -> Self:
    try:
      value = json.loads(path.read_text())
    except FileNotFoundError:
      return cls()
    if (
      not isinstance(value, dict)
      or set(value) != {'offset'}
      or not isinstance(value['offset'], int)
    ):
      raise WatchError(f'{path} carries a malformed watch offset')
    return cls(value['offset'])

  def write(self, path: Path) -> None:
    staging = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    staging.write_text(json.dumps({'offset': self.offset}))
    os.replace(staging, path)


@dataclass(frozen=True)
class BatchLine:
  """One line of a batch: the command of the watch that produced it, with its
  line breaks escaped, None for a line no watch produced; what the line says;
  whether it wakes the session; when its first byte arrived, in epoch
  seconds; and whether it continues the line before it into one event."""

  command: Optional[str]
  content: str
  wakes: bool
  arrived: float
  continued: bool = False

  @property
  def text(self) -> str:
    """The line as the model reads it, tagged with its command."""
    return self.content if self.command is None else f'{_command_tag(self.command)}{self.content}'


@dataclass(frozen=True)
class Batch:
  """The lines one wake delivers: every complete line up to the take, each
  watch's together."""

  lines: tuple[BatchLine, ...]

  def text(self) -> str:
    """The batch as the model reads it."""
    return '\n'.join(line.text for line in self.lines)

  def by_command(self) -> list[tuple[BatchLine, ...]]:
    """The lines grouped by the watch that produced them, in batch order."""
    return [
      tuple(group) for _, group in itertools.groupby(self.lines, key=lambda line: line.command)
    ]


@dataclass(frozen=True)
class BeatSnapshot:
  """One read of a producer's beat: its text identifies the beat, and `deadline`
  is the epoch time after which it counts as stalled."""

  text: str
  deadline: float


@dataclass(frozen=True)
class Watch:
  command: str
  directory: Path
  slug: str

  @property
  def command_file(self) -> Path:
    return self.directory / f'{self.slug}{_COMMAND_SUFFIX}'

  @property
  def log(self) -> Path:
    return self.directory / f'{self.slug}{_LOG_SUFFIX}'

  @property
  def times(self) -> Path:
    return self.directory / f'{self.slug}{_TIMES_SUFFIX}'

  @property
  def offset_file(self) -> Path:
    return self.directory / f'{self.slug}{_OFFSET_SUFFIX}'

  @property
  def pid_file(self) -> Path:
    return self.directory / f'{self.slug}{_PID_SUFFIX}'

  @property
  def journal_file(self) -> Path:
    """The FIFO its command publishes journal heads through to its producer."""
    return self.directory / f'{self.slug}{_JOURNAL_SUFFIX}'

  @property
  def journal_head_file(self) -> Path:
    return self.directory / f'{self.slug}{_JOURNAL_HEAD_SUFFIX}'

  @property
  def journal_wake_file(self) -> Path:
    return self.directory / f'{self.slug}{_JOURNAL_WAKE_SUFFIX}'

  @property
  def wake_on_quiet_file(self) -> Path:
    return self.directory / f'{self.slug}{_WAKE_ON_QUIET_SUFFIX}'

  @property
  def beat_file(self) -> Path:
    return self.directory / f'{self.slug}{_BEAT_SUFFIX}'

  @property
  def diagnostics_file(self) -> Path:
    return self.directory / f'{self.slug}{_DIAGNOSTICS_SUFFIX}'

  @property
  def stall_reported_file(self) -> Path:
    return self.directory / f'{self.slug}{_STALL_REPORTED_SUFFIX}'

  def wakes_on_quiet(self) -> bool:
    return self.wake_on_quiet_file.exists()

  def mark_stall_reported(self, snapshot: 'BeatSnapshot') -> None:
    """Record that the stall of the beat `snapshot` observed has been reported."""
    self.stall_reported_file.write_text(snapshot.text)

  def stall_unreported_deadline(self) -> Optional[float]:
    """The deadline of the producer's current beat while its stall is unreported."""
    snapshot = self.beat_snapshot()
    if snapshot is None:
      return None
    try:
      reported = self.stall_reported_file.read_text()
    except FileNotFoundError:
      return snapshot.deadline
    return None if reported == snapshot.text else snapshot.deadline

  def beat_snapshot(self) -> Optional['BeatSnapshot']:
    """The producer's current beat as one read, or None for a producer that never beat."""
    try:
      raw = self.beat_file.read_text()
    except FileNotFoundError:
      return None
    fields = raw.split()
    try:
      beaten_at, promise = float(fields[0]), float(fields[1])
    except (IndexError, ValueError):
      raise WatchError(f'{self.beat_file} carries a malformed beat') from None
    if len(fields) != 2 or promise <= 0:
      raise WatchError(f'{self.beat_file} carries a malformed beat')
    return BeatSnapshot(raw, beaten_at + BEAT_MISSES_ALLOWED * promise)

  def beat_deadline(self) -> Optional[float]:
    snapshot = self.beat_snapshot()
    return None if snapshot is None else snapshot.deadline

  def beat_stalled(self, now: float) -> bool:
    """Whether the producer has beaten and then gone `BEAT_MISSES_ALLOWED`
    promises without another."""
    deadline = self.beat_deadline()
    return deadline is not None and now > deadline

  def producer_identity(self) -> Optional[ProcessIdentity]:
    return ProcessIdentity.read(self.pid_file)

  def producer_alive(self) -> bool:
    identity = self.producer_identity()
    return identity is not None and identity.alive()

  def saved_offset(self) -> int:
    return Cursor.read(self.offset_file).offset

  def journal_head(self) -> Optional[int]:
    try:
      raw = self.journal_head_file.read_text()
    except FileNotFoundError:
      return None
    try:
      value = int(raw)
    except ValueError:
      raise WatchError(f'{self.journal_head_file} carries a malformed journal head') from None
    if value < 0 or raw != f'{value}\n':
      raise WatchError(f'{self.journal_head_file} carries a malformed journal head')
    return value

  def signal_journal_change(self) -> None:
    _signal_journal_change(self.journal_wake_file)

  def publish_journal_head(self, head: int) -> None:
    """Publish the journal head the watch's log has caught up with."""
    staging = self.journal_head_file.with_name(f'{self.journal_head_file.name}.{os.getpid()}.tmp')
    staging.write_text(f'{head}\n')
    os.replace(staging, self.journal_head_file)
    self.signal_journal_change()

  def last_complete_line(self) -> Optional[str]:
    """Return the bounded final complete line, or None when it is absent or wider."""
    try:
      with self.log.open('rb') as log_file:
        log_file.seek(0, os.SEEK_END)
        end = log_file.tell()
        start = max(0, end - _LAST_LINE_BYTES - 1)
        log_file.seek(start)
        data = log_file.read()
    except FileNotFoundError:
      return None
    if not data.endswith(b'\n'):
      data, separator, _partial = data.rpartition(b'\n')
      if len(separator) == 0:
        return None
    else:
      data = data[:-1]
    _previous, separator, line = data.rpartition(b'\n')
    if start > 0 and len(separator) == 0:
      return None
    return _unmarked(line).decode(errors='replace')

  def arrivals(self, starts: list[int]) -> list[float]:
    """When the log lines starting at `starts`, ascending, began to arrive, in epoch seconds."""
    try:
      with self.times.open('rb') as records:
        low, high = 0, records.seek(0, os.SEEK_END) // _ARRIVAL.size
        while low < high:
          middle = (low + high) // 2
          records.seek(middle * _ARRIVAL.size)
          (start, _milliseconds) = _ARRIVAL.unpack(records.read(_ARRIVAL.size))
          if start < starts[0]:
            low = middle + 1
          else:
            high = middle
        records.seek(low * _ARRIVAL.size)
        data = records.read(len(starts) * _ARRIVAL.size)
    except FileNotFoundError:
      data = b''
    arrived = []
    for index, start in enumerate(starts):
      record = data[index * _ARRIVAL.size : (index + 1) * _ARRIVAL.size]
      if len(record) < _ARRIVAL.size or _ARRIVAL.unpack(record)[0] != start:
        raise WatchError(f'`{self.command}` log has no arrival time for its line at {start}')
      arrived.append(_ARRIVAL.unpack(record)[1] / 1000)
    return arrived

  def clear_producer(self) -> None:
    """Remove what belongs to one producer process, leaving the log and its delivery state."""
    for path in (
      self.pid_file,
      self.journal_file,
      self.journal_wake_file,
      self.beat_file,
      self.diagnostics_file,
      self.stall_reported_file,
    ):
      path.unlink(missing_ok=True)

  def clear(self) -> None:
    self.clear_producer()
    for path in (
      self.command_file,
      self.log,
      self.times,
      self.offset_file,
      self.journal_head_file,
      self.wake_on_quiet_file,
    ):
      path.unlink(missing_ok=True)


class LineLog:
  """A producer's writer of its watch's log: what the command prints, each line's
  arrival recorded in the watch's `.times` before its first byte reaches the log."""

  def __init__(self, log: BinaryIO, records: BinaryIO) -> None:
    self._log = log
    self._records = records
    self._offset = log.seek(0, os.SEEK_END)
    self._at_line_start = self._offset == 0
    if not self._at_line_start:
      log.seek(self._offset - 1)
      self._at_line_start = log.read(1) == b'\n'

  @classmethod
  @contextlib.contextmanager
  def open(cls, watch: Watch) -> Generator[Self]:
    with (
      watch.log.open('a+b', buffering=0) as log,
      watch.times.open('ab', buffering=0) as records,
    ):
      yield cls(log, records)

  def write(self, data: bytes) -> None:
    position = 0
    while position < len(data):
      if self._at_line_start:
        self._records.write(_ARRIVAL.pack(self._offset, time.time_ns() // 1_000_000))
        self._at_line_start = False
      newline = data.find(b'\n', position)
      end = len(data) if newline < 0 else newline + 1
      piece = memoryview(data)[position:end]
      while len(piece) > 0:
        piece = piece[self._log.write(piece) :]
      self._offset += end - position
      self._at_line_start = newline >= 0
      position = end

  def end_line(self) -> None:
    """Close the line the command left without its line break, if it did."""
    if not self._at_line_start:
      self.write(b'\n')


class Store:
  """The declarations, logs, and one committed reader cursor for a session."""

  def __init__(self, directory: Path, owner_path: Path):
    self.directory = directory
    self.owner_path = owner_path

  @classmethod
  def at(cls, directory: Path) -> Self:
    """the store at `directory`, its owner handle where its owner keeps it."""
    return cls(directory, directory / _OWNER_FILENAME)

  @contextlib.contextmanager
  def _locked(self) -> Generator[None]:
    self.directory.mkdir(parents=True, exist_ok=True)
    with (self.directory / _LOCK_FILENAME).open('a') as lock_file:
      fcntl.flock(lock_file, fcntl.LOCK_EX)
      yield

  def _watch(self, command: str) -> Watch:
    return Watch(_nonblank(command), self.directory, slug(command))

  def _declared_locked(self) -> list[Watch]:
    if not self.directory.is_dir():
      return []
    result = []
    for command_file in sorted(self.directory.glob(f'*{_COMMAND_SUFFIX}')):
      stem = command_file.name[: -len(_COMMAND_SUFFIX)]
      result.append(Watch(command_file.read_text(), self.directory, stem))
    return result

  def declared(self) -> list[Watch]:
    with self._locked():
      return self._declared_locked()

  def has_waking_lines(self) -> bool:
    """Whether any declared watch has a complete line past its committed cursor
    that wakes the session."""
    with self._locked():
      return self._has_waking_line_locked(self._declared_locked())

  def set_wake_on_quiet(self, command: str, wake: bool) -> None:
    """Set whether the watch's quiet lines wake the session like any other line."""
    watch = self._watch(command)
    with self._locked():
      if not watch.command_file.exists():
        raise WatchError(f'no watch runs `{watch.command}` in this session')
      if wake:
        watch.wake_on_quiet_file.touch()
      else:
        watch.wake_on_quiet_file.unlink(missing_ok=True)

  def wakes_on_quiet(self, command: str) -> bool:
    watch = self._watch(command)
    with self._locked():
      if not watch.command_file.exists():
        raise WatchError(f'no watch runs `{watch.command}` in this session')
      return watch.wakes_on_quiet()

  def _handler_stack_locked(self) -> tuple[str, ...]:
    path = self.directory / _HANDLER_STACK_FILENAME
    try:
      raw = path.read_text()
    except FileNotFoundError:
      return ()
    names = tuple(raw.splitlines())
    if raw != ''.join(f'{name}\n' for name in names) or any(
      re.fullmatch(r'\S+', name) is None for name in names
    ):
      raise WatchError(f'{path} carries a malformed handler stack')
    return names

  def handler_stack(self) -> tuple[str, ...]:
    """The session watch's handlers above its default rendering, top first."""
    with self._locked():
      return self._handler_stack_locked()

  def change_handler_stack(
    self, change: Callable[[tuple[str, ...]], tuple[str, ...]]
  ) -> tuple[str, ...]:
    """Replace the handler stack with `change` of it, as one step under the store's lock."""
    with self._locked():
      changed = change(self._handler_stack_locked())
      path = self.directory / _HANDLER_STACK_FILENAME
      staging = path.with_name(f'{path.name}.{os.getpid()}.tmp')
      staging.write_text(''.join(f'{name}\n' for name in changed))
      os.replace(staging, path)
      return changed

  def handler_state_root(self) -> Path:
    """Where the stacked handlers keep their state, one directory each."""
    return self.directory / _HANDLER_STATE_DIRNAME

  def next_beat_deadline(self) -> Optional[float]:
    """The earliest epoch time a live beating producer stalls at, over those whose
    stall is not yet reported, or None."""
    deadlines = [
      deadline
      for watch in self.declared()
      if watch.producer_alive() and (deadline := watch.stall_unreported_deadline()) is not None
    ]
    return min(deadlines) if len(deadlines) > 0 else None

  def mark_stall_reported(self, command: str, snapshot: BeatSnapshot) -> None:
    self._watch(command).mark_stall_reported(snapshot)

  def mark_notified(self, live_set: frozenset[str]) -> bool:
    """Record a live set and return whether this is its first notice."""
    encoded = json.dumps(sorted(live_set), ensure_ascii=False, separators=(',', ':')).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    path = self.directory / _NOTIFIED_FILENAME
    with self._locked():
      try:
        entries = path.read_text().splitlines()
      except FileNotFoundError:
        entries = []
      if any(re.fullmatch(r'[0-9a-f]{64}', entry) is None for entry in entries):
        raise WatchError(f'{path} carries malformed notice memory')
      seen = set(entries)
      if digest in seen:
        return False
      with path.open('a') as notified:
        notified.write(f'{digest}\n')
      return True

  def wait_for_journal_head(self, command: str, target: int) -> bool:
    """Block for a producer to publish `target`, or return false when it ends first."""
    if not isinstance(target, int) or isinstance(target, bool) or target < 0:
      raise ValueError('journal target must be a non-negative integer')
    watch = self._watch(command)
    while True:
      published = watch.journal_head()
      if published is not None and published >= target:
        return True
      identity = watch.producer_identity()
      if identity is None or not identity.alive() or watch.beat_stalled(time.time()):
        return False
      try:
        wake_fd = os.open(watch.journal_wake_file, os.O_RDWR | os.O_NONBLOCK)
      except FileNotFoundError:
        raise WatchError(f'`{watch.command}` has no journal wake handle') from None
      with contextlib.ExitStack() as cleanup:
        cleanup.callback(os.close, wake_fd)
        published = watch.journal_head()
        if published is not None and published >= target:
          return True
        if not identity.alive():
          return False
        beat_deadline = watch.beat_deadline()
        timeout = None if beat_deadline is None else max(0.0, beat_deadline - time.time())
        pidfd_open = getattr(os, 'pidfd_open', None)
        if pidfd_open is None:
          ready, _, _ = select.select([wake_fd], [], [], timeout)
        else:
          try:
            process_fd = pidfd_open(identity.process_id)
          except ProcessLookupError:
            continue
          cleanup.callback(os.close, process_fd)
          ready, _, _ = select.select([wake_fd, process_fd], [], [], timeout)
        if wake_fd in ready:
          os.read(wake_fd, 1)

  def start(
    self,
    command: str,
    policy: Optional[Path] = None,
    *,
    wake_on_quiet: bool = False,
  ) -> Watch:
    """start `command` as a producer: in brash under `policy`, or in bash where
    there is none."""
    watch = self._watch(command)
    with self._locked():
      return self._start_locked(watch, policy, wake_on_quiet, False)

  def restart(self, command: str) -> bool:
    """Start a new producer for the declared watch `command` if its producer is gone;
    False when it is undeclared or running.

    The watch's log, offset, and published journal head stay, so the new producer
    continues the dead one's stream."""
    watch = self._watch(command)
    with self._locked():
      if not watch.command_file.exists() or watch.producer_alive():
        return False
      self._start_locked(watch, None, False, True)
      return True

  def _start_locked(
    self, watch: Watch, policy: Optional[Path], wake_on_quiet: bool, resume: bool
  ) -> Watch:
    if watch.producer_alive():
      raise WatchError(f'`{watch.command}` already runs in this session')
    if resume:
      watch.clear_producer()
    else:
      watch.clear()
      watch.command_file.write_text(watch.command)
      if wake_on_quiet:
        watch.wake_on_quiet_file.touch()
    os.mkfifo(watch.journal_file)
    os.mkfifo(watch.journal_wake_file)
    ready_read_fd, ready_write_fd = os.pipe()
    environment = {
      **os.environ,
      PRODUCER_ENV: '1',
      PRODUCER_READY_FD_ENV: str(ready_write_fd),
      PRODUCER_OWNER_PATH_ENV: str(self.owner_path),
      PRODUCER_DIRECTORY_ENV: str(self.directory),
      PRODUCER_SLUG_ENV: watch.slug,
      PRODUCER_COMMAND_ENV: watch.command,
      PRODUCER_JOURNAL_ENV: str(watch.journal_file),
    }
    if policy is None:
      environment.pop(PRODUCER_POLICY_ENV, None)
    else:
      environment[PRODUCER_POLICY_ENV] = str(policy)
    process: Optional[subprocess.Popen] = None
    try:
      with (
        os.fdopen(ready_read_fd, 'rb') as ready,
        os.fdopen(ready_write_fd, 'wb') as ready_writer,
      ):
        process = subprocess.Popen(
          spawn.module_argv('bro.watch_run'),
          env=overlay(environment),
          pass_fds=(ready_write_fd,),
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          start_new_session=True,
        )
        ready_writer.close()
        started = ready.read(1)
    except OSError as error:
      if process is not None:
        process.send_signal(job_supervisor.KILL_SIGNAL)
        process.wait()
      self._discard_failed_start(watch, resume)
      raise WatchError(f'cannot start `{watch.command}`: {error}') from error
    assert process is not None
    if started != b'1':
      process.wait()
      self._discard_failed_start(watch, resume)
      raise WatchError(f'watch producer failed to start `{watch.command}`')
    threading.Thread(target=process.wait, daemon=True).start()
    return watch

  @staticmethod
  def _discard_failed_start(watch: Watch, resume: bool) -> None:
    if resume:
      watch.clear_producer()
    else:
      watch.clear()

  @contextlib.contextmanager
  def kept_alive(self, command: str) -> Generator[None]:
    """Restart `command`'s producer from its retained stream whenever it is gone.

    A restart that fails is logged and tried again at the next interval."""
    stopped = threading.Event()

    def supervise() -> None:
      while not stopped.wait(RESTART_INTERVAL_SECONDS):
        try:
          self.restart(command)
        except WatchError as error:
          log.error('%s', error)

    thread = threading.Thread(target=supervise, daemon=True)
    thread.start()
    try:
      yield
    finally:
      stopped.set()
      thread.join()

  def _terminate(self, watch: Watch) -> None:
    identity = watch.producer_identity()
    if identity is None or not identity.alive():
      return
    pidfd_open = getattr(os, 'pidfd_open', None)
    if pidfd_open is None:
      self._terminate_without_pidfd(identity)
      return
    try:
      process_fd = pidfd_open(identity.process_id)
    except ProcessLookupError:
      return
    with os.fdopen(process_fd):
      try:
        signal.pidfd_send_signal(process_fd, signal.SIGTERM)
      except ProcessLookupError:
        return
      if len(select.select([process_fd], [], [], _TERM_GRACE_SECONDS)[0]) == 0:
        with contextlib.suppress(ProcessLookupError):
          signal.pidfd_send_signal(process_fd, job_supervisor.KILL_SIGNAL)
        select.select([process_fd], [], [])

  @staticmethod
  def _terminate_without_pidfd(identity: ProcessIdentity) -> None:
    try:
      os.kill(identity.process_id, signal.SIGTERM)
    except ProcessLookupError:
      return
    deadline = time.monotonic() + _TERM_GRACE_SECONDS
    while identity.alive() and time.monotonic() < deadline:
      time.sleep(0.05)
    if identity.alive():
      with contextlib.suppress(ProcessLookupError):
        os.kill(identity.process_id, job_supervisor.KILL_SIGNAL)
    while identity.alive():
      time.sleep(0.05)

  def stop(self, command: str, *, session: bool = False) -> None:
    watch = self._watch(command)
    if watch.command == SESSION_WATCH_COMMAND and not session:
      raise WatchError('the session watch is owned by the runtime and cannot be stopped')
    with self._locked():
      if not watch.command_file.exists():
        raise WatchError(f'no watch runs `{watch.command}` in this session')
      self._terminate(watch)
      watch.clear()

  def stop_all(self) -> None:
    with self._locked():
      for watch in self._declared_locked():
        self._terminate(watch)

  def reset(self) -> None:
    if self.directory.exists():
      self.stop_all()
      shutil.rmtree(self.directory)
    self.directory.mkdir(parents=True)

  @staticmethod
  def _complete_lines(watch: Watch, offset: int) -> tuple[list[tuple[int, bytes]], int]:
    """The complete log lines from `offset`, each with where it starts, and where they end."""
    try:
      with watch.log.open('rb') as log_file:
        log_file.seek(offset)
        data = log_file.read()
    except FileNotFoundError:
      return [], offset
    lines = []
    start = offset
    for line in data[: data.rfind(b'\n') + 1].split(b'\n')[:-1]:
      lines.append((start, line))
      start += len(line) + 1
    return lines, start

  @classmethod
  def _has_waking_line(cls, watch: Watch, offset: int) -> bool:
    waking_only = not watch.wakes_on_quiet()
    try:
      with watch.log.open('rb') as log_file:
        log_file.seek(offset)
        line_quiet: Optional[bool] = None
        previous_quiet = False
        while True:
          chunk = log_file.read(_READ_CHUNK_BYTES)
          if len(chunk) == 0:
            return False
          position = 0
          while position < len(chunk):
            if line_quiet is None:
              if chunk.startswith(_CONTINUATION_MARK, position):
                line_quiet = previous_quiet
              else:
                line_quiet = chunk.startswith(_QUIET_MARK, position)
            newline = chunk.find(b'\n', position)
            if newline < 0:
              break
            if not (waking_only and line_quiet):
              return True
            previous_quiet = line_quiet
            line_quiet = None
            position = newline + 1
    except FileNotFoundError:
      return False

  @classmethod
  def _has_waking_line_locked(cls, declared: list[Watch]) -> bool:
    return any(
      cls._has_waking_line(watch, Cursor.read(watch.offset_file).offset) for watch in declared
    )

  def take(self) -> Optional[Batch]:
    """Commit and return every complete line up to now, or None while no
    complete line that wakes the session waits."""
    lines: list[BatchLine] = []
    with self._locked():
      declared = self._declared_locked()
      if not self._has_waking_line_locked(declared):
        return None
      for watch in declared:
        found, end = self._complete_lines(watch, Cursor.read(watch.offset_file).offset)
        if len(found) == 0:
          continue
        arrivals = watch.arrivals([start for start, _ in found])
        command = _visible(watch.command)
        wakes = True
        for (_start, data), arrived in zip(found, arrivals, strict=True):
          is_continuation = data.startswith(_CONTINUATION_MARK)
          if not is_continuation:
            wakes = not data.startswith(_QUIET_MARK) or watch.wakes_on_quiet()
          content = _visible(_unmarked(data).decode(errors='replace'))
          lines.append(BatchLine(command, content, wakes, arrived, is_continuation))
        Cursor(end).write(watch.offset_file)
    return Batch(tuple(lines))


class Owner:
  """The liveness handle and teardown scope for every producer in one store."""

  def __init__(
    self,
    store: Store,
    temporary_directory: Optional[tempfile.TemporaryDirectory] = None,
    *,
    publish_environment: bool = True,
  ):
    self.store = store
    self._temporary_directory = temporary_directory
    self._publish_environment = publish_environment
    self._handle: Optional[int] = None
    self._previous_environment: Optional[str] = None

  @classmethod
  def for_session(cls) -> Self:
    state = session_dir()
    if state is None:
      raise WatchError(f'{SESSION_DIR_ENV} is unset: a session watch needs a session state dir')
    return cls(Store.at(state / WATCH_DIRNAME))

  @classmethod
  def temporary(cls, *, publish_environment: bool = True) -> Self:
    temporary_directory = tempfile.TemporaryDirectory(prefix='bro-watches-')
    return cls(
      Store.at(Path(temporary_directory.name) / WATCH_DIRNAME),
      temporary_directory,
      publish_environment=publish_environment,
    )

  def __enter__(self) -> Self:
    self.store.reset()
    os.mkfifo(self.store.owner_path)
    self._handle = os.open(self.store.owner_path, os.O_RDWR | os.O_NONBLOCK)
    if self._publish_environment:
      self._previous_environment = os.environ.get(OWNER_ENV)
      os.environ[OWNER_ENV] = str(self.store.owner_path)
    return self

  def __exit__(self, *_exception_info) -> None:
    with contextlib.ExitStack() as cleanup:
      if self._temporary_directory is not None:
        cleanup.callback(self._temporary_directory.cleanup)
      if self._publish_environment:
        cleanup.callback(self._restore_environment)
      if self._handle is not None:
        handle = self._handle
        self._handle = None
        cleanup.callback(os.close, handle)
      self.store.stop_all()

  def _restore_environment(self) -> None:
    if self._previous_environment is None:
      os.environ.pop(OWNER_ENV, None)
    else:
      os.environ[OWNER_ENV] = self._previous_environment


def session_store() -> Store:
  directory = watch_dir()
  owner_value = os.environ.get(OWNER_ENV)
  if owner_value is None:
    raise WatchError(f'{OWNER_ENV} is unset: the session does not own watch producers')
  return Store(directory, Path(owner_value))


def watch_dir() -> Path:
  state = session_dir()
  if state is None:
    raise WatchError(
      f'{SESSION_DIR_ENV} is unset: a watch keeps its lines in the session state dir'
    )
  return state / WATCH_DIRNAME


def publish_journal_head(head: int) -> None:
  """Publish the ordered journal head after a watched stream emitted through it.

  The head goes to the stream's producer, which publishes it once the output
  written before it is in the watch's log."""
  if not isinstance(head, int) or isinstance(head, bool) or head < 0:
    raise ValueError('journal head must be a non-negative integer')
  raw_path = os.environ.get(PRODUCER_JOURNAL_ENV)
  if raw_path is None:
    return
  journal = os.open(raw_path, os.O_WRONLY | os.O_NONBLOCK)
  with os.fdopen(journal, 'wb', buffering=0) as writer:
    os.set_blocking(journal, True)
    writer.write(f'{head}\n'.encode())


def resumed_journal_head() -> Optional[int]:
  """The journal head the producer's previous run published, or None for a fresh
  producer and outside a producer."""
  directory = os.environ.get(PRODUCER_DIRECTORY_ENV)
  slug_value = os.environ.get(PRODUCER_SLUG_ENV)
  command = os.environ.get(PRODUCER_COMMAND_ENV)
  if (
    os.environ.get(PRODUCER_ENV) != '1'
    or directory is None
    or slug_value is None
    or command is None
  ):
    return None
  return Watch(command, Path(directory), slug_value).journal_head()


def session_watch_store() -> Optional[Store]:
  """The store of the session watch this process produces, or None outside the
  session watch's producer."""
  directory = os.environ.get(PRODUCER_DIRECTORY_ENV)
  owner = os.environ.get(PRODUCER_OWNER_PATH_ENV)
  if (
    os.environ.get(PRODUCER_ENV) != '1'
    or os.environ.get(PRODUCER_COMMAND_ENV) != SESSION_WATCH_COMMAND
    or directory is None
    or owner is None
  ):
    return None
  return Store(Path(directory), Path(owner))


def beat(within_seconds: float) -> None:
  """Promise this watch's store another beat within `within_seconds`.

  Called from a producer's work loop, it does nothing outside a producer."""
  if not within_seconds > 0 or within_seconds == float('inf'):
    raise ValueError('a beat promise must be a finite positive number of seconds')
  directory = os.environ.get(PRODUCER_DIRECTORY_ENV)
  slug_value = os.environ.get(PRODUCER_SLUG_ENV)
  if os.environ.get(PRODUCER_ENV) != '1' or directory is None or slug_value is None:
    return
  target = Path(directory) / f'{slug_value}{_BEAT_SUFFIX}'
  staging = target.with_name(f'{target.name}.{os.getpid()}.tmp')
  staging.write_text(f'{time.time()!r} {within_seconds!r}\n')
  os.replace(staging, target)
  # a journal wait already blocked must see this beat's deadline
  _signal_journal_change(Path(directory) / f'{slug_value}{_JOURNAL_WAKE_SUFFIX}')


def diagnostics_path() -> Optional[Path]:
  """Where a producer's own diagnostics go, so they stay out of the output the
  watch delivers; None outside a producer."""
  directory = os.environ.get(PRODUCER_DIRECTORY_ENV)
  slug_value = os.environ.get(PRODUCER_SLUG_ENV)
  if os.environ.get(PRODUCER_ENV) != '1' or directory is None or slug_value is None:
    return None
  return Path(directory) / f'{slug_value}{_DIAGNOSTICS_SUFFIX}'


def session_watch_admitted() -> bool:
  """Whether this session can receive traffic carried only by its session watch."""

  from bro.broker.environment import BROKER_CHANNEL

  return os.environ.get(BROKER_CHANNEL) is not None
