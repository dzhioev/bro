"""a Claude session's cumulative usage, kept current in its usage file.

The runner names the file to claude through `BRO_USAGE_FILE` (`bro.llm.usage`).
The publisher follows the newest segment the session wrote since it started,
plus the transcripts of the subagents that segment spawned, reading on every
transcript write, and replaces the file whenever the totals grow. Claude writes
one record per content block of a response, each repeating the response's
usage, so a response is billed once by the transcript projector.
A restored line, and a copy of one that `/branch` wrote keeping its uuid, holds
another session's usage and is not counted.
"""

import contextlib
import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from bro.base import log
from bro.claude.claude_config import latest_jsonl, transcript_clock_now
from bro.claude.restored_lines import RestoredLines
from bro.claude.transcripts import (
  parse_line,
  read_lines_after,
  record_uuid,
  subagent_transcripts,
  watching,
)
from bro.claude_trails.projector import CLAUDE_PROJECTOR
from bro.llm.usage import (
  Counts,
  Usage,
  add,
  from_wire_counts,
  holding_publisher_lock,
  write_usage_failure,
  write_usage_file,
  write_usage_pending,
  zero,
)
from bro.trails.model import Fold
from bro.trails.projectors import empty_fold

# a read without a write to wake it, for one the watch missed
_IDLE_READ_SECONDS = 3.0


@dataclass
class _TranscriptUsage:
  offset: int = 0
  step: int = 0
  fold: Fold = field(default_factory=empty_fold)


class SessionUsage:
  """the billed usage of a session's transcripts, read as they grow."""

  def __init__(self, projects_dir: Path, *, started_after: float, restored: RestoredLines) -> None:
    self._projects_dir = projects_dir
    self._started_after = started_after
    self._restored = restored
    self._restored_uuids: Optional[frozenset[str]] = None
    self._segment: Optional[Path] = None
    self._transcripts: dict[Path, _TranscriptUsage] = {}
    self._version: Optional[str] = None

  def refresh(self) -> Optional[Usage]:
    """the session's cumulative usage once what its transcripts grew by is read;
    None before the session has billed any. Raises `ValueError` where a
    transcript no longer holds the restored lines it was written with, whose
    copies could then not be told."""
    if self._restored_uuids is None:
      self._restored_uuids = self._restored.uuids(self._projects_dir)
    restored_uuids = self._restored_uuids
    segment = latest_jsonl(self._projects_dir)
    if segment is None or segment.stat().st_mtime < self._started_after:
      return None
    if segment != self._segment:
      self._start_segment(segment)
    for path in [segment, *subagent_transcripts(segment)]:
      transcript = self._transcripts.setdefault(path, _TranscriptUsage())
      lines, transcript.offset = read_lines_after(path, transcript.offset)
      for line in lines:
        record = parse_line(line)
        if not self._is_restored(path, transcript.step, record, restored_uuids):
          transcript.fold, _ = CLAUDE_PROJECTOR.fold(transcript.fold, transcript.step, line)
          version = record.get('version') if record is not None else None
          if isinstance(version, str):
            self._version = version
        transcript.step += 1
    per_model: dict[str, Counts] = {}
    for transcript in self._transcripts.values():
      for model, raw in transcript.fold['usage'].items():
        per_model[model] = add(per_model.get(model, zero()), from_wire_counts('messages', raw))
    if not per_model:
      return None
    if self._version is None:
      raise ValueError(f'{segment} bills usage but names no Claude Code version')
    return Usage(agent=f'Claude Code {self._version}', per_model=per_model)

  def _is_restored(
    self, path: Path, step: int, record: Optional[dict], restored_uuids: frozenset[str]
  ) -> bool:
    if self._restored.holds(path.stem, step):
      return True
    uuid = record_uuid(record)
    return uuid is not None and uuid in restored_uuids

  def _start_segment(self, segment: Path) -> None:
    self._segment = segment
    self._transcripts.clear()
    self._version = None


@contextlib.contextmanager
def publishing_usage(projects_dir: Path, target: Path, restored: RestoredLines) -> Generator[None]:
  """keep `target` holding the cumulative usage of the session claude records in
  `projects_dir`, `restored` being the lines the session takes as restored,
  while the block runs, reading the transcripts once more as it
  ends; it holds a pending record from before the block starts. A failure to
  read or publish releases the publisher lock the records name and replaces
  `target` with the failure, and one that cannot be recorded there raises as the
  block ends."""
  target.parent.mkdir(parents=True, exist_ok=True)
  session = SessionUsage(
    projects_dir, started_after=transcript_clock_now(projects_dir), restored=restored
  )
  stop = threading.Event()
  with (
    watching(projects_dir) as changes,
    ThreadPoolExecutor(max_workers=1, thread_name_prefix='usage-publisher') as executor,
  ):

    def _publish(lock: Path) -> None:
      published: Optional[Usage] = None
      while True:
        stopping = stop.is_set()
        current = session.refresh()
        if current is not None and current != published:
          write_usage_file(target, current, lock=lock)
          published = current
        if stopping:
          return
        changes.wait(_IDLE_READ_SECONDS)

    with contextlib.ExitStack() as setup:
      lock = setup.enter_context(holding_publisher_lock(target))
      write_usage_pending(target, lock)
      # the worker releases the lock when it stops publishing
      held = setup.pop_all()

    def _publish_or_record_failure() -> None:
      try:
        with held:
          _publish(lock)
      except Exception as error:
        log.exception('publishing the session usage failed')
        write_usage_failure(target, f'{type(error).__name__}: {error}')

    publishing = executor.submit(_publish_or_record_failure)
    try:
      yield
    finally:
      stop.set()
      changes.notify()
    publishing.result()
