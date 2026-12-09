"""Live probes of the pinned Claude Code resuming a transcript a trail resume
wrote (`restoring.py`): the rows of a chain of trails, one record per line,
under a new session id, in a config dir and a working directory the recorded
sessions never ran in. Claude Code has to resume it with the whole history the
rows hold and append to it in place, and where the recorded session rewound,
continue on the branch of its last line. The session's `SessionStart` hook,
told the lines the map lists as restored, has to open such a resume with the
trail resume's notice."""

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from bro.claude.claude_argv import session_start_hooks
from bro.claude.harness import CLAUDE
from bro.claude.live_claude_test_helper import (
  REQUIRES_CLAUDE_CREDENTIAL,
  claude_config,
  claude_environment,
  print_turn,
  replied,
  session_transcripts,
  terminal,
  transcript_records,
  wait_until,
)
from bro.claude.restored_lines import RestoredLines
from bro.claude.restoring_test_helper import history_trail
from bro.claude.transcripts import parse_line, record_uuid
from bro.monitor import SESSION_DIR_ENV, workspace_session_dir
from bro.trails.history import History
from bro.trails.record.restoring import restore_records
from bro.workspace.launch_facts import trail_resume_notice
from bro.workspace.launch_facts_test_helper import FACTS
from ride.workspace.metadata import Isolation, WorkspaceMetadata
from ride.workspace.model import UnboxedWorkspace

pytestmark = REQUIRES_CLAUDE_CREDENTIAL

_FIRST, _SECOND, _THIRD = 'PELICAN', 'MARMOT', 'QUOKKA'
_UP, _ENTER, _CLEAR_INPUT = b'\x1b[A', b'\r', b'\x15'
_RECORDS = 'workspace'


def _lines(path: Path) -> list[str]:
  return path.read_text().splitlines()


def _recorded(tmp_path: Path) -> tuple[Path, Path]:
  """the working directory and the Claude config dir of the recorded session."""
  directory = tmp_path / 'recorded'
  directory.mkdir()
  return directory, claude_config(directory / 'config', directory)


def _restored(tmp_path: Path, history: History) -> tuple[Path, Path, Path]:
  """the history restored into a workspace of its own whose tree is another
  directory: that tree, the workspace's Claude config dir, and the transcript."""
  tree = (tmp_path / 'elsewhere').resolve()
  tree.mkdir()
  workspace = UnboxedWorkspace(
    'restore-probe', WorkspaceMetadata(Isolation.UNBOXED, tree=str(tree))
  )
  [record] = CLAUDE.restored_records(workspace, history)
  records = tmp_path / _RECORDS
  restore_records(records, (record,))
  return tree, claude_config(records / 'claude', tree), records / record.path


def _continued(transcript: Path, restored: list[str]) -> list[dict]:
  """the records a resume appended to a restored transcript, which it keeps."""
  lines = _lines(transcript)
  assert lines[: len(restored)] == restored
  return [json.loads(line) for line in lines[len(restored) :]]


@pytest.mark.parametrize('mode', ['print', 'tui'])
def test_a_transcript_written_from_rows_resumes_with_its_history(
  tmp_path: Path, claude: Path, mode: str
) -> None:
  directory, config = _recorded(tmp_path)
  prompt = f'The secret word is {_FIRST}. Reply with the single word OK.'
  print_turn(claude, config, directory, prompt)
  [recorded] = session_transcripts(config / 'projects')
  tree, config, transcript = _restored(tmp_path, (history_trail('recorded', *_lines(recorded)),))
  restored = _lines(transcript)

  prompt = 'Reply with the secret word alone.'
  if mode == 'print':
    print_turn(claude, config, tree, prompt, '--resume', transcript.stem)
  else:
    argv = [str(claude), '--model', 'haiku', '--resume', transcript.stem, prompt]
    with terminal(argv, claude_environment(config), tree):
      wait_until(
        lambda: replied(transcript_records(transcript)[len(restored) :], _FIRST),
        'no reply naming the word',
      )

  assert session_transcripts(config / 'projects') == [transcript]
  continued = _continued(transcript, restored)
  assert replied(continued, _FIRST)
  assert {record['sessionId'] for record in continued if 'sessionId' in record} == {transcript.stem}


def test_a_resume_of_a_restored_transcript_opens_with_the_trail_resumes_notice(
  tmp_path: Path, claude: Path
) -> None:
  directory, config = _recorded(tmp_path)
  print_turn(claude, config, directory, 'Reply with the single word ONE.')
  [recorded] = session_transcripts(config / 'projects')
  tree, config, transcript = _restored(tmp_path, (history_trail('recorded', *_lines(recorded)),))
  restored = _lines(transcript)
  session = workspace_session_dir(tmp_path / _RECORDS)
  hooks = session_start_hooks(0, FACTS, RestoredLines.read(session))
  arguments = ('--settings', json.dumps({'hooks': hooks}), '--resume', transcript.stem)
  with mock.patch.dict(os.environ, {SESSION_DIR_ENV: str(session)}):
    print_turn(claude, config, tree, 'Reply with the single word TWO.', *arguments)

  continued = _continued(transcript, restored)
  [context] = [
    record['attachment']['content']
    for record in continued
    if record.get('type') == 'attachment'
    and record['attachment']['type'] == 'hook_additional_context'
  ]
  assert context == [trail_resume_notice()]
  assert replied(continued, 'TWO')


