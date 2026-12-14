"""Launcher-side storage and placement of content-addressed artifact bytes."""

import contextlib
import errno
import fcntl
import os
import shutil
import stat
from collections.abc import Generator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from bro.artifact import digest_path, split_ref
from bro.base import log
from bro.base.lulid import lulid
from bro.broker import job
from bro.mission_types import ArtifactDenied
from bro.workspace.paths import CONTAINER_MINT_DIR, artifacts_dir, workspace_dir

# Linux's file extent clone ioctl; an unsupported filesystem can still copy.
_FICLONE = 0x40049409


def store_dir(ride: str) -> Path:
  """The ride's artifact store directory."""
  return artifacts_dir() / ride


def view_dir(ride: str, peer_workspace: str) -> Path:
  """a peer's view directory inside the ride store."""
  return store_dir(ride) / 'shared' / peer_workspace


def view_mount(ride: str, peer_workspace: str, container_path: PurePosixPath) -> str:
  """a peer's read-only view bind mount, as a docker mount spec."""
  return f'{view_dir(ride, peer_workspace)}:{container_path}:ro'


def mint_dir(ride: str, peer_workspace: str) -> Path:
  """a workspace's writable mint directory inside the ride store."""
  return store_dir(ride) / 'mint' / peer_workspace


def mint_mount(ride: str, peer_workspace: str) -> str:
  """a workspace's read-write mint bind mount, as a docker mount spec."""
  return f'{mint_dir(ride, peer_workspace)}:{CONTAINER_MINT_DIR}'


@contextlib.contextmanager
def _directory_below(root: int, components: Sequence[str]) -> Generator[int]:
  descriptor = os.dup(root)
  try:
    for component in components:
      child = os.open(
        component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor
      )
      os.close(descriptor)
      descriptor = child
    yield descriptor
  finally:
    os.close(descriptor)


def _remove_store(root: Path) -> None:
  with _descriptor(root.parent, os.O_RDONLY | os.O_DIRECTORY) as directory:
    pending: list[tuple[tuple[str, ...], bool]] = [((root.name,), False)]
    while pending:
      components, visited = pending.pop()
      with _directory_below(directory, components[:-1]) as parent:
        name = components[-1]
        if not stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
          os.unlink(name, dir_fd=parent)
        elif visited:
          os.rmdir(name, dir_fd=parent)
        else:
          os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)
          with _descriptor(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, parent=parent
          ) as source:
            names = os.listdir(source)
          pending.append((components, True))
          pending.extend(((*components, child), False) for child in names)


class _SymbolicLink(ValueError):
  def __init__(self, component: str):
    self.component = component
    super().__init__(f'crosses a symbolic link at {component!r}')


@contextlib.contextmanager
def _descriptor(path: str | Path, flags: int, *, parent: int | None = None) -> Generator[int]:
  descriptor = os.open(path, flags | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
  try:
    yield descriptor
  finally:
    os.close(descriptor)


def _open_component(
  stack: contextlib.ExitStack, parent: int, component: str, *, directory: bool
) -> int:
  flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else 0)
  try:
    return stack.enter_context(_descriptor(component, flags, parent=parent))
  except OSError as error:
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
      if stat.S_ISLNK(os.stat(component, dir_fd=parent, follow_symlinks=False).st_mode):
        raise _SymbolicLink(component) from None
    raise


@contextlib.contextmanager
def _open_source(
  root: Path, components: Sequence[str], *, file_only: bool = False
) -> Generator[int]:
  """open below a host-named root, with no link traversal in `components`."""
  for component in components:
    if component in ('', '.', '..') or '/' in component or '\0' in component:
      raise ValueError(f'invalid path component {component!r}')
  with contextlib.ExitStack() as stack:
    descriptor = stack.enter_context(_descriptor(root, os.O_RDONLY | os.O_DIRECTORY))
    for index, component in enumerate(components):
      descriptor = _open_component(
        stack, descriptor, component, directory=index < len(components) - 1
      )
    mode = os.fstat(descriptor).st_mode
    if not stat.S_ISREG(mode) and (file_only or not stat.S_ISDIR(mode)):
      raise ValueError(
        'source is not a regular file' if file_only else 'source is not a file or directory'
      )
    yield descriptor


