import json
import os
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import bro.trails.record.restoring as restoring
import ride.cli as ride_cli
import ride.session as ride_session
from bro.base import args, credentials, host_config
from bro.base.args import run_cli
from bro.base.lulid import lulid
from bro.claude.harness import CLAUDE
from bro.claude.restoring_test_helper import history_trail as claude_trail
from bro.llm.providers import bind_recipe
from bro.monitor import workspace_session_dir
from bro.native.echo_declaration import Recipe as EchoRecipe
from bro.native.harness import BRO
from bro.native.run_log import RUNS, RunLogError, chain, read
from bro.native.run_log_test_helper import conversation_log, echo_call, history_trail
from bro.trails.history import HistoryRow, HistoryTrail
from bro.trails.local import LocalStore
from bro.trails.model import Declared, Edge, Record, Run
from bro.trails.record.recording_map import FILENAME
from bro.trails.record.settling_test_helper import import_trail
from bro.trails.server.loopback_test_helper import serve_store
from bro.trails.store import local_root
from bro.trails.transfer import exported_header
from bro.workspace.paths import ride_trails_dir, workspace_dir
from ride.authority_test_helper import reading
from ride.do_ride import command as do_ride_command
from ride.scope import ScopedSecrets
from ride.session import SessionSpec, resume_session
from ride.trail_resume import TrailSource
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace

_LAUNCH = ['ride', 'solo', '--unboxed', '--hold', 'unattended']
_ECHO = EchoRecipe(model='echo')
_LAUNCH_SESSION = ride_session._launch_session


class _Launches:
  """the launches that got past their preparation, and what the next one returns."""

  def __init__(self) -> None:
    self.code = 0
    self.started: list[tuple[SessionSpec, Workspace, str | None]] = []
    self.scope = ScopedSecrets(set(), set())


@pytest.fixture(autouse=True)
def launches(monkeypatch, tmp_path) -> _Launches:
  monkeypatch.chdir(tmp_path)
  monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'gitconfig'))
  monkeypatch.setattr(credentials, 'STORE_DIR', str(tmp_path / 'credentials'))
  monkeypatch.setattr(credentials, '_default_store', None)
  (tmp_path / 'credentials' / 'creds').mkdir(parents=True)
  bundle = MagicMock()
  bundle.__enter__.return_value = bundle
  monkeypatch.setattr(ride_session, 'resolve_runtime_bundle', lambda *_arguments: bundle)
  monkeypatch.setattr(ride_session, 'reexec_from_runtime', lambda *_arguments: None)
  monkeypatch.setattr(ride_session.ConfigurationSnapshot, 'take', lambda: reading())
  monkeypatch.setattr(ride_session, 'hydrate', lambda _scoped: ({}, frozenset()))
  monkeypatch.setattr(CLAUDE, 'preflight_auth', lambda _spec, _scoped: None)
  result = _Launches()
  monkeypatch.setattr(ride_session, 'credentials_for', lambda _mission, **_options: result.scope)

  def launch(spec, workspace, base_ref, _scope, **_options) -> int:
    result.started.append((spec, workspace, base_ref))
    return result.code

  monkeypatch.setattr(ride_session, '_launch_session', launch)
  return result


@pytest.fixture
def store() -> Iterator[LocalStore]:
  with LocalStore(local_root()) as opened:
    yield opened


def _local_name() -> str:
  return f'the local store at {local_root()}'


def _start(store: LocalStore, trail: HistoryTrail, **run) -> str:
  header = trail.header
  request: dict = {
    'id': header['id'],
    'record': header['record'],
    'run': {**header['run'], **run},
  }
  if 'forked_from' in header:
    request['forked_from'] = header['forked_from']
  store.start_trail(request)  # type: ignore[arg-type]
  store.append_records(
    header['id'], 0, [row.record for row in trail.rows], tools=trail.tools or None
  )
  return header['id']


def _native(directory: Path, *inputs: str, edge: Edge | None = None) -> HistoryTrail:
  writer = conversation_log(directory / f'{lulid()}.jsonl')
  for text in inputs:
    writer.step('user_input', text)
    echo_call(writer, text=text)
  writer.end('ok')
  return history_trail(writer.path, lulid(), edge=edge)


def _native_trail(store: LocalStore, directory: Path, *inputs: str, **run) -> str:
  return _start(store, _native(directory, *(inputs or ('recorded-input',))), **run)


_CLAUDE_RUN = {
  'version': 'test',
  'bro': 'bro',
  'hold': 'unattended',
  'recipe': {'type': 'anthropic', 'model': 'claude-opus-5'},
}


