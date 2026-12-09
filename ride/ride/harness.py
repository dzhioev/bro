from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Optional, Protocol, runtime_checkable

from bro.harness import get_harness as load_harness, installed_harness_names
from ride.scope import ScopeRecipe
from ride.workspace.store import ScopedSecrets

if TYPE_CHECKING:
  from bro.llm.llm import Recipe
  from bro.trails.history import History
  from bro.trails.record.restoring import RestoredRecord
  from bro.workspace.launch_facts import LaunchFacts
  from ride.do_ride import SessionRun
  from ride.session import SessionSpec
  from ride.workspace.model import Workspace


@dataclass(frozen=True)
class ContainerExtras:
  """what one harness adds to the neutral container launch."""

  env: dict[str, str]
  mounts: tuple[str, ...]


@dataclass(frozen=True)
class RuntimeImage:
  """Instructions and assets added to the shared runtime image."""

  dockerfile: str = ''
  files: dict[str, bytes] = field(default_factory=dict)
  build_arguments: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class SessionHarness(Protocol):
  """The managed-session operations supplied by one driving harness."""

  name: str

  @property
  def llm_providers(self) -> tuple[str, ...]: ...

  def check_recipe(self, recipe: Recipe) -> None: ...

  def scope_recipe(self) -> ScopeRecipe: ...

  def preflight_auth(self, spec: SessionSpec, scoped: ScopedSecrets) -> Optional[str]: ...

  def session_exists(self, workspace: Workspace) -> bool: ...

  def missing_session_error(self, workspace: Workspace) -> str: ...

  def read_subject(self, workspace: Workspace) -> str | None: ...

  def history_refusal(self, history: History, recipe: Recipe | None) -> str | None:
    """Why the harness cannot write `history` as its record or continue it under
    `recipe`, or None; without a recipe, only whether it can write it."""
    ...

  def restored_records(self, workspace: Workspace, history: History) -> tuple[RestoredRecord, ...]:
    """The record files that hold `history` in `workspace`, oldest first; writes none."""
    ...

  def prepare_session(self, run: SessionRun) -> None: ...

  def check_runtime(self) -> None: ...

  def setup_runtime(self) -> None: ...

  def runtime_image(self) -> RuntimeImage: ...

  def provision_bundle(self, root: Path, target: tuple[str, ...]) -> tuple[str, ...]: ...

  def clean_cache(self, *, dry_run: bool = False) -> None:
    """Remove unused host-wide caches and report what was removed or retained."""
    ...

  def run_session(self, spec: SessionRun, launch_facts: LaunchFacts) -> int: ...

  def container_extras(
    self, spec: SessionSpec, workspace: Workspace, scoped: ScopedSecrets
  ) -> ContainerExtras: ...

  def prepare_unboxed_env(
    self, spec: SessionSpec, records: Path, tree: Path, env: dict[str, str]
  ) -> None: ...

  def prepare_boxed_member_env(
    self, spec: SessionSpec, records: Path, member_root: PurePath, env: dict[str, str]
  ) -> None: ...


HARNESS_NAMES = installed_harness_names()


def get_harness(name: str) -> SessionHarness:
  harness = load_harness(name)
  if not isinstance(harness, SessionHarness):
    raise TypeError(f'installed harness {name!r} does not implement ride SessionHarness')
  return harness
