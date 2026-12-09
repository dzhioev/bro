"""Live probes of the transcripts the pinned Claude Code writes when a session
is resumed, cleared or branched, of the `SessionStart` hooks it runs then, and
of the trails and the resume notice a resumed session records.

The session recorder decides each trail's edge from those files alone
(`trail_recorder.py`): a resume has to append to the transcript it continues,
`/clear` has to open one sharing no record with it, and `/branch` and
`--fork-session` have to copy its records, uuids kept, into a new one, with
`/branch` naming the transcript each record came from. The session's
`SessionStart` hook (`session_start.py`) registers each transcript it is told,
and on a resume returns the notice as additional context, which has to reach
the request and the transcript ahead of the next user line; a resume that
ends before any input has to leave no line carrying a uuid, and so does the
session in a transcript it switches from with `/branch` or `/resume`. The route
through `ride` resumes a recorded session, branches it, and reads the trails it
got, one per stretch, and the notice its transcript carries. The trail resume
routes continue a dropped one-shot run from its trail, continue a running
conversation from an earlier step in a workspace of their own and resume that
workspace, and read each new trail's edge."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any, Optional
from unittest import mock

import pytest

from bro.base import configs, credentials
from bro.base.spawn import console_script
from bro.claude import claude_release
from bro.claude.credentials import AUTH_KIND
from bro.claude.live_claude_test_helper import (
  AWAIT_SECONDS,
  REQUIRES_CLAUDE_CREDENTIAL,
  SESSION_TIMEOUT_SECONDS,
  bounded,
  claude_config,
  claude_environment,
  claude_token,
  print_turn,
  replied,
  session_transcripts,
  terminal,
  transcript_records,
  wait_until,
)
from bro.claude.provisioning import claude_code_version
from bro.monitor import workspace_session_dir
from bro.trails.local import LocalStore
from bro.trails.model import TrailNotFound
from bro.trails.record.recording_map import FILENAME
from bro.workspace.launch_facts import Launches, resume_notice, trail_resume_notice
from bro.workspace.paths import ride_trails_dir, workspace_dir
from ride.workspace.store import materialize_scoped_store

pytestmark = REQUIRES_CLAUDE_CREDENTIAL


def _first_own(records: list[dict], origin: list[dict]) -> Optional[int]:
  """the first record of a copy whose uuid its origin lacks."""
  carried = {record['uuid'] for record in origin if 'uuid' in record}
  return next(
    (
      line
      for line, record in enumerate(records)
      if 'uuid' in record and record['uuid'] not in carried
    ),
    None,
  )


@pytest.mark.parametrize('mode', ['print', 'tui'])
def test_a_resume_appends_to_the_transcript_it_continues(
  tmp_path: Path, claude: Path, mode: str
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  print_turn(claude, config, tmp_path, 'Reply with the single word ONE.')
  [transcript] = session_transcripts(config / 'projects')
  before = transcript.read_text().splitlines()

  prompt = 'Reply with the single word TWO.'
  if mode == 'print':
    print_turn(claude, config, tmp_path, prompt, '--resume', transcript.stem)
  else:
    argv = [str(claude), '--model', 'haiku', '--resume', transcript.stem, prompt]
    with terminal(argv, claude_environment(config), tmp_path):
      wait_until(
        lambda: replied(transcript_records(transcript)[len(before) :], 'TWO'),
        'no reply to the resume',
      )

  assert session_transcripts(config / 'projects') == [transcript]
  assert transcript.read_text().splitlines()[: len(before)] == before


def test_clear_opens_a_transcript_sharing_no_record(tmp_path: Path, claude: Path) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  argv = [str(claude), '--model', 'haiku', 'Reply with the single word ONE.']
  with terminal(argv, claude_environment(config), tmp_path) as tui:
    wait_until(lambda: len(session_transcripts(config / 'projects')) == 1, 'no transcript')
    [first] = session_transcripts(config / 'projects')
    wait_until(lambda: replied(transcript_records(first), 'ONE'), 'no reply to the first prompt')
    tui.type_line('/clear')
    wait_until(
      lambda: len(session_transcripts(config / 'projects')) == 2, 'no transcript after /clear'
    )
    [cleared] = [path for path in session_transcripts(config / 'projects') if path != first]
    tui.type_line('Reply with the single word TWO.')
    wait_until(lambda: replied(transcript_records(cleared), 'TWO'), 'no reply after /clear')

  first_uuids = {record.get('uuid') for record in transcript_records(first)} - {None}
  cleared_uuids = {record.get('uuid') for record in transcript_records(cleared)} - {None}
  assert len(cleared_uuids) > 0
  assert first_uuids.isdisjoint(cleared_uuids)


def test_branch_copies_the_records_naming_the_transcript_they_came_from(
  tmp_path: Path, claude: Path
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  argv = [str(claude), '--model', 'haiku', 'Reply with the single word ONE.']
  with terminal(argv, claude_environment(config), tmp_path) as tui:
    wait_until(lambda: len(session_transcripts(config / 'projects')) == 1, 'no transcript')
    [first] = session_transcripts(config / 'projects')
    wait_until(lambda: replied(transcript_records(first), 'ONE'), 'no reply to the first prompt')
    tui.type_line('/branch')
    wait_until(
      lambda: len(session_transcripts(config / 'projects')) == 2, 'no transcript after /branch'
    )
    [branch] = [path for path in session_transcripts(config / 'projects') if path != first]
    wait_until(
      lambda: _first_own(transcript_records(branch), transcript_records(first)) is not None,
      'no record of its own in the branch',
    )

  origin = transcript_records(first)
  records = transcript_records(branch)
  own = _first_own(records, origin)
  assert own is not None
  copied = [record for record in records[:own] if 'uuid' in record]
  assert [record['uuid'] for record in copied] == [
    record['uuid'] for record in origin if 'uuid' in record
  ][: len(copied)]
  assert len(copied) > 0
  assert all(
    record['forkedFrom'] == {'sessionId': first.stem, 'messageUuid': record['uuid']}
    and record['sessionId'] == branch.stem
    for record in copied
  )


def test_a_forked_session_copies_the_records_without_naming_their_transcript(
  tmp_path: Path, claude: Path
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  print_turn(claude, config, tmp_path, 'Reply with the single word ONE.')
  [first] = session_transcripts(config / 'projects')
  before = first.read_text()

  print_turn(
    claude,
    config,
    tmp_path,
    'Reply with the single word TWO.',
    '--resume',
    first.stem,
    '--fork-session',
  )

  assert first.read_text() == before
  [fork] = [path for path in session_transcripts(config / 'projects') if path != first]
  origin = transcript_records(first)
  records = transcript_records(fork)
  own = _first_own(records, origin)
  assert own is not None and replied(records[own:], 'TWO')
  copy_start = next(line for line, record in enumerate(records) if 'uuid' in record)
  assert copy_start > 0
  copied = records[copy_start:own]
  assert [record['uuid'] for record in copied] == [
    record['uuid'] for record in origin if 'uuid' in record
  ]
  assert all('forkedFrom' not in record and record['sessionId'] == fork.stem for record in copied)


_SECRET = 'PELICAN'


def _hooked_settings(root: Path) -> tuple[str, Path]:
  """`--settings` running a `SessionStart` hook that logs what it is told, with the
  count of lines each transcript beside it holds as `lines`, and on a resume
  adds a context naming the secret word; with the log it writes."""
  starts = root / 'starts.jsonl'
  hook = root / 'hook.py'
  hook.write_text(
    'import json, pathlib, sys\n'
    'payload = json.load(sys.stdin)\n'
    'transcripts = pathlib.Path(payload["transcript_path"]).parent.glob("*.jsonl")\n'
    'payload["lines"] = {path.stem: len(path.read_bytes().splitlines()) for path in transcripts}\n'
    f'with open({str(starts)!r}, "a") as starts:\n'
    '  starts.write(json.dumps(payload) + "\\n")\n'
    'if payload["source"] == "resume":\n'
    '  context = "The secret word is ' + _SECRET + '."\n'
    '  output = {"hookEventName": "SessionStart", "additionalContext": context}\n'
    '  print(json.dumps({"hookSpecificOutput": output}))\n'
  )
  command = shlex.join([sys.executable, str(hook)])
  settings = {'hooks': {'SessionStart': [{'hooks': [{'type': 'command', 'command': command}]}]}}
  return json.dumps(settings), starts


def _starts(log: Path) -> list[dict]:
  return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize('mode', ['print', 'tui'])
def test_a_resume_hooks_context_reaches_the_request_ahead_of_the_next_user_line(
  tmp_path: Path, claude: Path, mode: str
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  settings, starts = _hooked_settings(tmp_path)
  print_turn(claude, config, tmp_path, 'Reply with the single word ONE.', '--settings', settings)
  [transcript] = session_transcripts(config / 'projects')
  before = len(transcript_records(transcript))

  prompt = 'Reply with the secret word alone.'
  if mode == 'print':
    print_turn(
      claude, config, tmp_path, prompt, '--settings', settings, '--resume', transcript.stem
    )
  else:
    argv = [str(claude), '--model', 'haiku', '--settings', settings, '--resume', transcript.stem]
    with terminal(argv, claude_environment(config), tmp_path) as tui:
      wait_until(lambda: len(_starts(starts)) == 2, 'no SessionStart for the resume')
      tui.type_line(prompt)
      wait_until(
        lambda: replied(transcript_records(transcript)[before:], _SECRET),
        'no reply naming the word',
      )

  assert [(start['source'], start['transcript_path']) for start in _starts(starts)] == [
    ('startup', str(transcript)),
    ('resume', str(transcript)),
  ]
  records = transcript_records(transcript)[before:]
  [context] = [
    line
    for line, record in enumerate(records)
    if record.get('type') == 'attachment'
    and record['attachment']['type'] == 'hook_additional_context'
  ]
  assert records[context]['attachment']['content'] == [f'The secret word is {_SECRET}.']
  user = next(line for line, record in enumerate(records) if record.get('type') == 'user')
  assert context < user
  assert records[user]['message']['content'] == prompt
  assert replied(records[user:], _SECRET)


def test_a_resume_ended_before_any_input_adds_no_line_carrying_a_uuid(
  tmp_path: Path, claude: Path
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  settings, starts = _hooked_settings(tmp_path)
  print_turn(claude, config, tmp_path, 'Reply with the single word ONE.', '--settings', settings)
  [transcript] = session_transcripts(config / 'projects')
  before = len(transcript_records(transcript))
  argv = [str(claude), '--model', 'haiku', '--settings', settings, '--resume', transcript.stem]
  with terminal(argv, claude_environment(config), tmp_path) as tui:
    wait_until(lambda: len(_starts(starts)) == 2, 'no SessionStart for the resume')
    tui.type_line('/exit')
    assert tui.process.wait(timeout=AWAIT_SECONDS) == 0

  added = transcript_records(transcript)[before:]
  assert not any('uuid' in record for record in added)


def test_branch_and_clear_start_the_transcript_each_opens(tmp_path: Path, claude: Path) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  settings, starts = _hooked_settings(tmp_path)
  argv = [str(claude), '--model', 'haiku', '--settings', settings, 'Reply with the word ONE.']
  with terminal(argv, claude_environment(config), tmp_path) as tui:
    wait_until(lambda: len(session_transcripts(config / 'projects')) == 1, 'no transcript')
    [first] = session_transcripts(config / 'projects')
    wait_until(lambda: replied(transcript_records(first), 'ONE'), 'no reply to the first prompt')
    tui.type_line('/branch')
    wait_until(lambda: len(_starts(starts)) == 2, 'no SessionStart for the branch')
    tui.type_line('/clear')
    wait_until(lambda: len(_starts(starts)) == 3, 'no SessionStart for the clear')

  startup, branched, cleared = _starts(starts)
  assert (startup['source'], startup['transcript_path']) == ('startup', str(first))
  assert [branched['source'], cleared['source']] == ['fork', 'clear']
  opened = {Path(branched['transcript_path']), Path(cleared['transcript_path'])}
  assert len(opened) == 2 and first not in opened
  assert all(path.parent == first.parent for path in opened)


def test_a_transcript_the_session_switches_from_gets_no_line_carrying_a_uuid(
  tmp_path: Path, claude: Path
) -> None:
  config = claude_config(tmp_path / 'config', tmp_path)
  settings, starts = _hooked_settings(tmp_path)
  argv = [str(claude), '--model', 'haiku', '--settings', settings, 'Reply with the word ONE.']
  with terminal(argv, claude_environment(config), tmp_path) as tui:
    wait_until(lambda: len(session_transcripts(config / 'projects')) == 1, 'no transcript')
    [first] = session_transcripts(config / 'projects')
    wait_until(lambda: replied(transcript_records(first), 'ONE'), 'no reply to the first prompt')
    tui.type_line('/branch')
    wait_until(lambda: len(_starts(starts)) == 2, 'no SessionStart for the branch')
    [branch] = [path for path in session_transcripts(config / 'projects') if path != first]
    branched_at = _starts(starts)[1]['lines'][first.stem]
    wait_until(lambda: len(transcript_records(first)) > branched_at, 'no line after the branch')
    tui.type_line(f'/resume {first.stem}')
    wait_until(lambda: len(_starts(starts)) == 3, 'no SessionStart for the return')
    returned = _starts(starts)[2]
    wait_until(
      lambda: len(transcript_records(branch)) > returned['lines'][branch.stem],
      'no line after the return',
    )

  assert returned['transcript_path'] == str(first)
  left_at_branch = transcript_records(first)[branched_at : returned['lines'][first.stem]]
  assert not any('uuid' in record for record in left_at_branch)
  left_at_return = transcript_records(branch)[returned['lines'][branch.stem] :]
  assert not any('uuid' in record for record in left_at_return)


def _ride(data: Path, *arguments: str, **options: Any) -> subprocess.CompletedProcess:
  return subprocess.run(
    [console_script('ride'), *arguments],
    env=_ride_environment(data),
    capture_output=True,
    text=True,
    timeout=SESSION_TIMEOUT_SECONDS,
    **options,
  )


def _ride_environment(data: Path) -> dict[str, str]:
  return {**os.environ, 'XDG_DATA_HOME': str(data), 'BRO_STORE': str(configs.STORE_DIR)}


def _entries(session: Path) -> dict[str, list[dict]]:
  """the recording map's entries by transcript id, empty before it is written."""
  path = session / FILENAME
  if not path.exists():
    return {}
  return {
    record_id: record['trails']
    for record_id, record in json.loads(path.read_text())['records'].items()
  }


