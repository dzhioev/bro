#!/usr/bin/env python
"""`rewind` — the single reader over recorded runs, every harness."""

import json
import sys
import time
from collections.abc import Callable, Iterable
from itertools import islice
from typing import Any, Optional

import bro.base.args as base_args
from bro.base import log, pager
from bro.trails import reading
from bro.trails.display import (
  ColorMode,
  DisplayConfig,
  DisplayDataError,
  DisplayRecord,
  DisplaySession,
  PresetName,
  RecordedAdapter,
  RetainedRenderer,
  StreamRenderer,
  preset,
)
from bro.trails.model import (
  Header,
  InvalidRequest,
  NoProjector,
  PermissionDenied,
  ToolNotFound,
  TrailNotFound,
  TransientUnavailable,
)
from bro.trails.network import HTTPStatusError
from bro.trails.rewind_search import add_search_command
from bro.trails.selectors import TimeRange, TrailSelectors
from bro.trails.store import TrailsStore, default_store

__cli_name__ = 'rewind'


def _configuration(args: dict[str, Any], name: PresetName) -> DisplayConfig:
  return preset(name, color=ColorMode(args.get('color', ColorMode.AUTO)))


def _retained_document(records: Iterable[DisplayRecord], configuration: DisplayConfig) -> str:
  renderer = RetainedRenderer(target=sys.stdout)
  with DisplaySession(configuration, renderer) as session:
    session.consume(records)
  return renderer.document()


def _emit_document(text: str, args: dict[str, Any], *, paging: bool) -> None:
  if (
    paging
    and sys.stdout.isatty()
    and not bool(args.get('no_pager', False))
    and not bool(args.get('follow', False))
  ):
    pager.page(text)
  else:
    sys.stdout.write(text)


def _limit(args: dict[str, Any]) -> int | None:
  limit = args.get('limit')
  if limit is not None and limit < 0:
    raise base_args.CLIError('limit must be non-negative')
  return limit


def _command_list(client: TrailsStore, args: dict[str, Any]) -> int:
  selectors = {name: args.get(name) for name in ('harness', 'bro', 'provider', 'model')}
  TrailSelectors.parse(**selectors)
  time_range = TimeRange.parse(args.get('start'), args.get('end'))
  adapter = RecordedAdapter(client)
  records = [
    adapter.trail_list_row(header)
    for header in islice(
      client.iter_trails(
        **selectors, forked_from=args.get('forked_from'), start=time_range.start, end=time_range.end
      ),
      _limit(args),
    )
  ]
  if len(records) == 0:
    log.info('no trails')
    return 0
  configuration = _configuration(args, PresetName.REWIND_LIST)
  _emit_document(_retained_document(records, configuration), args, paging=configuration.paging)
  return 0


def _stream_follow(
  client: TrailsStore,
  args: dict[str, Any],
  configuration: DisplayConfig,
  initial_records: Iterable[DisplayRecord],
  header: Header,
  read: Callable[[Header, int], Iterable[DisplayRecord]],
) -> int:
  renderer = StreamRenderer(sys.stdout)
  trail_id = header['id']
  cursor = header['extent']
  try:
    with DisplaySession(configuration, renderer) as session:
      session.consume(initial_records)
      while not renderer.consumer_closed and header['end'] is None:
        try:
          latest = client.get_trail(trail_id)
          if latest['extent'] < cursor:
            raise base_args.CLIError(f'trail {trail_id} shrank while following it')
          if latest['extent'] > cursor:
            session.consume(list(read(latest, cursor)))
            cursor = latest['extent']
          header = latest
          if renderer.consumer_closed or header['end'] is not None:
            break
        except TransientUnavailable as exception:
          log.warning('trails store temporarily unavailable, retrying: %s', exception)
        time.sleep(args['interval'])
  except KeyboardInterrupt:
    return 130
  return 0


