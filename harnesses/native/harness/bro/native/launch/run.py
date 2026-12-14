"""In-process one-shot bro launcher."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Optional

import bro.base.args as base_args
from bro.base import log
from bro.bro import RAISE_EXIT_STATUS, BroRaised
from bro.launch.llm_flags import add_llm_flags
from bro.llm.providers import RecipeError, require_admitted
from bro.llm.resolved import ResolvedRecipe
from bro.mcp import HOLDS
from bro.native.launch.resume import add_fork_flags, fork_option_error, resume
from bro.native.runner import ForkStartError, Runner
from bro.trails.display.config import OutputRoute, PresetName, preset
from bro.trails.display.core import DisplaySession
from bro.trails.display.live import LiveDisplayObserver
from bro.trails.display.terminal import StreamRenderer

HOLD_HELP = (
  "the run's hold — the user-involvement level whose fragment lands in the system prompt "
  '(unattended = no human channel, detached = launched and left, attended = human watching, '
  'guided = human drives each step); default: {}'
)


def add_resolved_recipe_flag(parser: base_args.Parser) -> None:
  """Register the suppressed exact-recipe flag, exclusive with --llm."""
  parser.add_argument('--resolved-recipe', default=None, env=False, help=base_args.SUPPRESS)
  parser.add_exclusive_groups(['resolved_recipe'], ['llm'])


def launch_recipe(bro_name: str, args: dict) -> ResolvedRecipe:
  """The managed recipe verbatim, otherwise the live installation's stack."""
  from bro.llm import wires

  encoded = args['resolved_recipe']
  if encoded is None:
    from ride.authority_scope import resolve_recipe
    from ride.configuration_snapshot import ConfigurationSnapshot

    explicit = None if args['llm'] is None else (args['llm'], '--llm')
    return resolve_recipe(ConfigurationSnapshot.take(), bro_name, 'bro', explicit)
  try:
    resolved = ResolvedRecipe.from_dict(json.loads(encoded))
    spec = resolved.recipe
  except (KeyError, TypeError, ValueError) as error:
    raise RecipeError(f'invalid --resolved-recipe recipe: {error}') from error
  if spec.WIRE not in wires.client_names():
    raise RecipeError(f'resolved recipe {spec.TYPE} is not runnable by the bro harness')
  require_admitted(spec)
  return resolved


def select_launch_recipe(bro_name: str, args: dict) -> ResolvedRecipe | None:
  if args['fork'] is not None and args['llm'] is None and args['resolved_recipe'] is None:
    from ride.configuration_snapshot import ConfigurationSnapshot

    ConfigurationSnapshot.take()
    return None
  return launch_recipe(bro_name, args)


def _ask_observer(bro_name: str) -> LiveDisplayObserver:
  configuration = preset(PresetName.ASK, context_label=bro_name)
  destinations = dict.fromkeys(OutputRoute, sys.stderr)
  destinations[OutputRoute.REPLY] = sys.stdout
  return LiveDisplayObserver(DisplaySession(configuration, StreamRenderer(destinations)))


def run_main(argv: list[str], *, program: list[str]) -> Optional[int]:
  parser = base_args.Parser(prog=' '.join(program), description='run a bro on the given input')
  parser.add_argument('bro', help='bro name')
  parser.add_argument('input', help='input to send to the bro')
  add_llm_flags(parser)
  add_resolved_recipe_flag(parser)
  add_fork_flags(parser, interactive=False)
  parser.add_argument('--hold', choices=HOLDS, default=None, help=HOLD_HELP.format('unattended'))
  parser.add_argument(
    '--activity-file', type=Path, default=None, env=False, help=base_args.SUPPRESS
  )

  parser.add_argument(
    '--run-log', type=Path, default=None, env=False, help='save the run log at this path'
  )
  args = parser.parse(argv)
  if (refusal := fork_option_error(args)) is not None:
    log.error('%s', refusal)
    return 1

  from bro.launch.broxy import session_broxy
  from bro.registry import create_bro

  try:
    recipe = select_launch_recipe(args['bro'], args)
  except (KeyError, NotImplementedError, ValueError) as error:
    log.error('%s', error)
    return 1

  with session_broxy():
    hold = args['hold'] if args['hold'] is not None else 'unattended'
    try:
      if args['fork'] is not None:
        runner = resume(
          args['bro'],
          args['fork'],
          recipe=recipe,
          at=args['at'],
          hold=hold,
          activity_file=args['activity_file'],
          run_log=args['run_log'],
          notice=args['resume_notice'],
          interactive=False,
        ).runner
      else:
        assert recipe is not None
        bro = create_bro(args['bro'])
        log.verbose('created bro %s', bro.name)
        runner = Runner(bro, recipe, activity_file=args['activity_file'], run_log=args['run_log'])
    except (KeyError, NotImplementedError, ValueError, OSError) as error:
      log.error('%s', error)
      return 1
    observer = _ask_observer(args['bro'])
    try:
      asyncio.run(runner.run(args['input'], observer=observer, surface='ask', hold=hold))
    except BroRaised:
      return RAISE_EXIT_STATUS
    except ForkStartError:
      return 1
    except KeyboardInterrupt:
      log.error('interrupted')
      return 130