def test_a_resumed_and_branched_session_records_resume_and_branch_trails(
  tmp_path: Path, claude: Path
) -> None:
  data = tmp_path / 'data'
  data.mkdir()
  with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(data)}):
    claude_release.seed_binary(claude, claude_code_version(), claude_release.host_platform())
    session = workspace_session_dir(workspace_dir('resume-probe'))
    projects = workspace_dir('resume-probe') / 'claude' / 'projects'
    trails = ride_trails_dir()
  tree = tmp_path / 'tree'
  tree.mkdir()
  started = _ride(
    data,
    'solo',
    '--workspace',
    'resume-probe',
    '--unboxed',
    '--tree',
    str(tree),
    '--harness',
    'claude',
    '--llm',
    'anthropic:claude-haiku-5-5',
    '--hold',
    'unattended',
    '--revoke',
    'trails',
    'bro',
    'Reply with the single word ONE.',
  )
  assert started.returncode == 0, started.stderr
  [transcript] = session_transcripts(projects)
  [root] = _entries(session)[transcript.stem]
  assert root['forked_from'] is None
  first_lines = len(transcript_records(transcript))

  argv = [console_script('ride'), 'resume', 'resume-probe']
  with bounded(SESSION_TIMEOUT_SECONDS), terminal(argv, _ride_environment(data), tree) as tui:
    tui.await_drawn(f'Claude Code v{claude_code_version()}', timeout=AWAIT_SECONDS)
    tui.type_line('Reply with the single word TWO.')
    wait_until(
      lambda: replied(transcript_records(transcript), 'TWO'), 'no reply to the resumed session'
    )
    wait_until(lambda: len(_entries(session)[transcript.stem]) == 2, 'no trail for the resume')
    tui.type_line('/branch')
    wait_until(lambda: len(session_transcripts(projects)) == 2, 'no transcript after /branch')
    [branch] = [path for path in session_transcripts(projects) if path != transcript]
    wait_until(lambda: branch.stem in _entries(session), 'no trail for the branch')
    tui.type_line('/exit')
    assert tui.process.wait() == 0

  launches = Launches.load(session).entries
  assert [launch.record for launch in launches] == [transcript.stem, transcript.stem, branch.stem]
  assert launches[0].start == 0
  assert launches[1].start >= first_lines
  continued = transcript_records(transcript)[launches[1].start :]
  user = next(line for line, record in enumerate(continued) if record.get('type') == 'user')
  assert continued[user]['message']['content'] == 'Reply with the single word TWO.'
  [context] = [
    record['attachment']['content']
    for record in continued[:user]
    if record.get('type') == 'attachment'
    and record['attachment']['type'] == 'hook_additional_context'
  ]
  assert context == [resume_notice(launches[1].facts, launches[0].facts)]

  entries = _entries(session)
  earlier, resumed = entries[transcript.stem]
  [branched] = entries[branch.stem]
  origin = transcript_records(transcript)
  copy = transcript_records(branch)
  own = _first_own(copy, origin)
  assert own is not None
  last_copied = max(line for line in range(own) if 'uuid' in copy[line])
  [original] = [
    line for line, record in enumerate(origin) if record.get('uuid') == copy[last_copied]['uuid']
  ]
  with LocalStore(trails / 'store') as store:
    earlier_extent = store.get_trail(earlier['id'])['extent']
    assert earlier['spans'] == [[0, earlier_extent]]
    assert store.get_trail(resumed['id']).get('forked_from') == {
      'trail_id': earlier['id'],
      'step': earlier_extent - 1,
      'kind': 'resume',
    }
    assert store.get_trail(branched['id']).get('forked_from') == {
      'trail_id': resumed['id'],
      'step': original - resumed['spans'][0][0],
      'kind': 'branch',
    }
  assert branched['spans'] == [[last_copied + 1, None]]


