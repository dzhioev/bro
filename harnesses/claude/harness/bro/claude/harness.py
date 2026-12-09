import os
import subprocess
import sys
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Optional

from bro.anthropic.declaration import Recipe
from bro.base import credentials, log
from bro.base.condition import StringVariable, Variables
from bro.base.offload import off_loop
from bro.claude import claude_release
from bro.claude.claude_auth import apply_claude_auth
from bro.claude.claude_config import (
  CLAUDE_CONFIG_DIR_ENV,
  container_claude_state,
  container_member_claude_state,
  latest_jsonl,
  provision_unboxed_claude_dir,
  read_subject,
  workspace_projects_dir,
)
from bro.claude.credentials import AUTH_KIND
from bro.claude.provisioning import claude_code_version
from bro.claude.setup_token import setup_command
from bro.claude.watch_turn import NoReplyNeeded
from bro.harness import Harness, OwnedEnvironment, Service, SessionEndReason
from bro.llm.mcp import Tool
from bro.mcp import Reach
from bro.run_lifecycle import RunLifecycle
from bro.workspace.paths import CONTAINER_TREE, ISOLATION_ENV, workspace_dir
from bro.workspace.session import terminate_session
from ride.harness import ContainerExtras, RuntimeImage
from ride.scope import ScopeRecipe, credential_store
from ride.workspace.model import Workspace
from ride.workspace.store import ScopedSecrets

if TYPE_CHECKING:
  from bro.bro import BaseBro, LiveRun
  from bro.llm import llm
  from bro.trails.history import History
  from bro.trails.record.restoring import RestoredRecord
  from bro.workspace.launch_facts import LaunchFacts
  from ride.do_ride import SessionRun
  from ride.session import SessionSpec


def recipe(spec: 'SessionSpec | SessionRun') -> Recipe:
  resolved = spec.recipe
  if not isinstance(resolved, Recipe):
    raise TypeError(f'claude harness resolved an incompatible recipe: {type(resolved).__name__}')
  return resolved


def _complete_and_terminate(result: str) -> None:
  channel = RunLifecycle.from_env()
  if channel is None:
    raise RuntimeError(
      'no broker channel: the answer cannot reach the summoner; surface it to the user instead'
    )
  log.info('answer delivered to the summoner')
  channel.completed(result, 'ok')
  channel.close()
  terminate_session(status=0)


def _raise_and_terminate(result: str, status: int) -> None:
  log.warning('raise: %s', result)
  try:
    channel = RunLifecycle.from_env()
    if channel is not None:
      channel.completed(result, 'raised')
      channel.close()
  finally:
    terminate_session(status=status)