def _command_show(client: TrailsStore, args: dict[str, Any]) -> int:
  adapter = RecordedAdapter(client)
  header = client.get_trail(args['trail_id'])
  records = adapter.conversation_records(header, chain=args['chain'])
  configuration = _configuration(args, PresetName.REWIND_SHOW)
  if bool(args.get('follow', False)):
    return _stream_follow(
      client,
      args,
      configuration,
      records,
      header,
      lambda current, cursor: adapter.segment_records(
        current, extent=current['extent'], tail_from=cursor
      ),
    )
  renderer = RetainedRenderer(target=sys.stdout)
  try:
    with DisplaySession(configuration, renderer) as session:
      session.consume(records)
  except Exception:
    _emit_document(
      renderer.document(configuration.routes.metadata), args, paging=configuration.paging
    )
    raise
  _emit_document(renderer.document(), args, paging=configuration.paging)
  return 0


def _command_steps(client: TrailsStore, args: dict[str, Any]) -> int:
  adapter = RecordedAdapter(client)
  header = client.get_trail(args['trail_id'])

  def records() -> Iterable[DisplayRecord]:
    yield adapter.trail_metadata(header)
    yield from adapter.native_step_records(header, extent=header['extent'])

  configuration = _configuration(args, PresetName.REWIND_STEPS)
  if bool(args.get('follow', False)):
    return _stream_follow(
      client,
      args,
      configuration,
      records(),
      header,
      lambda current, cursor: adapter.native_step_records(
        current, extent=current['extent'], tail_from=cursor
      ),
    )
  _emit_document(_retained_document(records(), configuration), args, paging=configuration.paging)
  return 0


def _command_tree(client: TrailsStore, args: dict[str, Any]) -> int:
  adapter = RecordedAdapter(client)
  records = adapter.lineage_records(args['trail_id'])
  configuration = _configuration(args, PresetName.REWIND_TREE)
  _emit_document(_retained_document(records, configuration), args, paging=configuration.paging)
  return 0


def _in_force_step(header: Header, args: dict[str, Any]) -> int:
  step = args.get('step')
  if step is not None:
    return step
  if header['extent'] == 0:
    raise base_args.CLIError(f'trail {header["id"]} holds no rows')
  return header['extent'] - 1


def _command_system_prompt(client: TrailsStore, args: dict[str, Any]) -> int:
  header = client.get_trail(args['trail_id'])
  step = _in_force_step(header, args)
  prompt = reading.system_prompt_in_force(client, header, step)
  if prompt is None:
    raise base_args.CLIError(f'no system prompt is in force at step {step} of trail {header["id"]}')
  _emit_document(prompt if prompt.endswith('\n') else f'{prompt}\n', args, paging=True)
  return 0


def _command_tools(client: TrailsStore, args: dict[str, Any]) -> int:
  header = client.get_trail(args['trail_id'])
  step = _in_force_step(header, args)
  tools = reading.tools_in_force(client, header, step)
  if tools is None:
    raise base_args.CLIError(f'no tool list is in force at step {step} of trail {header["id"]}')
  _emit_document(f'{json.dumps(tools, ensure_ascii=False, indent=2)}\n', args, paging=True)
  return 0


_COMMANDS = ('list', 'show', 'steps', 'search', 'tree', 'system-prompt', 'tools')


def _with_default_command(argv: list[str]) -> list[str]:
  """Default the subcommand to `show`, so `rewind <trail-id>` keeps working."""
  remaining = argv[1:]
  if len(remaining) == 0 or remaining[0] in _COMMANDS or remaining[0] in ('-h', '--help'):
    return argv
  return [argv[0], 'show', *remaining]


def _add_terminal_arguments(parser: base_args.Parser) -> None:
  parser.add_argument('--no-pager', action='store_true', help='do not pipe output through a pager')
  parser.add_argument(
    '--color',
    default='auto',
    choices=['auto', 'always', 'never'],
    help='color output (default: auto = on if stdout is a TTY and NO_COLOR is unset)',
  )