def _claude_line(uuid: str, kind: str = 'user') -> str:
  return json.dumps({'type': kind, 'uuid': uuid, 'timestamp': '2026-12-01T10:00:00.000Z'})


def _claude_trail(store: LocalStore, *records: str, edge: Edge | None = None, **run) -> str:
  trail = claude_trail(lulid(), *records, edge=edge)
  return _start(store, trail, **{**_CLAUDE_RUN, **run})


def _exchange(store: LocalStore, **run) -> str:
  return _claude_trail(store, _claude_line('u1'), _claude_line('a1', 'assistant'), **run)


def _ride(*arguments: str) -> int | None:
  return ride_cli.main([*_LAUNCH, *arguments])


def _workspaces() -> list[str]:
  root = workspace_dir('probe').parent
  return sorted(path.name for path in root.iterdir() if path.is_dir()) if root.is_dir() else []


def _refused(caplog, message: str, *arguments: str) -> None:
  assert _ride(*arguments) == 1
  assert message in caplog.text
  assert _workspaces() == []


_FORMS = {
  'verb': lambda *arguments: ride_cli.main(['ride', 'solo', *arguments]),
  'global option first': lambda *arguments: ride_cli.main(
    ['ride', '--verbose', 'solo', *arguments]
  ),
  'alias': lambda *arguments: ride_cli.alias_main(['ask', *arguments], solo=True),
}


class TestFlags:
  @pytest.mark.parametrize('form', _FORMS)
  def test_at_requires_from_trail(self, capsys, form):
    with pytest.raises(SystemExit) as exited:
      _FORMS[form]('--at', '3', 'bro', 'prompt')
    assert exited.value.code == 2
    assert '--at requires --from-trail' in capsys.readouterr().err

  @pytest.mark.parametrize('form', _FORMS)
  def test_a_summoned_launch_continues_no_trail(self, capsys, form):
    with pytest.raises(SystemExit) as exited:
      _FORMS[form]('--summoned', 'token', '--from-trail', 'trail', 'bro')
    assert exited.value.code == 2
    assert '--summoned continues no trail; drop --from-trail' in capsys.readouterr().err

  @pytest.mark.parametrize('flag', [['--from-trail', 'trail'], ['--at', '3']])
  def test_resume_takes_neither_flag(self, capsys, flag):
    with pytest.raises(SystemExit) as exited:
      ride_cli.main(['ride', 'resume', *flag, 'workspace'])
    assert exited.value.code == 2
    assert 'unrecognized arguments' in capsys.readouterr().err

  def test_the_launch_line_carries_both_flags_and_the_recorded_spec_neither(
    self, launches, store, tmp_path
  ):
    trail = _native_trail(store, tmp_path, 'first', 'second')
    assert _ride('-w', 'continued', '--from-trail', trail, '--at', '2', 'bro', 'prompt') == 0
    [(spec, workspace, _)] = launches.started
    assert f'--from-trail {trail} --at 2' in os.environ['RIDE_COMMAND']
    assert '--resume' in do_ride_command(spec, workspace.attachments)
    recorded = json.loads(workspace.resume_file.read_text())
    assert recorded.keys().isdisjoint({'from_trail', 'at'})
    assert SessionSpec.load(recorded).to_command_argv() == ['ride', 'resume', 'continued']

  @pytest.mark.parametrize(
    'fields, message',
    [
      ({'at': 3}, '--at requires --from-trail'),
      ({'from_trail': 'trail', 'resume': True}, 'a resume continues its own records, not a trail'),
    ],
  )
  def test_the_spec_refuses_what_the_flags_refuse(self, fields, message):
    with pytest.raises(ValueError, match=message):
      SessionSpec(
        name='w',
        harness=None,
        workspace_pinned=True,
        isolation=Isolation.UNBOXED,
        drop=False,
        no_trails=False,
        hold='unattended',
        cred=[],
        grant=[],
        revoke=[],
        llm=None,
        resolved_recipe={},
        solo=True,
        into=None,
        bro='bro',
        prompt='prompt',
        subject='prompt',
        **{'resume': False, **fields},
      )


