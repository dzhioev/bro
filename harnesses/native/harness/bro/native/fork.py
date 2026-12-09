"""Continue native run logs through the selected wire."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bro.llm import wires
from bro.llm.llm import Recipe
from bro.llm.providers import require_admitted
from bro.llm.resolved import IN_PROCESS_SOURCE, ResolvedRecipe
from bro.llm.tracker import NullTracker, RunFork, Tracker
from bro.llm.wire import HistoryStep, Prefix, ReplayStepError
from bro.native.harness import BRO
from bro.native.llm import LLM
from bro.native.run_log import RunLog, RunLogError, Snapshot, chain, new_path, read
from bro.native.runner import Runner
from bro.registry import create_bro


@dataclass(frozen=True)
class Continuation:
  segments: list[tuple[Snapshot, int]]

  @classmethod
  def prepare(
    cls, log: Snapshot, at: int | None = None, *, load: Callable[[Path], Snapshot] = read
  ) -> 'Continuation':
    return cls(chain(log, latest_fork_point(log) if at is None else at, load=load))

  def replay_steps(self) -> Iterator[tuple[Snapshot, HistoryStep]]:
    for segment, bound in self.segments:
      for step in segment.steps[: bound + 1]:
        if step.kind != 'system_prompt':
          yield segment, step

  def prefix(self, recipe: Recipe, *, prompt: str) -> Prefix:
    require_admitted(recipe)
    if recipe.WIRE not in wires.client_names():
      raise ValueError(f'no native client for wire {recipe.WIRE!r}')
    steps = []
    for segment, step in self.replay_steps():
      if step.kind == 'llm_call':
        try:
          tag = step.extras.get('wire')
          recorded_wire = wires.registry.legacy_name() if tag is None else tag
          if recorded_wire != recipe.WIRE:
            raise ValueError(
              f'cannot fork wire {recorded_wire!r} with target wire {recipe.WIRE!r}; '
              f'select a recipe on recorded wire {recorded_wire!r}'
            )
        except ValueError as error:
          raise step_error(segment, step, str(error)) from error
      steps.append(step)
    return Prefix(prompt, tuple(steps))

  def restore(self, prefix: Prefix, restore: Callable[[Prefix], None]) -> None:
    try:
      restore(prefix)
    except ReplayStepError as error:
      segment, step = list(self.replay_steps())[error.index]
      raise step_error(segment, step, str(error)) from error


def replay_prefix(log: Snapshot, up_to_step_id: int) -> Prefix:
  continuation = Continuation.prepare(log, up_to_step_id)
  return Prefix(log.prompt, tuple(step for _, step in continuation.replay_steps()))


def step_error(log: Snapshot, step: HistoryStep, message: str) -> RunLogError:
  return RunLogError(f'{log.source}: step {step.number}: {message}')


def tool_calls(log: Snapshot, step: HistoryStep) -> Iterator[str]:
  response = step.body.get('response') if isinstance(step.body, dict) else None
  if not isinstance(response, dict):
    raise step_error(log, step, 'llm_call has no response object')
  try:
    decoded = wires.decode(step.extras.get('wire'), response)
  except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
    raise step_error(log, step, f'cannot decode llm_call: {error}') from error
  for call in decoded.calls:
    if not call.call_id:
      raise step_error(log, step, 'llm_call has a tool call without an id')
    yield call.call_id


def latest_fork_point(log: Snapshot) -> int:
  """The newest step leaving no unanswered tool call."""
  last_good: Optional[int] = None
  pending: set[str] = set()
  for step in log.steps:
    if step.kind == 'system_prompt':
      if log.opened.get('forked_from') is not None and last_good is None:
        last_good = step.number
    elif step.kind in {'user_input', 'notification'}:
      if len(pending) == 0:
        last_good = step.number
    elif step.kind == 'llm_call':
      if 'stopped' in step.extras:
        continue
      pending = set(tool_calls(log, step))
      if len(pending) == 0:
        last_good = step.number
    elif step.kind == 'tool_result':
      call_id = step.extras.get('call_id')
      if isinstance(call_id, str):
        pending.discard(call_id)
      if len(pending) == 0:
        last_good = step.number
  if last_good is None:
    raise RunLogError(f'{log.source}: no step to resume from')
  return last_good


def fork(
  run: Path,
  up_to_step_id: Optional[int] = None,
  *,
  recipe: Recipe | ResolvedRecipe | None = None,
  system_prompt: Optional[str] = None,
  record: bool = True,
  tracker: Optional[Tracker] = None,
  surface: str,
  hold: Optional[str] = None,
  activity_file: Optional[Path] = None,
  run_log: Optional[Path] = None,
  notice: Optional[str] = None,
  interactive: bool = True,
) -> Runner:
  """Build a continuation with a server chain or a restored same-wire prefix;
  `notice` is delivered as a notification ahead of its first exchange."""
  log = read(run)
  continuation = Continuation.prepare(log, up_to_step_id)
  _, bound = continuation.segments[-1]
  target = new_path(log.path.parent) if run_log is None else run_log.resolve()
  if target.parent != log.path.parent:
    raise ValueError(f'--fork requires --run-log beside {log.path}')
  resolved = (
    ResolvedRecipe(Recipe.from_dict(log.opened['recipe']), f'run log {log.path.stem}')
    if recipe is None
    else recipe
    if isinstance(recipe, ResolvedRecipe)
    else ResolvedRecipe(recipe, IN_PROCESS_SOURCE)
  )
  selected_recipe = resolved.recipe
  prefix = continuation.prefix(selected_recipe, prompt=log.prompt)
  bro = create_bro(log.opened['bro'])
  effective_hold = hold if hold is not None else ('guided' if interactive else 'unattended')
  runner = Runner(bro, resolved, activity_file=activity_file, run_log=target)

  def open_fork(runner: Runner) -> LLM:
    composed, session_at = bro.system_prompt_parts_for(
      hold=effective_hold, harness=BRO, interactive=interactive
    )
    if system_prompt is not None:
      effective_prompt, session_at = system_prompt, len(system_prompt)
    elif composed[session_at:] == log.prompt[log.session_at :]:
      effective_prompt, session_at = log.prompt, log.session_at
    else:
      effective_prompt = composed
    fork_step = log.steps[bound]
    use_server_side = _server_side_eligible(
      forked_from_recipe=log.opened['recipe'],
      restored=log.opened.get('restored', False),
      recipe=selected_recipe,
      fork_step=fork_step,
      system_prompt_override=effective_prompt if effective_prompt != log.prompt else None,
    )
    runner._tracker = (
      NullTracker() if not record else tracker if tracker is not None else runner._make_tracker()
    )
    inner_llm = runner._create_llm(hold=effective_hold)
    if use_server_side:
      inner_llm.seed_chain(fork_step.extras['response_id'])
    else:
      continuation.restore(Prefix(effective_prompt, prefix.steps), inner_llm.restore)
    if notice is not None:
      inner_llm.deliver_ahead(notice)
    runner._tracker.start(
      bro=bro.name,
      recipe=selected_recipe.dump(),
      system_prompt=effective_prompt,
      session_at=session_at,
      forked_from=RunFork(log.path.stem, bound),
      interactive=interactive,
      surface=surface,
      hold=effective_hold,
    )
    runner.run_log = runner._tracker.path if isinstance(runner._tracker, RunLog) else None
    return inner_llm

  if interactive:
    runner._llm = runner._conversation = open_fork(runner)
  else:
    runner._pending_one_shot_fork = open_fork
  return runner


def _server_side_eligible(
  *,
  forked_from_recipe: dict,
  restored: bool,
  recipe: Recipe,
  fork_step: HistoryStep,
  system_prompt_override: Optional[str],
) -> bool:
  if restored or wires.registry.get(recipe.WIRE).CHAINING != 'server':
    return False
  if system_prompt_override is not None:
    return False
  if forked_from_recipe.get('type') != recipe.TYPE:
    return False
  if forked_from_recipe.get('model') != recipe.dump()['model']:
    return False
  if fork_step.kind != 'llm_call' or 'stopped' in fork_step.extras:
    return False
  return fork_step.extras.get('response_id') is not None