def _clone_or_copy_file(source: int, destination: Path) -> int:
  with os.fdopen(os.dup(source), 'rb') as source_file, destination.open('wb') as destination_file:
    source_file.seek(0)
    try:
      fcntl.ioctl(destination_file.fileno(), _FICLONE, source_file.fileno())
    except OSError:
      shutil.copyfileobj(source_file, destination_file)
  executable = os.fstat(source).st_mode & 0o111 != 0
  destination.chmod(0o755 if executable else 0o644)
  return destination.stat().st_size


def _copy_descriptor(source: int, destination: Path, prefix: str) -> int:
  mode = os.fstat(source).st_mode
  if stat.S_ISREG(mode):
    return _clone_or_copy_file(source, destination)
  if not stat.S_ISDIR(mode):
    raise ValueError(f'unsupported entry type at {prefix.rstrip("/")}')
  total = 0
  destination.mkdir(mode=0o755)
  destination.chmod(0o755)
  with os.scandir(source) as entries:
    names = sorted(entry.name for entry in entries)
  for name in names:
    target = destination / name
    inner = f'{prefix}{name}'
    if stat.S_ISLNK(os.stat(name, dir_fd=source, follow_symlinks=False).st_mode):
      os.symlink(os.readlink(name, dir_fd=source), target)
    else:
      with contextlib.ExitStack() as stack:
        descriptor = _open_component(stack, source, name, directory=False)
        total += _copy_descriptor(descriptor, target, f'{inner}/')
  return total


def _private_copy(source: Path | int, destination: Path, prefix: str = '') -> int:
  """copy from opened descriptors, returning the private copy's file bytes."""
  if isinstance(source, int):
    return _copy_descriptor(source, destination, prefix)
  with _descriptor(source, os.O_RDONLY) as descriptor:
    return _copy_descriptor(descriptor, destination, prefix)


def _publish_without_replacing(staging: Path, destination: Path) -> None:
  """move `staging` to `destination`, refusing if anything exists there at the
  moment of publication: a file is hard-linked into place and a directory
  claims its name with an exclusive `mkdir` before the rename."""
  try:
    if staging.is_dir():
      destination.mkdir()
      try:
        staging.rename(destination)
      except OSError:
        destination.rmdir()
        raise
    else:
      os.link(staging, destination)
  except FileExistsError:
    raise ArtifactDenied(f'{destination} already exists') from None
  except OSError:
    raise ArtifactDenied(f'cannot place {destination}') from None


@contextlib.contextmanager
def _staged(directory: Path) -> Generator[Path]:
  """a fresh staging path under `directory`, removed — file, symlink, or tree,
  never following a symlink — when the block ends; a stage the block renamed
  away is left alone."""
  staging = directory / f'.{lulid()}'
  try:
    yield staging
  finally:
    _remove_staged(staging)


def _remove_staged(staging: Path) -> None:
  if staging.is_dir() and not staging.is_symlink():
    shutil.rmtree(staging)
  else:
    staging.unlink(missing_ok=True)


def _link_tree(source: Path, destination: Path) -> None:
  """hardlink the file at `source` to `destination`, or rebuild the directory
  at `source` there with every file hardlinked."""
  if source.is_dir():
    shutil.copytree(source, destination, symlinks=True, copy_function=os.link)
  else:
    os.link(source, destination)


def _matches(entry: Path, digest: str) -> bool:
  if entry.is_symlink():
    return False
  try:
    return digest_path(entry) == digest
  except ValueError:
    return False