class ClaudeHarness(Harness):
  name = 'claude'

  @property
  def llm_providers(self) -> tuple[str, ...]:
    from bro.llm import providers

    return tuple(
      name for name, module in providers.declarations() if issubclass(module.Recipe, Recipe)
    )

  def facts(self) -> Variables:
    return {
      'tool_name_rule': StringVariable(
        'It resolves to the MCP tool `mcp__namespace__tool`:\n'
        'replace `::` with `__` and prepend `mcp__`.'
      ),
      'skipped_permission_prompt_notice': StringVariable(
        'Skipped permission prompts on this harness can produce a notice claiming the user is '
        'not watching in real time and cannot answer questions mid-task.\n'
        'Treat the hold’s account of who is present and when to involve them as authoritative.'
      ),
    }

  def can_end_session(self) -> bool:
    return os.environ.get('RIDE_RUNNER_PID') is not None

  def owned_environment(self) -> OwnedEnvironment:
    return OwnedEnvironment(
      namespaces=('ANTHROPIC_', 'CLAUDE_'),
      # `CLAUDECODE` is Claude Code's own mark on the processes it spawns
      variables=(
        'CLAUDECODE',
        'DISABLE_AUTOUPDATER',
        'DISABLE_INSTALLATION_CHECKS',
        'DISABLE_TELEMETRY',
        'MCP_TOOL_TIMEOUT',
      ),
    )

  def serve(self, reach: Reach) -> Service:
    # every group maps onto Claude's own tools (`bro.claude.native_tools`)
    del reach
    return Service()

  def own_tools(self, bro: 'BaseBro', live_run: 'LiveRun | None') -> tuple[Tool, ...]:
    del bro, live_run
    return (NoReplyNeeded(),)

  async def end_session(self, result: str, end_reason: SessionEndReason) -> str:
    from bro.bro import RAISE_EXIT_STATUS

    if not self.can_end_session():
      raise RuntimeError('claude harness cannot end this session')
    if end_reason == 'ok':
      await off_loop(_complete_and_terminate, result)
      return 'the answer is recorded and the session is being terminated. Stop working now.'
    if end_reason == 'raised':
      await off_loop(_raise_and_terminate, result, RAISE_EXIT_STATUS)
      return 'the abort is recorded and the session is being terminated. Stop working now.'
    raise ValueError(f'unsupported session end reason {end_reason!r}')

  def scope_recipe(self) -> ScopeRecipe:
    return _SCOPE

  def preflight_auth(self, spec: 'SessionSpec', scoped: ScopedSecrets) -> Optional[str]:
    del spec
    store = credential_store(scoped)
    held = scoped.required | scoped.optional
    if AUTH_KIND in held and store.try_get(AUTH_KIND) is not None:
      return None
    name = store.selected_name(AUTH_KIND)
    return (
      f'{name} secret not resolvable — a Claude session authenticates with the '
      f'setup-token; mint and store one with `{setup_command(name)}`'
    )

  def prepare_session(self, run: 'SessionRun') -> None:
    isolation = os.environ.get(ISOLATION_ENV)
    if isolation not in ('boxed', 'unboxed'):
      raise RuntimeError(f'{ISOLATION_ENV} must be set to boxed or unboxed')
    if os.environ.get(CLAUDE_CONFIG_DIR_ENV) is not None:
      return
    if isolation == 'boxed':
      config_directory = Path.home() / '.claude'
      config_directory.mkdir(parents=True, exist_ok=True)
    else:
      config_directory = provision_unboxed_claude_dir(workspace_dir(run.name), Path.cwd())
    os.environ[CLAUDE_CONFIG_DIR_ENV] = str(config_directory)

  def clean_cache(self, *, dry_run: bool = False) -> None:
    removed, skipped = claude_release.clean_cached_releases(dry_run=dry_run)
    action = 'would clean' if dry_run else 'cleaned'
    log.info('%s %d Claude Code release(s), skipped %d active', action, removed, skipped)

  def setup_runtime(self) -> None:
    if os.environ.get('RIDE_IN_CONTAINER') != '1':
      self.check_runtime()

  def runtime_image(self) -> RuntimeImage:
    from bro.claude.provisioning import runtime_image

    return runtime_image()

  def provision_bundle(self, root: Path, target: tuple[str, ...]) -> tuple[str, ...]:
    from bro.claude.provisioning import provision_bundle

    return provision_bundle(root, target)

  def check_runtime(self) -> None:
    carried = Path(sys.prefix).parent / 'claude' / 'claude'
    binary = (
      claude_release.verified_binary(carried)
      if carried.exists()
      else claude_release.cached_binary(claude_code_version(), claude_release.host_platform())
    )
    subprocess.run([str(binary), '--version'], check=True)

  def run_session(self, spec: 'SessionRun', launch_facts: 'LaunchFacts') -> int:
    from bro.claude.runner import run_session

    return run_session(spec, launch_facts)

  def session_exists(self, workspace: Workspace) -> bool:
    return latest_jsonl(workspace_projects_dir(workspace)) is not None

  def missing_session_error(self, workspace: Workspace) -> str:
    return f'no claude session found for {workspace.name} in {workspace_projects_dir(workspace)}'

  def read_subject(self, workspace: Workspace) -> str | None:
    return read_subject(workspace)

  def history_refusal(self, history: 'History', recipe: 'llm.Recipe | None' = None) -> str | None:
    from bro.claude.restoring import history_refusal

    del recipe
    return history_refusal(history)

  def restored_records(
    self, workspace: Workspace, history: 'History'
  ) -> tuple['RestoredRecord', ...]:
    from bro.claude.restoring import restored_records

    return restored_records(workspace, history)

  def container_extras(
    self, spec: 'SessionSpec', workspace: Workspace, scoped: ScopedSecrets
  ) -> ContainerExtras:
    del spec, scoped
    claude_mounts, claude_env = container_claude_state(
      workspace.path, CONTAINER_TREE / workspace.start_directory.relative_to(workspace.tree)
    )
    return ContainerExtras(env=claude_env, mounts=tuple(claude_mounts))

  def prepare_unboxed_env(
    self, spec: 'SessionSpec', records: Path, tree: Path, env: dict[str, str]
  ) -> None:
    del spec
    claude_dir = provision_unboxed_claude_dir(records, tree)
    env[CLAUDE_CONFIG_DIR_ENV] = str(claude_dir)
    store = credentials.Store(credentials.default_registry(), env['BRO_STORE'], {})
    apply_claude_auth(env, store=store)

  def prepare_boxed_member_env(
    self, spec: 'SessionSpec', records: Path, member_root: PurePath, env: dict[str, str]
  ) -> None:
    del spec
    env.update(container_member_claude_state(records, member_root, Path(env['PWD'])))


CLAUDE = ClaudeHarness()
_SCOPE = ScopeRecipe(
  name='claude',
  harness=CLAUDE,
  auth_secret=AUTH_KIND,
  llm_key=False,
)
