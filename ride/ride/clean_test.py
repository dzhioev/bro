import contextlib
import fcntl
import select
import shutil
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import ride.clean as clean
from bro.workspace.paths import workspaces_dir
from ride.attachments import Attachment
from ride.harness import SessionHarness
from ride.repo_attachment import repo as repo_type
from ride.workspace import model
from ride.workspace.metadata import Isolation, WorkspaceNotFound
from ride.workspace.model import SessionBusy, Workspace, WorkspaceActive


def _workspace(name: str, repo: str, *, is_clean: bool):
  workspace = MagicMock(spec=Workspace)
  workspace.name = name
  workspace.isolation = Isolation.BOXED
  workspace.attachments = (Attachment('repo', 'repository', {'repo': repo, 'branch': 'branch'}),)
  workspace.is_active.return_value = False
  workspace.is_clean.return_value = (is_clean, [] if is_clean else ['dirty'])
  return workspace


def test_clean_collects_all_global_stores_after_removing_workspaces(monkeypatch):
  removed = _workspace('removed', 'https://example.test/removed.git', is_clean=True)
  retained = _workspace('retained', 'https://example.test/retained.git', is_clean=False)
  monkeypatch.setattr(
    clean.Workspace, 'all', MagicMock(side_effect=[[removed, retained], [retained]])
  )
  monkeypatch.setattr(clean, 'running_mounts', lambda: set())
  monkeypatch.setattr(clean, 'hold_workspace_removal', lambda *_args: contextlib.nullcontext())
  mirrors = MagicMock(return_value=(1, 1))
  bundles = MagicMock(return_value=(2, 0))
  controls = MagicMock(return_value=(1, 1))
  harness = MagicMock(spec=SessionHarness)
  monkeypatch.setattr(repo_type, 'clean_shared', mirrors)
  monkeypatch.setattr(clean, 'clean_runtime_bundles', bundles)
  monkeypatch.setattr(clean, 'clean_controls', controls)
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: ('example',))
  monkeypatch.setattr(clean, 'get_harness', lambda _name: harness)

  assert clean.clean_workspaces() == 0

  removed.remove.assert_called_once_with(force=False)
  retained.remove.assert_not_called()
  mirrors.assert_called_once_with(list(retained.attachments), dry_run=False)
  bundles.assert_called_once_with(dry_run=False)
  controls.assert_called_once_with(dry_run=False)
  harness.clean_cache.assert_called_once_with(dry_run=False)


def test_clean_aborts_before_removing_anything_when_docker_is_unreachable(monkeypatch):
  workspace = _workspace('ws', 'https://example.test/ws.git', is_clean=True)
  monkeypatch.setattr(clean.Workspace, 'all', MagicMock(return_value=[workspace]))

  def unreachable():
    raise RuntimeError('docker ps failed: cannot connect')

  monkeypatch.setattr(clean, 'running_mounts', unreachable)

  assert clean.clean_workspaces() == 1

  workspace.remove.assert_not_called()


def test_dry_run_does_not_create_a_workspace_lock(monkeypatch):
  workspace = clean.Workspace.create('dry', (), clean.Isolation.UNBOXED)
  monkeypatch.setattr(repo_type, 'clean_shared', MagicMock())
  monkeypatch.setattr(clean, 'clean_runtime_bundles', MagicMock(return_value=(0, 0)))
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: ())

  assert clean.clean_workspaces(dry_run=True, names=['dry']) == 0
  assert not workspace.lockfile.exists()


def test_force_removes_an_explicit_unrecognized_workspace_without_reading_it(monkeypatch, tmp_path):
  path = tmp_path / 'workspaces' / 'old'
  path.mkdir(parents=True)
  (path / 'unknown').write_text('{}')
  monkeypatch.setattr(
    clean.Workspace,
    'open',
    MagicMock(side_effect=clean.UnrecognizedWorkspaceRecord('unrecognized')),
  )
  monkeypatch.setattr(clean, 'workspace_dir', lambda _name: path)
  monkeypatch.setattr(clean, 'running_mounts', lambda: set())
  monkeypatch.setattr(clean, 'hold_workspace_removal', lambda *_args: contextlib.nullcontext())
  removed = MagicMock(side_effect=shutil.rmtree)
  monkeypatch.setattr(clean, 'remove_workspace_path', removed)
  monkeypatch.setattr(clean.Workspace, 'all', MagicMock(return_value=[]))
  monkeypatch.setattr(repo_type, 'clean_shared', MagicMock())
  monkeypatch.setattr(clean, 'clean_runtime_bundles', MagicMock(return_value=(0, 0)))
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: ())

  assert clean.clean_workspaces(force=True, names=['old']) == 0
  removed.assert_called_once_with(path)