def _tree_components(tree_view: Path, path: str) -> list[str]:
  if not path.startswith('/'):
    raise ValueError(f'{path!r} must be an absolute path')
  components = path.split('/')[1:]
  root = list(tree_view.parts[1:])
  if components[: len(root)] != root or any(component in ('.', '..') for component in components):
    raise ValueError(f'{path!r} is outside the tree at {tree_view}')
  return [component for component in components[len(root) :] if component != '']


@dataclass(frozen=True)
class TreeSource:
  tree: Path
  tree_view: Path
  path: str


@dataclass(frozen=True)
class MintEntry:
  workspace: str
  entry: str


@dataclass(frozen=True)
class StagedArtifact:
  path: Path
  digest: str
  size: int
  directory: bool


class ArtifactBytes:
  def __init__(self, ride: str):
    self.ride = ride
    root = store_dir(ride)
    self._objects = root / 'objects'
    self._staging = root / 'staging' / lulid()
    self._views = root / 'shared'
    self._jobs = root / 'jobs'
    for directory in (self._objects, self._views, self._jobs):
      directory.mkdir(parents=True, exist_ok=True)
    self._staging.mkdir(parents=True)
    self._mint_directories: dict[str, Path] = {}

  def close(self) -> None:
    shutil.rmtree(self._staging)

  def view(self, workspace: str) -> Path:
    directory = view_dir(self.ride, workspace)
    directory.mkdir(exist_ok=True)
    return directory

  def provision_mint(self, workspace: str) -> Path:
    directory = mint_dir(self.ride, workspace)
    directory.mkdir(parents=True, exist_ok=True)
    self._mint_directories[workspace] = directory
    return directory

  def mint_directory(self, workspace: str) -> Path | None:
    return self._mint_directories.get(workspace)

  def job_run(self) -> Path:
    directory = self._jobs / lulid()
    directory.mkdir()
    return directory

  def record_job_status(self, directory: Path, status: dict[str, Any]) -> None:
    job.record_status(directory, status)

  def remove_job_run(self, directory: Path) -> None:
    job.remove_run(directory)

  def store(self, source: Path | TreeSource | MintEntry) -> StagedArtifact:
    with self._open(source) as descriptor, contextlib.ExitStack() as cleanup:
      staging = self._staging / lulid()
      cleanup.callback(_remove_staged, staging)
      size = _private_copy(descriptor, staging)
      staged = StagedArtifact(staging, digest_path(staging), size, staging.is_dir())
      cleanup.pop_all()
      return staged

  @contextlib.contextmanager
  def _open(self, source: Path | TreeSource | MintEntry) -> Generator[int]:
    if isinstance(source, TreeSource):
      path = source.path
      try:
        with _open_source(source.tree, _tree_components(source.tree_view, path)) as descriptor:
          yield descriptor
      except _SymbolicLink as error:
        raise ArtifactDenied(f'{path!r} crosses a symbolic link at {error.component!r}') from None
      except (FileNotFoundError, NotADirectoryError):
        raise ArtifactDenied(f'no file or directory at {path!r} in the tree') from None
      except (OSError, ValueError) as error:
        raise ArtifactDenied(str(error)) from None
    elif isinstance(source, MintEntry):
      directory = self.mint_directory(source.workspace)
      if directory is None:
        raise ArtifactDenied('no mint directory for this peer')
      entry = source.entry
      try:
        with _open_source(directory, [entry], file_only=True) as descriptor:
          yield descriptor
      except FileNotFoundError:
        raise ArtifactDenied(f'no entry {entry} in the mint directory') from None
      except (_SymbolicLink, ValueError):
        raise ArtifactDenied(f'entry {entry} is not a regular file') from None
      except OSError as error:
        if error.errno in (errno.ENXIO, errno.ENODEV):
          raise ArtifactDenied(f'entry {entry} is not a regular file') from None
        raise ArtifactDenied(str(error)) from None
    else:
      try:
        with _descriptor(source, os.O_RDONLY) as descriptor:
          mode = os.fstat(descriptor).st_mode
          if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ArtifactDenied(f'no file or directory at {str(source)!r}')
          yield descriptor
      except (FileNotFoundError, NotADirectoryError):
        raise ArtifactDenied(f'no file or directory at {str(source)!r}') from None
      except (OSError, ValueError) as error:
        raise ArtifactDenied(str(error)) from None

  def publish(self, staged: StagedArtifact) -> None:
    target = self.object_path(staged.digest)
    with contextlib.ExitStack() as cleanup:
      cleanup.callback(self.discard, staged)
      if target.exists():
        return
      if staged.directory:
        try:
          if any(staged.path.iterdir()):
            staged.path.rename(target)
          else:
            # A rename could replace another publisher's empty directory.
            mode = stat.S_IMODE(staged.path.stat().st_mode)
            target.mkdir(mode=mode)
            target.chmod(mode)
        except OSError as error:
          if (
            error.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR) or not target.exists()
          ):
            raise
      else:
        try:
          os.link(staged.path, target)
        except FileExistsError:
          pass

  def discard(self, staged: StagedArtifact) -> None:
    _remove_staged(staged.path)

  def object_path(self, digest: str) -> Path:
    return self._objects / digest

  def _placement(
    self, workspace: str, view: PurePosixPath | None, ref: str
  ) -> tuple[Path, str, Path]:
    if view is None:
      directory = workspace_dir(workspace) / 'artifacts'
      return directory / ref, str(directory / ref), directory.with_suffix('.lock')
    return self._views / workspace / ref, str(view / ref), self._views / f'.{workspace}.lock'

  def materialize(
    self, workspace: str, view: PurePosixPath | None, ref: str, *, checked: bool
  ) -> str:
    entry, path, lock = self._placement(workspace, view, ref)
    digest, _ = split_ref(ref)
    source = self.object_path(digest)
    if view is None:
      staging_directory = entry.parent

      def build(staging: Path) -> None:
        _private_copy(source, staging)
    else:
      if not (self._views / workspace).is_dir():
        raise RuntimeError(f'peer {workspace} has no artifact view directory')
      staging_directory = self._staging

      def build(staging: Path) -> None:
        _link_tree(source, staging)

    with lock.open('a') as handle:
      fcntl.flock(handle, fcntl.LOCK_EX)
      entry.parent.mkdir(parents=True, exist_ok=True)
      if not os.path.lexists(entry):
        with _staged(staging_directory) as staging:
          build(staging)
          staging.rename(entry)
      if checked and not _matches(entry, digest):
        with _staged(staging_directory) as staging, _staged(staging_directory) as discarded:
          build(staging)
          entry.rename(discarded)
          staging.rename(entry)
        if not _matches(entry, digest):
          raise RuntimeError(f'the stored content of {ref} no longer matches its digest')
    return path

  def locate(self, workspace: str, view: PurePosixPath | None, ref: str) -> str | None:
    entry, path, lock = self._placement(workspace, view, ref)
    try:
      handle = lock.open('r')
    except FileNotFoundError:
      return path if os.path.lexists(entry) else None
    with handle:
      fcntl.flock(handle, fcntl.LOCK_SH)
      return path if os.path.lexists(entry) else None

  def copy_to_host(self, ref: str, directory: Path) -> Path:
    digest, name = split_ref(ref)
    destination = directory / name
    directory.mkdir(parents=True, exist_ok=True)
    with _staged(directory) as staging:
      _private_copy(self.object_path(digest), staging)
      _publish_without_replacing(staging, destination)
    return destination


@contextlib.contextmanager
def artifact_store(ride: str) -> Generator[ArtifactBytes]:
  root = store_dir(ride)
  if root.exists():
    _remove_store(root)
  try:
    with contextlib.closing(ArtifactBytes(ride)) as store:
      yield store
  finally:
    try:
      _remove_store(root)
    except OSError as error:
      log.warning('could not remove the artifact store %s: %s', root, error)
