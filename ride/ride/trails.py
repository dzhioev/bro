"""Local trails data attached to launch descriptions."""

from pathlib import Path
from typing import Any

from bro.base import credentials
from bro.trails.store import local_root, resolve_config, selects_local_storage
from bro.workspace.paths import CONTAINER_TRAILS_ROOT, ride_trails_dir, trails_dir
from ride.scope import credential_store
from ride.workspace.metadata import Isolation
from ride.workspace.store import ScopedSecrets


def _view(scoped: ScopedSecrets) -> credentials.Store:
  return credentials.scoped_view_store(
    credential_store(scoped), scoped.required, optional=scoped.optional
  )


def local_trails_mounts(scoped: ScopedSecrets) -> tuple[str, ...]:
  """the host-root bind a launch under `scoped` needs to record locally — empty
  where its scope resolves a trails credential selecting another backend. the
  caller owns the recording decision itself: a launch that disables recording
  must not ask.
  """
  if not selects_local_storage(_view(scoped)):
    return ()
  host_root = trails_dir().resolve()
  host_root.mkdir(parents=True, exist_ok=True)
  return (f'{host_root}:{CONTAINER_TRAILS_ROOT}',)


def session_trails_config(scoped: ScopedSecrets) -> dict[str, Any]:
  """the `trails` configuration a session under `scoped` records with."""
  return resolve_config(_view(scoped))


def session_local_root(isolation: Isolation) -> Path:
  """the host root of the local store a session under `isolation` records to."""
  return local_root(trails_dir() if isolation is Isolation.BOXED else ride_trails_dir())