@pytest.mark.parametrize('names', [('first',), ('second',), ('first', 'second')])
@pytest.mark.parametrize('dry_run', [False, True])
def test_clean_dispatches_to_each_installed_harness(monkeypatch, names, dry_run):
  harnesses = {name: MagicMock(spec=SessionHarness) for name in names}
  resolver = MagicMock(side_effect=harnesses.__getitem__)
  monkeypatch.setattr(clean.Workspace, 'all', list)
  monkeypatch.setattr(repo_type, 'clean_shared', MagicMock())
  monkeypatch.setattr(clean, 'clean_runtime_bundles', MagicMock(return_value=(0, 0)))
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: names)
  monkeypatch.setattr(clean, 'get_harness', resolver)

  assert clean.clean_workspaces(dry_run=dry_run) == 0
  assert [call.args[0] for call in resolver.call_args_list] == list(names)
  for harness in harnesses.values():
    harness.clean_cache.assert_called_once_with(dry_run=dry_run)


def test_importing_clean_loads_no_harness():
  probe = (
    'import sys; import ride.clean; '
    'assert "bro.claude.claude_release" not in sys.modules; '
    'assert "bro.claude.harness" not in sys.modules; '
    'assert "bro.native.harness" not in sys.modules'
  )
  subprocess.run([sys.executable, '-c', probe], check=True, capture_output=True, text=True)


@pytest.mark.parametrize(
  'record',
  [
    '{',
    '[]',
    '{}',
    '{"isolation":"boxed","repo":"/repo","branch":"work","throwaway":false,"tree":null}',
    '{"isolation":"boxed","attachments":[{"type":"uninstalled","name":"data"}],"throwaway":false,"tree":null}',
    None,
    False,
  ],
)
def test_unreadable_records_are_named_listed_retained_and_force_removed(
  record,
  monkeypatch,
  tmp_path,
  capsys,
  caplog,
):
  import ride.listing as listing
  import ride.workspace.model as model
  from bro.workspace.paths import workspace_dir
  from ride.repository import repositories_dir
  from ride.workspace.model import UnrecognisedWorkspace

  path = workspace_dir('unreadable')
  path.mkdir(parents=True)
  if record is None:
    (path / 'workspace.json').mkdir()
  elif record is not False:
    (path / 'workspace.json').write_text(record)
  mirror = repositories_dir() / 'retained-mirror'
  mirror.mkdir(parents=True)
  monkeypatch.setattr(clean, 'running_mounts', lambda: set())
  monkeypatch.setattr(clean, 'clean_controls', lambda **kwargs: (0, 0))
  monkeypatch.setattr(clean, 'clean_runtime_bundles', lambda **kwargs: (0, 0))
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: ())
  monkeypatch.setattr(model, '_cleanup_image', lambda: None)

  with pytest.raises(
    clean.UnrecognizedWorkspaceRecord, match='ride clean --force unreadable'
  ) as caught:
    Workspace.open('unreadable')
  records = Workspace.all()
  assert len(records) == 1 and isinstance(records[0], UnrecognisedWorkspace)
  assert listing.list_workspaces() == 0
  assert 'unrecognised' in capsys.readouterr().out
  assert str(caught.value) in caplog.text
  external = tmp_path / 'external'
  external.mkdir()
  owner = Workspace.create('owner', (), Isolation.UNBOXED, tree=external)
  assert owner.tree == external
  with pytest.raises(ValueError, match='already recorded'):
    Workspace.create('other', (), Isolation.UNBOXED, tree=external)
  assert clean.clean_workspaces() == 0
  assert path.is_dir() and mirror.is_dir()
  with pytest.raises(clean.UnrecognizedWorkspaceRecord, match='ride clean --force unreadable'):
    clean.clean_workspaces(names=['unreadable'])
  assert clean.clean_workspaces(force=True, names=['unreadable']) == 0
  assert not path.exists()


@pytest.fixture
def workspace_cleanup_only(monkeypatch):
  monkeypatch.setattr(clean, 'installed_attachment_types', lambda: ())
  monkeypatch.setattr(clean, 'clean_controls', lambda **_kwargs: (0, 0))
  monkeypatch.setattr(clean, 'clean_runtime_bundles', lambda **_kwargs: (0, 0))
  monkeypatch.setattr(clean, 'installed_harness_names', lambda: ())


