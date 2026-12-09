import os
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE

import pytest

from bro.monitor import workspace_session_dir
from bro.trails.record import restoring
from bro.trails.record.recording_map import FILENAME, RecordingMap, Span, TrailEntry
from bro.trails.record.restoring import RestoredRecord, restore_records


@pytest.fixture
def records() -> tuple[RestoredRecord, ...]:
  first_trail = 'd60cf60a-1e1a-447d-bece-a903c11c2d97'
  return (
    RestoredRecord(
      Path('session/bro/runs/first.jsonl'),
      ('{"prompt": "Café"}', '{"reply": "Open"}'),
      (TrailEntry(first_trail, (Span(0, 2),), restored=True, ended=True),),
    ),
    RestoredRecord(
      Path('session/bro/runs/second.jsonl'),
      ('{"prompt": "Next"}',),
      (
        TrailEntry(
          '01M7K0AD9Q1SFQWCKM7TH87B5T',
          (Span(0, 1),),
          restored=True,
          ended=True,
          forked_from={'trail_id': first_trail, 'step_id': 1, 'kind': 'resume'},
        ),
      ),
    ),
  )


def _staged(path: Path) -> Path:
  return path.with_name(path.name + '.restoring')


def test_restore_writes_private_records_and_their_map(
  tmp_path: Path, records: tuple[RestoredRecord, ...]
) -> None:
  restore_records(tmp_path, records)

  assert RecordingMap.load(workspace_session_dir(tmp_path)).records == {
    record.path.stem: list(record.entries) for record in records
  }
  assert {path.relative_to(tmp_path) for path in tmp_path.rglob('*') if path.is_file()} == {
    workspace_session_dir(Path()) / FILENAME,
    *(record.path for record in records),
  }
  for record in records:
    path = tmp_path / record.path
    assert path.read_bytes() == ('\n'.join(record.lines) + '\n').encode()
    assert S_IMODE(path.stat().st_mode) == 0o600
  assert S_IMODE((workspace_session_dir(tmp_path) / FILENAME).stat().st_mode) == 0o600
  assert S_IMODE((workspace_session_dir(tmp_path) / 'bro').stat().st_mode) == 0o700
  assert S_IMODE((workspace_session_dir(tmp_path) / 'bro/runs').stat().st_mode) == 0o700


def test_restoring_a_claude_transcript_creates_its_map_in_the_session_directory(
  tmp_path: Path, records: tuple[RestoredRecord, ...]
) -> None:
  transcript = replace(records[0], path=Path('claude/projects/project/transcript.jsonl'))
  session_directory = workspace_session_dir(tmp_path)

  restore_records(tmp_path, (transcript,))

  assert (tmp_path / transcript.path).is_file()
  assert RecordingMap.load(session_directory).records == {
    transcript.path.stem: list(transcript.entries)
  }
  assert S_IMODE(session_directory.stat().st_mode) == 0o700


def test_restore_publishes_the_newest_file_first_and_the_map_last(
  tmp_path: Path, records: tuple[RestoredRecord, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
  older, newer = (tmp_path / record.path for record in records)
  link = os.link

  def fail_on_older(source: Path, destination: Path) -> None:
    if destination == newer:
      assert _staged(older).is_file()
    if destination == older:
      raise OSError('publication interrupted')
    link(source, destination)

  monkeypatch.setattr(restoring.os, 'link', fail_on_older)
  with pytest.raises(OSError, match='publication interrupted'):
    restore_records(tmp_path, records)

  assert not older.exists()
  assert _staged(older).read_text(encoding='utf-8').splitlines() == list(records[0].lines)
  assert newer.read_text(encoding='utf-8').splitlines() == list(records[1].lines)
  assert not _staged(newer).exists()
  assert not (workspace_session_dir(tmp_path) / FILENAME).exists()


@pytest.mark.parametrize('collision', ['record', 'staged record', 'map'])
def test_restore_never_replaces_an_existing_file(
  tmp_path: Path, records: tuple[RestoredRecord, ...], collision: str
) -> None:
  (record,) = records[:1]
  path = tmp_path / record.path
  existing = {
    'record': path,
    'staged record': _staged(path),
    'map': workspace_session_dir(tmp_path) / FILENAME,
  }[collision]
  existing.parent.mkdir(parents=True, exist_ok=True)
  existing.write_text('do not replace', encoding='utf-8')

  with pytest.raises(FileExistsError):
    restore_records(tmp_path, (record,))

  assert existing.read_text(encoding='utf-8') == 'do not replace'
