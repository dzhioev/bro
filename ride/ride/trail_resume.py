"""Trail resume: the history a launch continues from a trail, read and checked
before the launch creates its workspace, and brought into that workspace."""

import contextlib
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bro.base import credentials
from bro.base.args import canonical_script_name
from bro.llm import providers
from bro.llm.llm import Recipe
from bro.trails.history import History, HistoryError, read_history, read_history_header
from bro.trails.model import Header, TransientUnavailable
from bro.trails.record.restoring import restore_records
from bro.trails.store import (
  TrailsStore,
  build_store,
  describe_store,
  local_root,
  resolve_config,
  same_store,
)
from bro.workspace.paths import workspace_dir
from ride.attachments import Attachment
from ride.authority_scope import check_recorded_recipe
from ride.configuration_snapshot import ConfigurationSnapshot
from ride.harness import SessionHarness, get_harness
from ride.trails import session_local_root, session_trails_config
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace, WorkspaceExists
from ride.workspace.store import ScopedSecrets

# the command whose host picks select the store a history is read from, whichever
# alias started the launch
_READER = canonical_script_name('ride.cli')


def _exists(name: str) -> str:
  return f'workspace {name} exists: a trail resume starts in a workspace of its own'


@dataclass(frozen=True)
class TrailSource:
  """The trail a launch continues: the `trails` configuration of the store its
  history is read from, and the trail's header as first read."""

  config: dict[str, Any]
  header: Header

  @classmethod
  def read_header(cls, trail_id: str) -> 'TrailSource':
    config = resolve_config(credentials.command_store(_READER))
    with _store(config, trail_id) as store:
      header = read_history_header(store, trail_id, store_name=_describe(config))
    return cls(config, header)

  @property
  def trail_id(self) -> str:
    return self.header['id']

  @property
  def store_name(self) -> str:
    return _describe(self.config)

  def harness(self, reading: ConfigurationSnapshot, given: str | None) -> str:
    """The launch's harness: the installed one the trail declares, which `given` may only repeat."""
    recorded = self.header['run']['harness']
    if given is not None and given != recorded:
      raise ValueError(
        f'trail {self.trail_id} was recorded by the {recorded} harness: '
        f'a trail resume runs the harness that recorded the trail, so drop --harness {given}'
      )
    try:
      reading.installation.check_harness(recorded)
      if recorded not in reading.installation.harnesses:
        raise ValueError(f'harness {recorded!r} is not installed')
    except ValueError as error:
      raise ValueError(
        f'trail {self.trail_id} was recorded by the {recorded} harness: {error}'
      ) from error
    return recorded

  def check_bro(self, bro: str) -> None:
    recorded = self.header['run'].get('bro')
    if recorded is None:
      raise ValueError(f'trail {self.trail_id} declares no run.bro')
    if recorded != bro:
      raise ValueError(f'trail {self.trail_id} was recorded as bro {recorded}, not {bro}')

  def recipe(self, reading: ConfigurationSnapshot, harness: str, at: int | None) -> tuple[str, str]:
    """The recipe the trail declares, as explicit recipe text and its source."""
    declared = self.header['run'].get('recipe')
    if declared is None:
      refusal = get_harness(harness).history_refusal(self.read_history(at), None)
      raise ValueError(
        refusal
        if refusal is not None
        else f'trail {self.trail_id} declares no run.recipe: pass --llm'
      )
    try:
      recipe = Recipe.from_dict(declared)
      check_recorded_recipe(recipe, reading, harness)
    except (KeyError, TypeError, ValueError) as error:
      raise ValueError(
        f'trail {self.trail_id} declares a recipe this launch cannot run: {error}; pass --llm'
      ) from error
    return providers.format_recipe(recipe), f'trail {self.trail_id}'

  def read_history(self, at: int | None) -> History:
    with _store(self.config, self.trail_id) as store:
      return read_history(store, self.header, store_name=self.store_name, at=at)

  def checked_history(
    self,
    harness: SessionHarness,
    recipe: Recipe,
    *,
    at: int | None,
    recording: ScopedSecrets | None,
    isolation: Isolation,
  ) -> History:
    """The whole history, once the launch's scope is resolved, refused where the
    launch cannot continue it; `recording` is the scope of a session that records."""
    history = self.read_history(at)
    for trail in history[:-1]:
      recorded = trail.header['run']['harness']
      if recorded != harness.name:
        raise ValueError(
          f'trail {trail.header["id"]} in the chain of trail {self.trail_id} was recorded by '
          f'the {recorded} harness, not {harness.name}: '
          'a trail resume continues a chain one harness recorded'
        )
    if recording is not None:
      session = session_trails_config(recording)
      session_root = session_local_root(isolation)
      if not same_store(
        self.config, session, first_local_root=local_root(), second_local_root=session_root
      ):
        raise ValueError(
          f'trail {self.trail_id} was read from {self.store_name}, and this session would record '
          f'to {describe_store(session, local_root=session_root)}: '
          'select the same store or pass --no-trails'
        )
    refusal = harness.history_refusal(history, recipe)
    if refusal is not None:
      raise ValueError(refusal)
    return history


def check_new_workspace(name: str) -> None:
  if os.path.lexists(workspace_dir(name)):
    raise ValueError(_exists(name))


def _describe(config: dict[str, Any]) -> str:
  return describe_store(config, local_root=local_root())


@contextlib.contextmanager
def _store(config: dict[str, Any], trail_id: str) -> Iterator[TrailsStore]:
  try:
    with build_store(config) as store:
      yield store
  except TransientUnavailable as error:
    raise HistoryError(f'cannot read trail {trail_id} from {_describe(config)}: {error}') from error


def create_workspace(
  held: contextlib.ExitStack,
  name: str,
  attachments: tuple[Attachment, ...],
  isolation: Isolation,
  tree: Path | None,
) -> Workspace:
  """Create the launch's workspace with its session lock held on `held`."""
  try:
    return held.enter_context(Workspace.create_locked(name, attachments, isolation, tree=tree))
  except WorkspaceExists as error:
    raise WorkspaceExists(_exists(name)) from error


@contextlib.contextmanager
def removed_on_failure(workspace: Workspace) -> Iterator[None]:
  try:
    yield
  except Exception:
    workspace.remove(force=True)
    raise


def restore(
  workspace: Workspace, base_ref: str | None, harness: SessionHarness, history: History
) -> None:
  """Prepare the workspace's tree at the launch's base, then write the records
  that hold `history` and their recording map."""
  workspace.prepare(base_ref)
  restore_records(workspace.path, harness.restored_records(workspace, history))
