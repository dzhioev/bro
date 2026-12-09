"""the transcript lines a Claude lifetime takes as restored from trails: those
the session's recording map lists in a restored trail's spans as the lifetime
starts, whatever its recorder later does to the map."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bro.claude.transcripts import parse_line, read_lines_after, record_uuid
from bro.trails.record.recording_map import RecordingMap, Span


def _coalesced(spans: Iterable[Span]) -> tuple[range, ...]:
  """the lines `spans` name, adjacent spans joined."""
  lines: list[range] = []
  for span in spans:
    if span.end is None:
      raise ValueError('a restored trail has an open span')
    if lines and lines[-1].stop == span.start:
      lines[-1] = range(lines[-1].start, span.end)
    else:
      lines.append(range(span.start, span.end))
  return tuple(lines)


@dataclass(frozen=True)
class RestoredLines:
  """the restored lines of each transcript, by transcript id."""

  lines: Mapping[str, tuple[range, ...]]

  @classmethod
  def read(cls, session_directory: Path) -> 'RestoredLines':
    """the restored lines the session's map lists; raises `RecordingMapError`
    naming a map that is not of its shape."""
    records = RecordingMap.load(session_directory).records
    return cls(
      {
        record_id: restored
        for record_id, entries in records.items()
        if (
          restored := _coalesced(
            span for entry in entries if entry.restored for span in entry.spans
          )
        )
      }
    )

  def holds(self, record_id: str, line: int) -> bool:
    return any(line in lines for lines in self.lines.get(record_id, ()))

  def uuids(self, projects_dir: Path) -> frozenset[str]:
    """the record uuids the restored lines carry, read off their transcripts in
    `projects_dir`; raises `ValueError` naming a transcript that no longer holds
    them."""
    uuids: set[str] = set()
    for record_id, restored in self.lines.items():
      path = projects_dir / f'{record_id}.jsonl'
      try:
        transcript, _ = read_lines_after(path, 0)
      except FileNotFoundError:
        raise ValueError(f'restored transcript {path} is gone') from None
      if len(transcript) < restored[-1].stop:
        raise ValueError(
          f'restored transcript {path} holds {len(transcript)} lines, '
          f'short of its restored lines through line {restored[-1].stop - 1}'
        )
      for lines in restored:
        for line in transcript[lines.start : lines.stop]:
          if (uuid := record_uuid(parse_line(line))) is not None:
            uuids.add(uuid)
    return frozenset(uuids)

  def to_wire(self) -> dict[str, list[list[int]]]:
    return {
      record_id: [[lines.start, lines.stop] for lines in restored]
      for record_id, restored in self.lines.items()
    }

  @classmethod
  def from_wire(cls, value: Any) -> 'RestoredLines':
    if not isinstance(value, dict):
      raise ValueError(f'malformed restored lines: {value!r}')
    lines: dict[str, tuple[range, ...]] = {}
    for record_id, restored in value.items():
      if not isinstance(restored, list) or not all(
        isinstance(span, list)
        and len(span) == 2
        and all(type(bound) is int and bound >= 0 for bound in span)
        for span in restored
      ):
        raise ValueError(f'malformed restored lines of {record_id}: {restored!r}')
      lines[record_id] = tuple(range(start, stop) for start, stop in restored)
    return cls(lines)