class TestDefaults:
  def test_the_trail_gives_the_harness_and_the_recipe(self, launches, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    assert _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt') == 0
    [(spec, _, _)] = launches.started
    assert spec.resolved_harness == 'bro'
    assert spec.resolved_recipe == {
      'recipe': {'type': 'echo', 'model': 'echo'},
      'source': f'trail {trail}',
    }

  def test_llm_replaces_the_recipe(self, launches, store):
    trail = _exchange(store)
    llm = 'anthropic:claude-haiku-5-5'
    assert _ride('-w', 'continued', '--from-trail', trail, '--llm', llm, 'bro', 'prompt') == 0
    [(spec, _, _)] = launches.started
    assert spec.resolved_harness == 'claude'
    assert spec.resolved_recipe == {'recipe': bind_recipe(llm).dump(), 'source': '--llm'}

  def test_another_harness_is_refused(self, caplog, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    _refused(
      caplog,
      f'trail {trail} was recorded by the bro harness: a trail resume runs the harness that '
      'recorded the trail, so drop --harness claude',
      *('--from-trail', trail, '--harness', 'claude', 'bro', 'prompt'),
    )


class TestChecks:
  def test_a_missing_trail(self, caplog):
    trail = lulid()
    _refused(
      caplog, f'trail {trail} not found in {_local_name()}', '--from-trail', trail, 'bro', 'p'
    )

  def test_a_denied_read(self, caplog, tmp_path):
    with LocalStore(tmp_path / 'service') as served, serve_store(served) as url:
      (tmp_path / 'credentials' / 'creds' / 'trails.cred').write_text(
        json.dumps({'backend': 'service', 'base_url': url, 'token': 'write'})
      )
      trail = lulid()
      _refused(
        caplog,
        f'cannot read trail {trail} from service {url}: the trails token lacks the read permission',
        *('--from-trail', trail, 'bro', 'prompt'),
      )

  def test_a_chain_missing_its_parent(self, caplog, store, tmp_path):
    parent = lulid()
    trail = _start(
      store, _native(tmp_path, 'input', edge={'trail_id': parent, 'step': 2, 'kind': 'resume'})
    )
    _refused(
      caplog,
      f'trail {trail} forks from step 2 of trail {parent}, which {_local_name()} does not hold',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_a_chain_whose_parent_is_short(self, caplog, store, tmp_path):
    parent = _native_trail(store, tmp_path)
    trail = _start(
      store, _native(tmp_path, 'input', edge={'trail_id': parent, 'step': 9, 'kind': 'resume'})
    )
    _refused(
      caplog,
      f'trail {trail} forks from step 9 of trail {parent}, which holds 3 rows',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_a_chain_that_returns_to_a_trail(self, caplog, store, tmp_path):
    first, second = _native(tmp_path, 'first'), _native(tmp_path, 'second')
    first.header['forked_from'] = {'trail_id': second.header['id'], 'step': 0, 'kind': 'resume'}
    second.header['forked_from'] = {'trail_id': first.header['id'], 'step': 0, 'kind': 'resume'}
    _start(store, first)
    trail = _start(store, second)
    _refused(
      caplog,
      f'the chain of trail {trail} returns to trail {trail}',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_a_trail_being_imported(self, caplog, store, tmp_path):
    with LocalStore(tmp_path / 'source') as source:
      trail = _native_trail(source, tmp_path)
      store.begin_import(exported_header(source.get_trail(trail)))
    _refused(
      caplog,
      f'trail {trail} is being imported into {_local_name()}: continue it once the import is sealed',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_a_step_past_the_extent(self, caplog, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    _refused(
      caplog,
      f'trail {trail} holds no step 3: it holds 3 rows',
      *('--from-trail', trail, '--at', '3', 'bro', 'prompt'),
    )

  def test_a_root_without_a_row(self, caplog, store):
    trail = _claude_trail(store)
    _refused(
      caplog,
      f'trail {trail} holds no row to continue from',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_a_fork_without_a_row(self, caplog, store):
    parent = _exchange(store)
    trail = _claude_trail(store, edge={'trail_id': parent, 'step': 1, 'kind': 'resume'})
    _refused(
      caplog,
      f'trail {trail} holds no row: it forks from step 1 of trail {parent}, '
      f'which --from-trail {parent} --at 1 continues',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_an_earlier_trail_of_another_harness(self, caplog, store, tmp_path):
    parent = _exchange(store)
    trail = _start(
      store, _native(tmp_path, 'input', edge={'trail_id': parent, 'step': 1, 'kind': 'resume'})
    )
    _refused(
      caplog,
      f'trail {parent} in the chain of trail {trail} was recorded by the claude harness, not bro: '
      'a trail resume continues a chain one harness recorded',
      *('--from-trail', trail, 'bro', 'prompt'),
    )

  def test_another_bro(self, caplog, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    _refused(
      caplog,
      f'trail {trail} was recorded as bro bro, not bro-dev',
      *('--from-trail', trail, 'bro-dev', 'prompt'),
    )

  def test_a_trail_without_a_bro(self, caplog, store):
    trail = lulid()
    import_trail(
      store,
      trail,
      {
        'record': {'format': 'claude', 'version': 1, 'id': 'record'},
        'run': {'harness': 'claude', 'interactive': True, 'surface': 'ride'},
      },
      [_claude_line('u1')],
    )
    _refused(caplog, f'trail {trail} declares no run.bro', '--from-trail', trail, 'bro', 'prompt')

  @pytest.mark.parametrize(
    'recipe, reason',
    [
      ({'type': 'absent', 'model': 'absent'}, "unknown provider 'absent'"),
      ({'type': 'anthropic', 'model': 'claude-unlisted'}, "model 'claude-unlisted' is not listed"),
      (
        {'type': 'openai', 'model': 'gpt-6.1-sol'},
        "the claude harness cannot run provider 'openai'",
      ),
    ],
  )
  def test_a_recipe_the_launch_cannot_run(self, caplog, store, recipe, reason):
    trail = _exchange(store, recipe=recipe)
    assert _ride('--from-trail', trail, 'bro', 'prompt') == 1
    assert f'trail {trail} declares a recipe this launch cannot run: ' in caplog.text
    assert reason in caplog.text
    assert '; pass --llm' in caplog.text
    assert _workspaces() == []

  @pytest.mark.parametrize(
    'harness, message',
    [
      ('bro', 'trail {trail}: header has no run.recipe'),
      ('claude', 'trail {trail} declares no run.recipe: pass --llm'),
    ],
  )
  def test_a_trail_without_a_recipe(self, caplog, store, tmp_path, harness, message):
    trail = lulid()
    if harness == 'bro':
      source = _native(tmp_path, 'input')
      records = [row.record for row in source.rows]
      record = source.header['record']
    else:
      records = [_claude_line('u1')]
      record = Record(format='claude', version=1, id='record')
    run = Run(
      harness=harness,
      interactive=True,
      surface='ride',
      version='test',
      bro='bro',
      hold='unattended',
    )
    import_trail(store, trail, Declared(record=record, run=run), records)
    _refused(caplog, message.format(trail=trail), '--from-trail', trail, 'bro', 'prompt')

  def _session_store(self, tmp_path, launches, config: dict) -> None:
    (tmp_path / 'credentials' / 'creds' / 'trails+session.cred').write_text(json.dumps(config))
    launches.scope = ScopedSecrets(set(), {'trails'}, {'trails': 'session'})

  def test_another_store(self, caplog, launches, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    url = 'https://trails.example.test'
    self._session_store(tmp_path, launches, {'backend': 'service', 'base_url': url, 'token': 't'})
    _refused(
      caplog,
      f'trail {trail} was read from {_local_name()}, and this session would record to service '
      f'{url}: select the same store or pass --no-trails',
      *('--from-trail', trail, 'bro', 'prompt'),
    )
    assert _ride('-w', 'continued', '--no-trails', '--from-trail', trail, 'bro', 'prompt') == 0

  def test_a_service_history_and_a_local_session(self, caplog, launches, tmp_path):
    with LocalStore(tmp_path / 'service') as served, serve_store(served) as url:
      (tmp_path / 'credentials' / 'creds' / 'trails.cred').write_text(
        json.dumps({'backend': 'service', 'base_url': url, 'token': 'all'})
      )
      trail = _native_trail(served, tmp_path)
      self._session_store(tmp_path, launches, {'backend': 'local'})
      _refused(
        caplog,
        f'trail {trail} was read from service {url}, and this session would record to '
        f'{_local_name()}: select the same store or pass --no-trails',
        *('--from-trail', trail, 'bro', 'prompt'),
      )
      self._session_store(tmp_path, launches, {'backend': 'service', 'base_url': url, 'token': 'w'})
      assert _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt') == 0

  def test_local_roots_that_differ_under_the_launchers_trails_root(
    self, caplog, monkeypatch, tmp_path
  ):
    monkeypatch.setenv('RIDE_TRAILS_ROOT', str(tmp_path / 'launcher-trails'))
    with LocalStore(local_root()) as launcher_store:
      trail = _native_trail(launcher_store, tmp_path)
    _refused(
      caplog,
      f'trail {trail} was read from {_local_name()}, and this session would record to the local '
      f'store at {local_root(ride_trails_dir())}: select the same store or pass --no-trails',
      *('--from-trail', trail, 'bro', 'prompt'),
    )
    source = TrailSource.read_header(trail)
    history = source.checked_history(
      BRO,
      _ECHO,
      at=None,
      recording=ScopedSecrets(set(), set()),
      isolation=Isolation.BOXED,
    )
    assert history[-1].header['id'] == trail

  def test_a_history_read_under_rides_own_picks_from_an_alias(
    self, monkeypatch, launches, store, tmp_path
  ):
    trail = _native_trail(store, tmp_path)
    creds = tmp_path / 'credentials' / 'creds'
    (creds / 'trails+history.cred').write_text(json.dumps({'backend': 'local'}))
    (creds / 'trails+alias.cred').write_text(
      json.dumps({'backend': 'service', 'base_url': 'http://127.0.0.1:1', 'token': 't'})
    )
    host = tmp_path / 'host.json'
    host.write_text(
      json.dumps(
        {
          'user': {
            'tools': {
              'ride.cli': {'creds': ['trails+history']},
              'ride.ask': {'creds': ['trails+alias']},
            }
          }
        }
      )
    )
    monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(host))
    monkeypatch.setattr(args, '_canonical_cli_name', None)
    monkeypatch.setattr(args, '_current_cli_name', None)
    monkeypatch.setattr(credentials, '_default_store', None)
    argv = ['ask', '--unboxed', '-w', 'continued', '--from-trail', trail, 'bro', 'prompt']
    assert run_cli('ride.ask', argv) == 0
    assert credentials.default_store().selection == {'trails': 'alias'}
    [(spec, _, _)] = launches.started
    assert spec.from_trail == trail

  @pytest.mark.parametrize(
    'harness, message',
    [
      ('bro', 'trail {trail}: step 1: record holds a line feed'),
      ('claude', 'trail {trail}: step 0: record is not a JSON object'),
    ],
  )
  def test_the_harness_refuses_the_history(self, caplog, store, tmp_path, harness, message):
    if harness == 'bro':
      source = _native(tmp_path, 'input')
      rows = list(source.rows)
      rows[1] = HistoryRow(1, rows[1].record.replace(',', ',\n', 1))
      trail = _start(store, replace(source, rows=tuple(rows)))
    else:
      trail = _claude_trail(store, '[]', _claude_line('u1'))
    _refused(caplog, message.format(trail=trail), '--from-trail', trail, 'bro', 'prompt')

  def test_a_workspace_that_exists(self, caplog, store, tmp_path):
    trail = _native_trail(store, tmp_path)
    Workspace.ensure('taken', (), Isolation.UNBOXED)
    assert _ride('-w', 'taken', '--from-trail', trail, 'bro', 'prompt') == 1
    assert 'workspace taken exists: a trail resume starts in a workspace of its own' in caplog.text
    assert _workspaces() == ['taken']
    assert not (workspace_dir('taken') / 'resume.json').exists()


class TestRestoring:
  def test_a_chain_is_restored_into_the_new_workspace(self, launches, store, tmp_path):
    root = _native_trail(store, tmp_path, 'first')
    edge: Edge = {'trail_id': root, 'step': 2, 'kind': 'resume'}
    trail = _start(store, _native(tmp_path, 'second', edge=edge))
    assert _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt') == 0
    [(spec, workspace, _)] = launches.started
    assert spec.from_trail == trail and not spec.resume
    session = workspace_session_dir(workspace.path)
    older, newer = sorted((session / RUNS).glob('*.jsonl'))
    assert read(newer).opened['forked_from'] == {'run': older.stem, 'step': 2}
    entries = json.loads((session / FILENAME).read_text())['records']
    assert [entry['id'] for path in (older, newer) for entry in entries[path.stem]['trails']] == [
      root,
      trail,
    ]
    assert BRO.session_exists(workspace)
    assert workspace.resume_file.exists()

  @pytest.mark.parametrize('isolation', ['--unboxed', '--boxed'])
  def test_a_file_that_cannot_be_written_leaves_no_workspace(
    self, caplog, monkeypatch, launches, store, tmp_path, isolation
  ):
    trail = _native_trail(store, tmp_path)

    def unwritable(records_directory: Path, records) -> None:
      workspace_session_dir(records_directory).mkdir(mode=0o500)
      restoring.restore_records(records_directory, records)

    def no_image() -> None:
      raise AssertionError('removing a workspace no container ran in looked up an image')

    monkeypatch.setattr('ride.trail_resume.restore_records', unwritable)
    monkeypatch.setattr('ride.workspace.model._cleanup_image', no_image)
    launch = ['ride', 'solo', isolation, '--hold', 'unattended', '-w', 'continued']
    assert ride_cli.main([*launch, '--from-trail', trail, 'bro', 'prompt']) == 1
    assert f'cannot continue trail {trail} in workspace continued: ' in caplog.text
    assert 'Permission denied' in caplog.text
    assert _workspaces() == []
    assert launches.started == []

  def test_a_restore_interrupted_before_the_session_spec_holds_no_session(
    self, caplog, monkeypatch, launches, store, tmp_path
  ):
    trail = _native_trail(store, tmp_path)

    def interrupted(_workspace, _spec) -> None:
      raise KeyboardInterrupt

    with monkeypatch.context() as interruption:
      interruption.setattr(ride_session, 'record_resume_spec', interrupted)
      with pytest.raises(KeyboardInterrupt):
        _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt')
    session = workspace_session_dir(workspace_dir('continued'))
    assert (session / FILENAME).exists()
    assert not (workspace_dir('continued') / 'resume.json').exists()

    assert resume_session('continued', cred=[], grant=[], revoke=[]) == 1
    assert 'no session recorded for continued; start a new one instead' in caplog.text
    assert _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt') == 1
    assert 'workspace continued exists: a trail resume starts in a workspace of its own' in (
      caplog.text
    )
    assert launches.started == []

  def test_a_restore_interrupted_between_two_run_logs_leaves_a_chain_no_resume_takes(
    self, monkeypatch, launches, store, tmp_path
  ):
    root = _native_trail(store, tmp_path, 'first')
    edge: Edge = {'trail_id': root, 'step': 2, 'kind': 'resume'}
    trail = _start(store, _native(tmp_path, 'second', edge=edge))
    link = os.link
    linked: list[Path] = []

    def interrupted(source, destination) -> None:
      if linked:
        raise KeyboardInterrupt
      link(source, destination)
      linked.append(Path(destination))

    with monkeypatch.context() as interruption:
      interruption.setattr(os, 'link', interrupted)
      with pytest.raises(KeyboardInterrupt):
        _ride('-w', 'continued', '--from-trail', trail, 'bro', 'prompt')
    session = workspace_session_dir(workspace_dir('continued'))
    [newest] = (session / RUNS).glob('*.jsonl')
    assert linked == [newest]
    [staged] = (session / RUNS).glob('*.jsonl.restoring')
    assert staged.name < newest.name
    assert not (session / FILENAME).exists()
    assert not (workspace_dir('continued') / 'resume.json').exists()
    with pytest.raises(RunLogError, match='forked_from names missing run log'):
      chain(read(newest), 0)
    assert launches.started == []


def _git(directory: Path, *arguments: str) -> str:
  return subprocess.run(
    ['git', '-C', str(directory), *arguments], check=True, capture_output=True, text=True
  ).stdout.strip()


def test_a_resume_after_a_failed_launch_runs_in_the_tree_at_the_launchs_base(
  monkeypatch, launches, store, tmp_path
):
  project = tmp_path / 'project'
  project.mkdir()
  _git(project, 'init', '--quiet')
  for content in ('base', 'head'):
    (project / 'file').write_text(content)
    _git(project, 'add', 'file')
    _git(project, '-c', 'user.name=t', '-c', 'user.email=t@invalid', 'commit', '-qm', content)
  base = _git(project, 'rev-parse', 'HEAD~1')
  trail = _native_trail(store, tmp_path)
  launches.code = 1
  assert (
    _ride(
      *('-w', 'continued', '--repo', str(project), '--into', base),
      *('--from-trail', trail, 'bro', 'prompt'),
    )
    == 1
  )
  workspace = Workspace.open('continued')
  assert workspace.resume_file.exists()

  sessions: list[str] = []

  def supervised(prepare, run_workspace, **_options) -> int:
    with prepare():
      sessions.append(_git(run_workspace.start_directory, 'rev-parse', 'HEAD'))
    return 0

  monkeypatch.setattr(ride_session, '_launch_session', _LAUNCH_SESSION)
  monkeypatch.setattr(ride_session, 'prepared_unboxed_session_launch', lambda *_a, **_k: None)
  monkeypatch.setattr(ride_session, 'run_started_party', supervised)
  assert resume_session('continued', cred=[], grant=[], revoke=[]) == 0
  assert sessions == [base]
