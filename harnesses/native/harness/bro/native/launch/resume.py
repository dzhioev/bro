"""Local run-log continuation and conversation history."""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bro.base import args as base_args
from bro.llm.llm import Recipe
from bro.llm.resolved import ResolvedRecipe
from bro.native.fork import fork, latest_fork_point
from bro.native.run_log import Snapshot, chain, latest, read
from bro.native.runner import Runner
from bro.native_trails.projector import BRO_PROJECTOR
from bro.trails.display import DisplayRecord
from bro.trails.display.recorded import MessageAdapter

RESUME_LATEST = 'latest'


def add_fork_flags(parser: base_args.Parser, *, interactive: bool) -> None:
  description = (
    "continue a run log: pass its path, or omit the value for the bro's newest run log. "
    'the recorded recipe is kept unless --llm replaces it'
  )
  if interactive:
    description += '; prior exchanges are rendered as history'
  parser.add_argument(
    '--fork', nargs='?', const=RESUME_LATEST, default=None, metavar='RUN_LOG', help=description
  )
  parser.add_argument(
    '--at',
    type=int,
    default=None,
    metavar='STEP_ID',
    help='with --fork: fork the conversation at this step instead of the latest consistent point',
  )
  parser.add_argument('--resume-notice', default=None, env=False, help=base_args.SUPPRESS)


def fork_option_error(args: dict) -> str | None:
  if args['fork'] is not None:
    return None
  if args['at'] is not None:
    return '--at names a fork point; it requires --fork'
  if args['resume_notice'] is not None:
    return '--resume-notice opens a continued conversation; it requires --fork'
  return None


@dataclass(frozen=True)
class ResumedCall:
  runner: Runner
  history: list[DisplayRecord]
  run: Path


def conversation_history(log: Snapshot, bound: int) -> list[DisplayRecord]:
  adapter = MessageAdapter()
  records: list[DisplayRecord] = []
  for segment, through in chain(log, bound):
    for entry in segment.entries:
      step = entry.step_number
      if step is None:
        continue
      if step > through:
        break
      messages = BRO_PROJECTOR.messages(step, entry.line)
      records.extend(adapter.message_records(segment.path.stem, messages))
  return records


def resume(
  bro_name: str,
  run_ref: str,
  *,
  recipe: Recipe | ResolvedRecipe | None = None,
  at: Optional[int] = None,
  hold: Optional[str] = None,
  activity_file: Optional[Path] = None,
  run_log: Optional[Path] = None,
  notice: Optional[str] = None,
  interactive: bool = True,
) -> ResumedCall:
  path = latest(bro_name) if run_ref == RESUME_LATEST else Path(run_ref)
  if path is None:
    raise ValueError(f'no run log found for {bro_name} among the 200 newest run logs')
  log = read(path)
  if log.opened['bro'] != bro_name:
    raise ValueError(f'run log {path} belongs to bro {log.opened["bro"]!r}, not {bro_name!r}')
  bound = latest_fork_point(log) if at is None else at
  history = conversation_history(log, bound) if interactive else []
  runner = fork(
    path,
    bound,
    recipe=recipe,
    surface='call' if interactive else 'ask',
    hold=hold,
    activity_file=activity_file,
    run_log=run_log,
    notice=notice,
    interactive=interactive,
  )
  return ResumedCall(runner=runner, history=history, run=log.path)