def _add_view_arguments(parser: base_args.Parser) -> None:
  parser.add_argument('trail_id', help='trail id')
  parser.add_argument(
    '-f',
    '--follow',
    action='store_true',
    help='keep polling and render new records as they arrive, like tail -f; '
    'exits once the trail ends (no pager)',
  )
  parser.add_argument(
    '--interval', type=float, default=2.0, help='seconds between polls with --follow'
  )
  _add_terminal_arguments(parser)


def _add_in_force_arguments(
  parser: base_args.Parser, command: Callable[[TrailsStore, dict[str, Any]], int]
) -> None:
  parser.add_argument('trail_id', help='trail id')
  parser.add_argument(
    '--step',
    type=int,
    help='read what the latest record at or before this step set, fork ancestors included '
    "(default: the trail's last step)",
  )
  parser.add_argument('--no-pager', action='store_true', help='do not pipe output through a pager')
  parser.set_handler(lambda **args: _dispatch(command, args))


def main(argv: list[str]) -> Optional[int]:
  parser = base_args.Parser(
    description='read recorded runs across harnesses; `rewind <trail-id>` means '
    '`rewind show <trail-id>`'
  )
  subparsers = parser.add_subparsers(dest='command')

  list_parser = subparsers.add_parser('list', help='list trail headers, newest first')
  for name in ('harness', 'bro', 'provider', 'model'):
    list_parser.add_argument(
      f'--{name}', action='store_once', help=f'{name} selector (comma-separated, with * and ?)'
    )
  list_parser.add_argument('--start', help='inclusive utc time prefix for the range start')
  list_parser.add_argument('--end', help='exclusive utc time prefix for the range end')
  list_parser.add_argument('--forked-from', help='list forks of this trail id')
  list_parser.add_argument('--limit', type=int, default=50, help='max trails to list')
  _add_terminal_arguments(list_parser)
  list_parser.set_handler(lambda **args: _dispatch(_command_list, args))

  show_parser = subparsers.add_parser(
    'show', help='render one generalized conversation (the default command)'
  )
  _add_view_arguments(show_parser)
  show_parser.add_argument('--chain', action='store_true', help='include fork ancestors')
  show_parser.set_handler(lambda **args: _dispatch(_command_show, args))

  steps_parser = subparsers.add_parser('steps', help='render one trail native record stream')
  _add_view_arguments(steps_parser)
  steps_parser.set_handler(lambda **args: _dispatch(_command_steps, args))

  search_parser = subparsers.add_parser('search', help='search recorded messages by trail and step')
  _add_terminal_arguments(search_parser)
  add_search_command(search_parser, default_store)

  system_prompt_parser = subparsers.add_parser(
    'system-prompt', help='print the system prompt in force at a step'
  )
  _add_in_force_arguments(system_prompt_parser, _command_system_prompt)
  tools_parser = subparsers.add_parser(
    'tools', help='print the tool definitions in force at a step, as JSON'
  )
  _add_in_force_arguments(tools_parser, _command_tools)

  tree_parser = subparsers.add_parser(
    'tree', help='render the forked_from/fork hierarchy reachable from a trail'
  )
  tree_parser.add_argument('trail_id')
  _add_terminal_arguments(tree_parser)
  tree_parser.set_handler(lambda **args: _dispatch(_command_tree, args))

  return parser.dispatch(_with_default_command(argv))


def _dispatch(command: Callable[[TrailsStore, dict[str, Any]], int], args: dict[str, Any]) -> int:
  try:
    with default_store() as client:
      return command(client, args)
  except (
    DisplayDataError,
    HTTPStatusError,
    InvalidRequest,
    NoProjector,
    PermissionDenied,
    ToolNotFound,
    TrailNotFound,
    TransientUnavailable,
    reading.MalformedTrail,
  ) as exception:
    raise base_args.CLIError(str(exception)) from exception