@pytest.fixture
def claude_only_store() -> Iterator[Path]:
  """a private credential store holding the claude_code credential and no trails
  credential, so a session records to the local store and a trail resume reads its
  history there; removed with the probe."""
  token = claude_token()
  assert token is not None
  with tempfile.TemporaryDirectory(prefix='claude-only-store-') as directory:
    material = f'{credentials.MATERIAL_DIR}/{AUTH_KIND}{credentials.MATERIAL_SUFFIX}'
    yield materialize_scoped_store({material: token.encode()}, Path(directory) / 'store')


def _local_environment(data: Path, store: Path) -> dict[str, str]:
  return {**os.environ, 'XDG_DATA_HOME': str(data), 'BRO_STORE': str(store)}


def _extent(store: LocalStore, trail_id: str) -> int:
  """the rows `store` holds of `trail_id`, none before its recorder starts it."""
  try:
    return store.get_trail(trail_id)['extent']
  except TrailNotFound:
    return 0


def _local_store(data: Path, claude: Path) -> Path:
  """the root of the local store under the runtime root `data` holds, with the
  pinned Claude Code seeded there."""
  with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(data)}):
    claude_release.seed_binary(claude, claude_code_version(), claude_release.host_platform())
    return ride_trails_dir() / 'store'


def _projects(data: Path, name: str) -> Path:
  with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(data)}):
    return workspace_dir(name) / 'claude' / 'projects'


