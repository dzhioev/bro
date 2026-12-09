import contextlib
import fcntl
import os
import subprocess
import sys

import pytest

from bro.workspace.paths import workspaces_dir
from ride.repo_attachment import repository_attachment
from ride.repository import Repository
from ride.workspace import model
from ride.workspace.metadata import Isolation
from ride.workspace.model import (
  AttachmentMismatch,
  BoxedWorkspace,
  IsolationMismatch,
  UnboxedWorkspace,
  Workspace,
  WorkspaceExists,
)


class _FakeProc:
  def __init__(self, returncode=0, stdout='', stderr: str | bytes = ''):
    self.returncode = returncode
    self.stdout = stdout
    self.stderr = stderr


def _worktree(name: str, project) -> Workspace:
  return Workspace.create(name, (repository_attachment(project, name),), Isolation.UNBOXED)


def _container(name: str, project) -> Workspace:
  return Workspace.create(name, (repository_attachment(project, name),), Isolation.BOXED)


class TestCleanupImage:
  def test_prefers_current_tag_when_present(self, monkeypatch):
    monkeypatch.setattr(model, 'runtime_image_tag', lambda: 'example/session:cur')
    monkeypatch.setattr(model.subprocess, 'run', lambda *a, **k: _FakeProc(returncode=0))
    assert model._cleanup_image() == 'example/session:cur'

  def test_falls_back_to_an_image_from_the_same_repository(self, monkeypatch):
    monkeypatch.setattr(model, 'runtime_image_tag', lambda: 'example/session:cur')

    def fake_run(argv, *a, **k):
      if argv[1] == 'image':  # docker image inspect -> miss
        return _FakeProc(returncode=1)
      return _FakeProc(returncode=0, stdout='example/session:<none>\nexample/session:abc123\n')

    monkeypatch.setattr(model.subprocess, 'run', fake_run)
    assert model._cleanup_image() == 'example/session:abc123'

  def test_none_when_no_image(self, monkeypatch):
    monkeypatch.setattr(model, 'runtime_image_tag', lambda: 'example/session:cur')

    def fake_run(argv, *a, **k):
      if argv[1] == 'image':
        return _FakeProc(returncode=1)
      return _FakeProc(returncode=0, stdout='')

    monkeypatch.setattr(model.subprocess, 'run', fake_run)
    assert model._cleanup_image() is None