def test_dry_run_does_not_create_an_absent_workspace_namespace(workspace_cleanup_only):
  assert not workspaces_dir().exists()
  assert clean.clean_workspaces(dry_run=True) == 0
  assert not workspaces_dir().exists()


@pytest.mark.parametrize('when', ['before-lock', 'at-publication'])
def test_clean_cannot_claim_a_workspace_during_creation(
  when, workspace_cleanup_only, monkeypatch, caplog
):
  blocked = threading.Semaphore(0)
  flock = fcntl.flock
  write_metadata = model.write_metadata
  rename = Path.rename

  def observe_lock(file, operation):
    if operation == fcntl.LOCK_EX and Path(file.name) == workspaces_dir() / '.lock':
      try:
        flock(file, operation | fcntl.LOCK_NB)
      except BlockingIOError:
        blocked.release()
      else:
        return
    flock(file, operation)

  def competing_start():
    workspace = Workspace.ensure('new', (), Isolation.UNBOXED)
    with pytest.raises(SessionBusy):
      with workspace.hold_session_lock():
        pytest.fail('a competing start claimed the newly published workspace')

  monkeypatch.setattr(fcntl, 'flock', observe_lock)
  with ThreadPoolExecutor(max_workers=2) as pool:
    clean_result = None
    start_result = None

    def before_lock(path, metadata):
      nonlocal clean_result, start_result
      assert path.is_dir()
      assert Workspace.all() == []
      with pytest.raises(WorkspaceNotFound):
        Workspace.open('new')
      if when == 'before-lock':
        clean_result = pool.submit(clean.clean_workspaces, force=True)
        start_result = pool.submit(competing_start)
        assert blocked.acquire(timeout=10), 'a contender did not reach the held namespace lock'
        assert blocked.acquire(timeout=10), 'the other contender did not reach the namespace lock'
        assert path.is_dir()
      write_metadata(path, metadata)

    def at_publication(staged, destination):
      nonlocal clean_result
      result = rename(staged, destination)
      workspace = Workspace.open('new')
      assert workspace.path == destination
      with pytest.raises(WorkspaceActive):
        with model.hold_workspace_removal(destination, set()):
          pytest.fail('the published directory was unlocked at rename')
      if when == 'at-publication':
        clean_result = pool.submit(clean.clean_workspaces, force=True)
        assert blocked.acquire(timeout=10), 'clean did not reach the held namespace lock'
      return result

    monkeypatch.setattr(model, 'write_metadata', before_lock)
    monkeypatch.setattr(Path, 'rename', at_publication)
    with Workspace.create_locked('new', (), Isolation.UNBOXED) as workspace:
      assert clean_result is not None and clean_result.result(timeout=10) == 0
      if start_result is not None:
        start_result.result(timeout=10)
      assert workspace.is_active(set())
      assert not workspace.resume_file.exists()

    assert not workspace.is_active(set())
  if when == 'at-publication':
    assert 'skip new: active session' in caplog.text


@pytest.mark.parametrize('when', ['before-record', 'before-publication'])
def test_clean_removes_staging_left_by_a_killed_launcher(when, workspace_cleanup_only):
  source = """
import sys
from pathlib import Path
from ride.workspace import model
from ride.workspace.metadata import Isolation


def pause(path):
  print(path, flush=True)
  input()


if sys.argv[1] == 'before-record':
  model.write_metadata = lambda path, _metadata: pause(path)
else:
  Path.rename = lambda path, _destination: pause(path)
with model.Workspace.create_locked('interrupted', (), Isolation.UNBOXED):
  raise AssertionError('the launcher was not killed')
"""
  with (
    subprocess.Popen(
      [sys.executable, '-c', source, when], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as launcher,
    contextlib.ExitStack() as terminate,
  ):
    terminate.callback(launcher.kill)
    assert launcher.stdout is not None
    assert select.select([launcher.stdout], [], [], 10)[0], 'launcher did not reach the stop point'
    ready = launcher.stdout.readline().strip()
    assert ready, 'launcher exited without reaching the stop point'
    staged = Path(ready)
    assert staged.is_dir()
    assert any(staged.iterdir()) == (when == 'before-publication')
    launcher.kill()
    assert launcher.wait(timeout=10) == -signal.SIGKILL

  unrelated = workspaces_dir() / '.unrelated'
  unrelated.mkdir()
  assert Workspace.all() == []
  assert clean.clean_workspaces(dry_run=True) == 0
  assert staged.is_dir()
  assert clean.clean_workspaces() == 0
  assert not staged.exists()
  assert unrelated.is_dir()