def _session(data: Path, name: str) -> Path:
  with mock.patch.dict(os.environ, {'XDG_DATA_HOME': str(data)}):
    return workspace_session_dir(workspace_dir(name))


_LAUNCH = ('--unboxed', '--hold', 'unattended')


def test_a_dropped_solo_run_is_asked_a_follow_up_from_its_trail(
  tmp_path: Path, claude: Path, claude_only_store: Path
) -> None:
  data = tmp_path / 'data'
  data.mkdir()
  store_root = _local_store(data, claude)
  environment = _local_environment(data, claude_only_store)
  run = partial(
    subprocess.run,
    env=environment,
    capture_output=True,
    text=True,
    timeout=SESSION_TIMEOUT_SECONDS,
  )
  ride = console_script('ride')
  recorded = run(
    [
      ride,
      'solo',
      *_LAUNCH,
      *('--harness', 'claude', '--llm', 'anthropic:claude-haiku-5-5', 'bro'),
      'The codeword is PLUM. Reply with the single word NOTED.',
    ]
  )
  assert recorded.returncode == 0, recorded.stderr
  assert not [path for path in (data / 'ride' / 'workspaces').iterdir() if path.is_dir()]
  with LocalStore(store_root) as store:
    [trail] = store.iter_trails()

  follow_up = run(
    [
      ride,
      'solo',
      *_LAUNCH,
      *('--workspace', 'follow-up', '--from-trail', trail['id'], 'bro'),
      'What is the codeword? Reply with that single word.',
    ]
  )
  assert follow_up.returncode == 0, follow_up.stderr
  assert 'PLUM' in follow_up.stdout
  [transcript] = session_transcripts(_projects(data, 'follow-up'))
  records = transcript_records(transcript)
  restored = records[: trail['extent']]
  user = next(
    line for line, record in enumerate(records[len(restored) :]) if record.get('type') == 'user'
  )
  [context] = [
    record['attachment']['content']
    for record in records[len(restored) :][:user]
    if record.get('type') == 'attachment'
    and record['attachment']['type'] == 'hook_additional_context'
  ]
  assert context == [trail_resume_notice()]
  restored_entry, continued = _entries(_session(data, 'follow-up'))[transcript.stem]
  assert restored_entry['id'] == trail['id'] and restored_entry['restored']
  with LocalStore(store_root) as store:
    assert store.get_trail(continued['id']).get('forked_from') == {
      'trail_id': trail['id'],
      'step': trail['extent'] - 1,
      'kind': 'trail',
    }


