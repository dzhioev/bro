"""Publication of restored records and their recording map."""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from bro.monitor import workspace_session_dir
from bro.trails.record.recording_map import FILENAME, RecordingMap, TrailEntry


@dataclass(frozen=True)
class RestoredRecord:
  """A path relative to the records directory, with one text string per line."""

  path: Path
  lines: tuple[str, ...]
  entries: tuple[TrailEntry, ...]


def restore_records(records_directory: Path, records: Sequence[RestoredRecord]) -> None:
  """Publish records given oldest first, then create their map under the session lock."""
  session_directory = workspace_session_dir(records_directory)
  recording_map = RecordingMap(session_directory / FILENAME)
  files: list[tuple[Path, Path]] = []
  for record in records:
    if record.path.is_absolute() or not record.path.name or '..' in record.path.parts:
      raise ValueError(f'invalid restored record path {record.path}')
    record_id = record.path.stem
    if record_id in recording_map.records:
      raise ValueError(f'duplicate restored record id {record_id}')
    if not record.entries or not all(entry.restored for entry in record.entries):
      raise ValueError(f'record {record_id} must have only restored trail entries')
    recording_map.records[record_id] = list(record.entries)
    for parent in reversed(record.path.parents):
      (records_directory / parent).mkdir(mode=0o700, exist_ok=True)
    path = records_directory / record.path
    staged = path.with_name(path.name + '.restoring')
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
      for line in record.lines:
        stream.write(line + '\n')
      stream.flush()
      os.fsync(stream.fileno())
    files.append((staged, path))

  # A partial publication must leave an incomplete chain, not a shorter resumable one.
  for staged, path in reversed(files):
    os.link(staged, path)
    staged.unlink()
  session_directory.mkdir(mode=0o700, exist_ok=True)
  recording_map.save(replace_existing=False)