class TestRemoveContainerDir:
  def test_plain_rmtree_when_host_owned(self, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(model.shutil, 'rmtree', lambda p: calls.append(p))
    monkeypatch.setattr(
      model.subprocess, 'run', lambda *a, **k: pytest.fail('docker must not be invoked')
    )
    model._remove_container_dir(tmp_path / 'ws', image='example/session:x')
    assert calls == [tmp_path / 'ws']

  def test_missing_dir_is_noop(self, monkeypatch, tmp_path):
    def boom(_):
      raise FileNotFoundError

    monkeypatch.setattr(model.shutil, 'rmtree', boom)
    monkeypatch.setattr(
      model.subprocess, 'run', lambda *a, **k: pytest.fail('docker must not be invoked')
    )
    model._remove_container_dir(tmp_path / 'gone', image='example/session:x')

  def test_escalates_to_root_container_on_eperm(self, monkeypatch, tmp_path):
    def boom(_):
      raise PermissionError

    monkeypatch.setattr(model.shutil, 'rmtree', boom)
    seen = {}

    def fake_run(argv, *a, **k):
      seen['argv'] = argv
      return _FakeProc(returncode=0)

    monkeypatch.setattr(model.subprocess, 'run', fake_run)
    target = tmp_path / 'ws'  # never created -> path.exists() is False afterwards
    model._remove_container_dir(target, image='example/session:x')
    argv = seen['argv']
    assert argv[:5] == ['docker', 'run', '--rm', '-u', '0']
    assert '--entrypoint' in argv and argv[argv.index('--entrypoint') + 1] == 'rm'
    assert f'{tmp_path}:/target' in argv
    assert argv[-2:] == ['-rf', f'/target/{target.name}']

  def test_raises_when_no_image_available(self, monkeypatch, tmp_path):
    def boom(_):
      raise PermissionError

    monkeypatch.setattr(model.shutil, 'rmtree', boom)
    with pytest.raises(RuntimeError, match='no session image'):
      model._remove_container_dir(tmp_path / 'ws', image=None)

  def test_raises_when_docker_rm_fails(self, monkeypatch, tmp_path):
    def boom(_):
      raise PermissionError

    monkeypatch.setattr(model.shutil, 'rmtree', boom)
    monkeypatch.setattr(
      model.subprocess, 'run', lambda *a, **k: _FakeProc(returncode=1, stderr='denied')
    )
    with pytest.raises(RuntimeError, match='docker rm failed: denied'):
      model._remove_container_dir(tmp_path / 'ws', image='example/session:x')

  def test_raises_when_dir_survives_docker_rm(self, monkeypatch, tmp_path):
    def boom(_):
      raise PermissionError

    monkeypatch.setattr(model.shutil, 'rmtree', boom)
    monkeypatch.setattr(model.subprocess, 'run', lambda *a, **k: _FakeProc(returncode=0))
    survivor = tmp_path / 'ws'
    survivor.mkdir()  # still present after the mocked docker rm
    with pytest.raises(RuntimeError, match='still present'):
      model._remove_container_dir(survivor, image='example/session:x')


class TestBoxedWorkspaceRemove:
  def test_removes_the_whole_workspace_dir_with_the_cleanup_image(self, monkeypatch, tmp_path):
    monkeypatch.setattr(model, '_cleanup_image', lambda: 'example/session:img')
    removed = {}
    monkeypatch.setattr(
      model,
      '_remove_container_dir',
      lambda path, image: removed.update(path=path, image=image),
    )
    workspace = _container('ws', tmp_path)
    workspace.record_session_end(0)
    workspace.remove()
    assert removed == {'path': workspace.path, 'image': 'example/session:img'}


class TestUnboxedWorkspaceRemove:
  def test_removes_the_workspace_directory(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.tree.mkdir(parents=True)
    (workspace.tree / 'result').write_text('done')
    workspace.record_session_end(0)
    workspace.remove()
    assert not workspace.path.exists()


class TestSessionEndRecord:
  def test_record_and_clear_round_trip(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.record_session_end(0)
    assert (workspace.path / 'exit').read_text() == '0'
    workspace.clear_session_end()
    assert not (workspace.path / 'exit').exists()

  def test_clear_of_an_absent_record_is_a_noop(self, tmp_path):
    _worktree('ws', tmp_path).clear_session_end()

  def test_a_kill_is_recorded_without_a_code(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.record_session_end(None)
    assert (workspace.path / 'exit').read_text() == 'killed'


class TestIsClean:
  def test_clean_after_a_recorded_clean_exit(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.record_session_end(0)
    assert workspace.is_clean() == (True, [])

  def test_not_clean_without_a_record(self, tmp_path):
    assert _worktree('ws', tmp_path).is_clean() == (False, ['no recorded session end'])

  def test_not_clean_after_a_failed_session(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.record_session_end(3)
    assert workspace.is_clean() == (False, ['last session exited with code 3'])

  def test_not_clean_after_a_killed_session(self, tmp_path):
    workspace = _worktree('ws', tmp_path)
    workspace.record_session_end(None)
    assert workspace.is_clean() == (False, ['last session was killed'])

  def test_not_clean_when_the_attachment_no_longer_resolves(self, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    workspace = _worktree('ws', repo)
    workspace.record_session_end(0)
    repo.rmdir()
    assert workspace.is_clean() == (False, [f'attached repository no longer exists: {repo}'])


class TestSessionLock:
  def test_idle_workspace_is_inactive(self, tmp_path):
    assert _worktree('feat', tmp_path).is_active(set()) is False

  def test_held_lock_reads_as_active(self, tmp_path):
    workspace = _worktree('feat', tmp_path)
    with workspace.hold_session_lock():
      assert workspace.is_active(set()) is True
      assert workspace.lockfile.read_text() == str(os.getpid())
    assert workspace.is_active(set()) is False

  def test_a_second_holder_is_refused(self, tmp_path):
    workspace = _worktree('feat', tmp_path)
    with workspace.hold_session_lock():
      with pytest.raises(model.SessionBusy, match=f'feat.*pid {os.getpid()}'):
        with Workspace.open('feat').hold_session_lock():
          pass

  def test_the_lock_dies_with_its_holder(self, tmp_path):
    # flock releases on process death, so a killed session leaves nothing stale
    workspace = _worktree('feat', tmp_path)
    holder = subprocess.Popen(
      [
        sys.executable,
        '-c',
        'import fcntl,sys,time\n'
        'handle = open(sys.argv[1], "w")\n'
        'fcntl.flock(handle, fcntl.LOCK_EX)\n'
        'print("held", flush=True)\n'
        'time.sleep(60)\n',
        str(workspace.lockfile),
      ],
      stdout=subprocess.PIPE,
      text=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == 'held'
    assert workspace.is_active(set()) is True
    holder.kill()
    holder.wait()
    assert workspace.is_active(set()) is False

  def test_container_active_when_its_tree_is_mounted(self, tmp_path):
    # a running container counts even with no launcher holding the lock
    workspace = _container('feat', tmp_path)
    assert workspace.is_active({str(workspace.tree)}) is True
    assert workspace.is_active(set()) is False

  def test_removal_claim_refuses_a_held_session_lock(self, tmp_path):
    workspace = _worktree('feat', tmp_path)
    with workspace.hold_session_lock():
      with pytest.raises(model.WorkspaceActive):
        with model.hold_workspace_removal(workspace.path, set()):
          pass

  def test_removal_claim_blocks_a_concurrent_session_start(self, tmp_path):
    workspace = _worktree('feat', tmp_path)
    with model.hold_workspace_removal(workspace.path, set()):
      with pytest.raises(model.SessionBusy):
        with workspace.hold_session_lock():
          pass

  def test_removal_claim_refuses_a_running_container_mount(self, tmp_path):
    workspace = _container('feat', tmp_path)
    with pytest.raises(model.WorkspaceActive):
      with model.hold_workspace_removal(workspace.path, {str(workspace.tree)}):
        pass


@pytest.mark.parametrize('claim', ['start', 'clean'])
def test_claim_refuses_an_open_lock_from_a_removed_namesake(claim, monkeypatch):
  previous = Workspace.create('reused', (), Isolation.UNBOXED)
  previous.tree.mkdir()
  flock = fcntl.flock
  with contextlib.ExitStack() as lifetime:
    replacing = False

    def replace_before_flock(handle, operation):
      nonlocal replacing
      if not replacing:
        assert operation == fcntl.LOCK_EX | fcntl.LOCK_NB
        assert os.path.samestat(previous.lockfile.stat(), os.fstat(handle.fileno()))
        replacing = True
        with model.hold_workspace_removal(previous.path, set()):
          previous.remove()
        replacement = lifetime.enter_context(
          Workspace.create_locked('reused', (), Isolation.UNBOXED)
        )
        assert not os.path.samestat(replacement.lockfile.stat(), os.fstat(handle.fileno()))
      flock(handle, operation)

    monkeypatch.setattr(fcntl, 'flock', replace_before_flock)
    context = (
      previous.hold_session_lock()
      if claim == 'start'
      else model.hold_workspace_removal(previous.path, set())
    )
    with pytest.raises(model.WorkspaceChanged, match='reused.*changed while taking its lock'):
      with context:
        pytest.fail('a lock from the removed workspace authorized access to its replacement')
    assert Workspace.open('reused').is_active(set())


def test_locked_creation_refuses_an_existing_workspace_and_leaves_no_staging_directory(tmp_path):
  attachment = repository_attachment(tmp_path, 'existing')
  original = Workspace.create('existing', (attachment,), Isolation.UNBOXED)
  contents = set(workspaces_dir().iterdir())

  with pytest.raises(WorkspaceExists, match='workspace existing exists'):
    with Workspace.create_locked('existing', (), Isolation.UNBOXED):
      pytest.fail('creation reused an existing workspace')

  assert set(workspaces_dir().iterdir()) == contents
  assert Workspace.open('existing').attachments == (attachment,)
  assert not original.lockfile.exists()


def test_locked_creation_refuses_to_replace_an_occupied_name_without_metadata():
  path = workspaces_dir() / 'occupied'
  path.mkdir(parents=True)

  with pytest.raises(WorkspaceExists):
    with Workspace.create_locked('occupied', (), Isolation.UNBOXED):
      pytest.fail('creation replaced an occupied name')

  assert path.is_dir() and not list(path.iterdir())
  assert not [entry for entry in workspaces_dir().iterdir() if entry != path and entry.is_dir()]


def test_locked_creation_keeps_the_lock_until_the_caller_removes_the_workspace():
  with Workspace.create_locked('abandoned', (), Isolation.UNBOXED) as workspace:
    assert Workspace.open('abandoned').metadata == workspace.metadata
    with pytest.raises(model.SessionBusy):
      with Workspace.ensure('abandoned', (), Isolation.UNBOXED).hold_session_lock():
        pytest.fail('a second session took the new workspace')
    workspace.remove()

  assert not workspace.path.exists()


class TestExternalTreeWorkspace:
  def test_records_and_returns_the_existing_tree(self, tmp_path):
    tree = tmp_path / 'task'
    tree.mkdir()
    workspace = Workspace.create('external', (), Isolation.UNBOXED, tree=tree)
    assert workspace.metadata.tree == str(tree.resolve())
    assert workspace.tree == tree.resolve()

  def test_requires_an_existing_directory_outside_the_runtime_root(self, tmp_path):
    missing = tmp_path / 'missing'
    with pytest.raises(ValueError, match='not an existing directory'):
      Workspace.create('missing', (), Isolation.UNBOXED, tree=missing)
    inside = workspaces_dir().parent / 'task'
    inside.mkdir(parents=True)
    with pytest.raises(ValueError, match='outside the runtime root'):
      Workspace.create('inside', (), Isolation.UNBOXED, tree=inside)

  def test_requires_detached_unboxed_isolation(self, tmp_path):
    tree = tmp_path / 'task'
    tree.mkdir()
    with pytest.raises(ValueError, match='requires --unboxed'):
      Workspace.create('boxed', (), Isolation.BOXED, tree=tree)
    with pytest.raises(ValueError, match='external tree requires a detached workspace'):
      Workspace.create(
        'attached', (repository_attachment(tmp_path, 'attached'),), Isolation.UNBOXED, tree=tree
      )

  def test_one_workspace_at_a_time_records_a_tree(self, tmp_path):
    tree = tmp_path / 'task'
    tree.mkdir()
    Workspace.create('first', (), Isolation.UNBOXED, tree=tree)
    with pytest.raises(ValueError, match="already recorded by workspace 'first'"):
      Workspace.create('second', (), Isolation.UNBOXED, tree=tree)

  def test_resume_shape_refuses_a_missing_tree(self, tmp_path):
    tree = tmp_path / 'task'
    tree.mkdir()
    Workspace.create('external', (), Isolation.UNBOXED, tree=tree)
    tree.rmdir()
    with pytest.raises(ValueError, match='not an existing directory'):
      Workspace.ensure('external', (), Isolation.UNBOXED, tree=tree)

  def test_clean_uses_the_last_session_exit_and_removal_keeps_the_tree(self, tmp_path):
    tree = tmp_path / 'task'
    tree.mkdir()
    (tree / 'result').write_text('kept')
    workspace = Workspace.create('external', (), Isolation.UNBOXED, tree=tree)
    assert workspace.is_clean() == (False, ['no recorded session end'])
    workspace.record_session_end(0)
    assert workspace.is_clean() == (True, [])
    workspace.remove(force=True)
    assert tree.joinpath('result').read_text() == 'kept'
    assert not workspace.path.exists()


class TestDetachedWorkspace:
  def test_metadata_omits_attachments_when_detached(self):
    workspace = Workspace.create('detached', (), Isolation.BOXED)
    assert workspace.metadata.dump() == {
      'isolation': 'boxed',
      'throwaway': False,
      'tree': None,
    }
    assert not workspace.attachments

  def test_clean_means_the_tree_is_empty(self):
    workspace = Workspace.create('detached', (), Isolation.UNBOXED)
    assert workspace.is_clean() == (True, [])
    workspace.tree.mkdir()
    (workspace.tree / 'result').write_text('x')
    assert workspace.is_clean() == (False, ['detached workspace tree is not empty'])

  def test_url_attachment_is_recorded_as_the_url(self, tmp_path):
    repository = Repository('https://example.test/owner/repo.git', tmp_path / 'mirror', 'abc')
    workspace = Workspace.create(
      'remote', (repository_attachment(repository, 'remote'),), Isolation.BOXED
    )
    assert workspace.attachments[0].fields['repo'] == repository.identity
    assert workspace.metadata.dump()['attachments'][0]['repo'] == repository.identity
    assert (
      Workspace.ensure('remote', (repository_attachment(repository, 'remote'),), Isolation.BOXED)
      .attachments[0]
      .fields['repo']
      == repository.identity
    )

  def test_existing_workspace_refuses_a_different_attachment(self, tmp_path):
    Workspace.create('ws', (repository_attachment(tmp_path, 'ws'),), Isolation.BOXED)
    with pytest.raises(AttachmentMismatch, match='different attachments'):
      Workspace.ensure('ws', (), Isolation.BOXED)

  def test_missing_attachment_requires_force_to_remove(self, monkeypatch, tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    workspace = Workspace.create('ws', (repository_attachment(repo, 'ws'),), Isolation.BOXED)
    repo.rmdir()
    monkeypatch.setattr(model, '_cleanup_image', lambda: None)
    with pytest.raises(RuntimeError, match='no longer exists.*--force'):
      workspace.remove()
    workspace.remove(force=True)
    assert not workspace.path.exists()


class TestKindsAndEnumeration:
  def test_open_reads_the_recorded_kind(self, tmp_path):
    _worktree('h', tmp_path)
    _container('c', tmp_path)
    assert isinstance(Workspace.open('h'), UnboxedWorkspace)
    assert isinstance(Workspace.open('c'), BoxedWorkspace)

  def test_open_raises_for_an_unknown_name(self, tmp_path):
    with pytest.raises(ValueError, match='^workspace not found: gone$'):
      Workspace.open('gone')

  def test_open_refuses_a_record_outside_the_current_shape(self):
    workspace = workspaces_dir() / 'old'
    workspace.mkdir(parents=True)
    (workspace / 'workspace.json').write_text('{"unexpected":true}')

    with pytest.raises(
      ValueError,
      match=r"workspace 'old' has an unrecognised record.*ride clean --force old",
    ):
      Workspace.open('old')

  def test_ensure_refuses_a_nonempty_directory_without_a_current_record(self):
    workspace = workspaces_dir() / 'old'
    workspace.mkdir(parents=True)
    (workspace / 'unknown').write_text('{}')

    with pytest.raises(
      ValueError,
      match=r"workspace 'old' has an unrecognised record.*ride clean --force old",
    ):
      Workspace.ensure('old', (), Isolation.BOXED)

  def test_create_records_kind_branch_and_throwaway(self, tmp_path):
    workspace = Workspace.create(
      'ws', (repository_attachment(tmp_path, 'ws'),), Isolation.BOXED, throwaway=True
    )
    reopened = Workspace.open('ws')
    assert reopened.metadata == workspace.metadata
    assert reopened.metadata.isolation is Isolation.BOXED
    assert reopened.attachments[0].fields['branch'] == 'workspace-ws'
    assert reopened.metadata.throwaway is True

  def test_ensure_returns_the_existing_workspace_of_the_same_kind(self, tmp_path):
    created = _container('ws', tmp_path)
    assert (
      Workspace.ensure('ws', (repository_attachment(tmp_path, 'ws'),), Isolation.BOXED).path
      == created.path
    )

  def test_ensure_refuses_the_other_kind(self, tmp_path):
    _container('ws', tmp_path)
    with pytest.raises(IsolationMismatch, match='is boxed, not unboxed'):
      Workspace.ensure('ws', (repository_attachment(tmp_path, 'ws'),), Isolation.UNBOXED)

  def test_all_enumerates_one_namespace(self, tmp_path):
    _worktree('h1', tmp_path)
    _worktree('h2', tmp_path)
    _container('c1', tmp_path)
    listed = {
      workspace.name: workspace.isolation
      for workspace in Workspace.all()
      if isinstance(workspace, Workspace)
    }
    assert listed == {
      'h1': Isolation.UNBOXED,
      'h2': Isolation.UNBOXED,
      'c1': Isolation.BOXED,
    }

  def test_all_marks_a_directory_without_a_record(self, tmp_path):
    _worktree('h1', tmp_path)
    (workspaces_dir() / 'leftover').mkdir()
    from ride.workspace.model import UnrecognisedWorkspace

    assert isinstance(Workspace.all()[1], UnrecognisedWorkspace)

  def test_all_ignores_a_directory_whose_name_is_no_workspace_name(self, tmp_path):
    _worktree('h1', tmp_path)
    (workspaces_dir() / 'ride-\nstray prompt text').mkdir()
    assert [workspace.name for workspace in Workspace.all()] == ['h1']


def test_detached_workspace_refuses_a_preparation_base():
  workspace = Workspace.create('detached-base', (), Isolation.UNBOXED)
  with pytest.raises(ValueError, match='detached workspace has no attachment base'):
    workspace.prepare('unexpected-base')
  assert not workspace.tree.exists()