def test_a_running_conversation_is_branched_from_an_earlier_step_and_the_branch_resumed(
  tmp_path: Path, claude: Path, claude_only_store: Path
) -> None:
  data = tmp_path / 'data'
  data.mkdir()
  store_root = _local_store(data, claude)
  environment = _local_environment(data, claude_only_store)
  ride = console_script('ride')
  original_tree, branch_tree = tmp_path / 'original', tmp_path / 'branch'
  original_tree.mkdir()
  branch_tree.mkdir()
  original = [
    ride,
    'along',
    *_LAUNCH,
    *('--workspace', 'original', '--tree', str(original_tree)),
    *('--harness', 'claude', '--llm', 'anthropic:claude-haiku-5-5', 'bro'),
  ]
  with bounded(SESSION_TIMEOUT_SECONDS), terminal(original, environment, original_tree) as tui:
    tui.await_drawn(f'Claude Code v{claude_code_version()}', timeout=AWAIT_SECONDS)
    projects = _projects(data, 'original')
    tui.type_line('The codeword is PLUM. Reply with the single word NOTED.')
    wait_until(lambda: len(session_transcripts(projects)) == 1, 'no transcript')
    [transcript] = session_transcripts(projects)
    wait_until(lambda: replied(transcript_records(transcript), 'NOTED'), 'no first reply')
    first_reply = next(
      line
      for line, record in enumerate(transcript_records(transcript))
      if replied([record], 'NOTED')
    )
    tui.type_line('The codeword is now PEAR. Reply with the single word CHANGED.')
    wait_until(lambda: replied(transcript_records(transcript), 'CHANGED'), 'no second reply')
    second_reply = next(
      line
      for line, record in enumerate(transcript_records(transcript))
      if replied([record], 'CHANGED')
    )
    session = _session(data, 'original')
    wait_until(lambda: transcript.stem in _entries(session), 'no trail for the conversation')
    [entry] = _entries(session)[transcript.stem]
    with LocalStore(store_root) as store:
      wait_until(
        lambda: _extent(store, entry['id']) > second_reply, 'the second reply is not recorded'
      )

    branch = [
      ride,
      'along',
      *_LAUNCH,
      *('--workspace', 'branch', '--tree', str(branch_tree)),
      *('--from-trail', entry['id'], '--at', str(first_reply), 'bro'),
    ]
    with terminal(branch, environment, branch_tree) as branched:
      branched.await_drawn(f'Claude Code v{claude_code_version()}', timeout=AWAIT_SECONDS)
      branched.type_line('What is the codeword? Reply with that single word.')
      [restored] = session_transcripts(_projects(data, 'branch'))
      wait_until(
        lambda: replied(transcript_records(restored)[first_reply + 1 :], 'PLUM'),
        'no reply from the branch',
      )
      branch_session = _session(data, 'branch')
      wait_until(
        lambda: len(_entries(branch_session)[restored.stem]) == 2, 'no trail for the branch'
      )
      branched.type_line('/exit')
      assert branched.process.wait() == 0
    assert tui.process.poll() is None
    with LocalStore(store_root) as store:
      assert store.get_trail(entry['id'])['end'] is None
    tui.type_line('/exit')
    assert tui.process.wait() == 0

  assert not replied(transcript_records(restored)[first_reply + 1 :], 'PEAR')
  _, branched_entry = _entries(branch_session)[restored.stem]
  with LocalStore(store_root) as store:
    assert store.get_trail(branched_entry['id']).get('forked_from') == {
      'trail_id': entry['id'],
      'step': first_reply,
      'kind': 'trail',
    }

  argv = [ride, 'resume', 'branch']
  with bounded(SESSION_TIMEOUT_SECONDS), terminal(argv, environment, branch_tree) as resumed:
    resumed.await_drawn(f'Claude Code v{claude_code_version()}', timeout=AWAIT_SECONDS)
    resumed.type_line('Reply with the single word THREE.')
    wait_until(lambda: replied(transcript_records(restored), 'THREE'), 'no reply to the resume')
    wait_until(lambda: len(_entries(branch_session)[restored.stem]) == 3, 'no trail for the resume')
    resumed.type_line('/exit')
    assert resumed.process.wait() == 0
  *_, previous, current = _entries(branch_session)[restored.stem]
  with LocalStore(store_root) as store:
    edge = store.get_trail(current['id']).get('forked_from')
  assert edge is not None
  assert (edge['trail_id'], edge['kind']) == (previous['id'], 'resume')