def _branched(origin: Path, branch: Path) -> History:
  """the chain the recorder makes of a transcript and a `/branch` copy of it:
  the origin through the original of the last copied line, then the copy's head
  and its own lines, with a `branch` edge."""
  origin_lines, branch_lines = _lines(origin), _lines(branch)
  origin_line_by_uuid = {
    uuid: line
    for line, uuid in enumerate(record_uuid(parse_line(line)) for line in origin_lines)
    if uuid is not None
  }
  uuids = [record_uuid(parse_line(line)) for line in branch_lines]
  first = next(line for line, uuid in enumerate(uuids) if uuid is not None)
  own = next(
    line for line, uuid in enumerate(uuids) if uuid is not None and uuid not in origin_line_by_uuid
  )
  last_copied = max(line for line in range(first, own) if uuids[line] in origin_line_by_uuid)
  last_copied_uuid = uuids[last_copied]
  assert last_copied_uuid is not None
  bound = origin_line_by_uuid[last_copied_uuid]
  return (
    history_trail('origin', *origin_lines[: bound + 1]),
    history_trail(
      'branch',
      *branch_lines[:first],
      *branch_lines[last_copied + 1 :],
      edge={'trail_id': 'origin', 'step': bound, 'kind': 'branch'},
    ),
  )


def test_a_chain_holding_a_branch_resumes_with_the_whole_history(
  tmp_path: Path, claude: Path
) -> None:
  directory, config = _recorded(tmp_path)
  projects = config / 'projects'
  prompt = f'The first secret word is {_FIRST}. Reply with the single word ONE.'
  argv = [str(claude), '--model', 'haiku', prompt]
  with terminal(argv, claude_environment(config), directory) as tui:
    wait_until(lambda: len(session_transcripts(projects)) == 1, 'no transcript')
    [origin] = session_transcripts(projects)
    wait_until(lambda: replied(transcript_records(origin), 'ONE'), 'no reply to the first prompt')
    tui.type_line('/branch')
    wait_until(lambda: len(session_transcripts(projects)) == 2, 'no transcript after /branch')
    [branch] = [path for path in session_transcripts(projects) if path != origin]
    tui.type_line(f'The second secret word is {_SECOND}. Reply with the single word TWO.')
    wait_until(lambda: replied(transcript_records(branch), 'TWO'), 'no reply in the branch')

  tree, config, transcript = _restored(tmp_path, _branched(origin, branch))
  restored = _lines(transcript)
  prompt = (
    'Reply with the first and the second secret word, separated by a space, and nothing else.'
  )
  print_turn(claude, config, tree, prompt, '--resume', transcript.stem)

  continued = _continued(transcript, restored)
  assert replied(continued, _FIRST)
  assert replied(continued, _SECOND)


def test_a_rewound_transcript_resumes_on_the_branch_of_its_last_line(
  tmp_path: Path, claude: Path
) -> None:
  directory, config = _recorded(tmp_path)
  projects = config / 'projects'
  prompt = f'The secret word is {_FIRST}. Reply with the single word ONE.'
  argv = [str(claude), '--model', 'haiku', prompt]
  with terminal(argv, claude_environment(config), directory) as tui:
    wait_until(lambda: len(session_transcripts(projects)) == 1, 'no transcript')
    [recorded] = session_transcripts(projects)
    wait_until(lambda: replied(transcript_records(recorded), 'ONE'), 'no reply to the first prompt')
    abandoned = f'The secret word is now {_SECOND}. Reply with the single word TWO.'
    tui.type_line(abandoned)
    wait_until(lambda: replied(transcript_records(recorded), 'TWO'), 'no reply to the second')
    tui.type_line('/rewind')
    tui.await_drawn('Enter to continue')
    tui.press(_UP, drawn=abandoned)
    tui.press(_ENTER, drawn='Restore conversation')
    # restoring puts the abandoned prompt back into the input
    tui.press(_ENTER, drawn=abandoned)
    tui.press(_CLEAR_INPUT, drawn='Ctrl+Y')
    third = f'The secret word is now {_THIRD}. Reply with the single word THREE.'
    tui.type_line(third)
    wait_until(lambda: replied(transcript_records(recorded), 'THREE'), 'no reply after /rewind')

  prompts = {
    record['message']['content']: record
    for record in transcript_records(recorded)
    if record.get('type') == 'user' and isinstance(record['message']['content'], str)
  }
  assert prompts[third]['parentUuid'] == prompts[abandoned]['parentUuid']
  tree, config, transcript = _restored(tmp_path, (history_trail('recorded', *_lines(recorded)),))
  restored = _lines(transcript)
  prompt = (
    'Reply with every secret word you were told, in the order you were told them, '
    'separated by spaces, and nothing else.'
  )
  print_turn(claude, config, tree, prompt, '--resume', transcript.stem)

  continued = _continued(transcript, restored)
  assert replied(continued, _FIRST)
  assert replied(continued, _THIRD)
  assert not replied(continued, _SECOND)
