"""reading a Claude Code session's transcript files as they grow.

Claude writes a session's main thread to one jsonl *segment* in the projects dir
and the turns of each subagent it starts to a transcript of its own under the
`subagents` folder of the segment's companion dir. Claude appends whole lines, so a reader takes the
complete ones and leaves a line still being written for its next read.
A trail records each line as a row of the `claude` record format.
"""

import contextlib
import json
import threading
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, Optional

import watchfiles

RECORD_FORMAT = 'claude'
RECORD_VERSION = 1


def _not_json(constant: str) -> NoReturn:
  raise ValueError(f'{constant} is no JSON value')


def parse_line(line: str) -> Optional[dict[str, Any]]:
  """the object a transcript line holds as JSON, as Claude Code reads it, or None
  for a line that holds none. A string keeps an escaped lone surrogate."""
  try:
    value = json.loads(line, parse_constant=_not_json)
  except (ValueError, RecursionError):
    return None
  return value if isinstance(value, dict) else None


def record_uuid(record: Optional[dict[str, Any]]) -> Optional[str]:
  """the record uuid a transcript line carries, given the object it holds
  (`parse_line`): its `uuid` member, when that is a string. Claude Code's
  bookkeeping lines carry none."""
  uuid = record.get('uuid') if record is not None else None
  return uuid if isinstance(uuid, str) else None


def written_at(record: dict[str, Any]) -> datetime:
  """when a record carrying a uuid was written, by its `timestamp`: an ISO 8601
  time that names its offset, which orders the records of every transcript of a
  session, a copied record keeping its original's."""
  uuid = record_uuid(record)
  if uuid is None:
    raise ValueError('record carries no uuid')
  timestamp = record.get('timestamp')
  if not isinstance(timestamp, str):
    raise ValueError(f'record {uuid} carries no timestamp')
  try:
    written = datetime.fromisoformat(timestamp)
  except ValueError as error:
    raise ValueError(
      f'record {uuid} has a timestamp {timestamp!r} that is no ISO 8601 time'
    ) from error
  if written.utcoffset() is None:
    raise ValueError(f'record {uuid} has a timestamp {timestamp!r} that names no offset')
  return written


def subagent_transcripts(segment: Path) -> list[Path]:
  """the transcripts of the subagents `segment`'s session started."""
  return sorted((segment.with_suffix('') / 'subagents').rglob('*.jsonl'))


def read_lines_after(path: Path, byte_offset: int) -> tuple[list[str], int]:
  """the complete lines `path` holds past `byte_offset`, and the offset after them."""
  with path.open('rb') as stream:
    stream.seek(byte_offset)
    payload = stream.read()
  complete_size = payload.rfind(b'\n') + 1
  if complete_size == 0:
    return [], byte_offset
  lines = payload[:complete_size].decode('utf-8').split('\n')[:-1]
  return lines, byte_offset + complete_size


class Changes:
  """what a transcript reader waits on between its reads: a write to a transcript
  under the watched dir, or a `notify` from its own process."""

  def __init__(self) -> None:
    self._changed = threading.Event()

  def notify(self) -> None:
    self._changed.set()

  def wait(self, timeout: float) -> bool:
    """block until a change since the last wait, or for `timeout` seconds; True
    when a change ended it. A write the notice reports has already landed, so a
    read after the wait returns sees it."""
    changed = self._changed.wait(timeout)
    self._changed.clear()
    return changed


def _is_transcript(change: watchfiles.Change, path: str) -> bool:
  del change
  return path.endswith('.jsonl')


@contextlib.contextmanager
def watching(projects_dir: Path) -> Generator[Changes]:
  """notify the yielded `Changes` of every write to a transcript under
  `projects_dir` while the block runs, creating the dir for claude when it has
  not yet."""
  projects_dir.mkdir(parents=True, exist_ok=True)
  changes = Changes()
  stop = threading.Event()

  def _watch() -> None:
    for _ in watchfiles.watch(projects_dir, watch_filter=_is_transcript, stop_event=stop):
      changes.notify()

  thread = threading.Thread(target=_watch, name='transcript-watch', daemon=True)
  thread.start()
  try:
    yield changes
  finally:
    stop.set()
    thread.join()
