#!/usr/bin/env python
"""`rewind` — the single reader over recorded runs, every harness."""

import re
import sys
import time
from collections.abc import Callable, Iterable
from itertools import islice
from typing import Any, Optional

import bro.base.args as base_args
from bro.base import log, pager
from bro.base.ansi import Colors, should_color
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
  PermissionDenied,
  TrailNotFound,
  TransientUnavailable,
)
from bro.trails.network import HTTPStatusError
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


def _emit_document(text: str, args: dict[str, Any], configuration: DisplayConfig) -> None:
  if (
    configuration.paging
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
  _emit_document(_retained_document(records, configuration), args, configuration)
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
  records = adapter.conversation_records(header)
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
    _emit_document(renderer.document(configuration.routes.metadata), args, configuration)
    raise
  _emit_document(renderer.document(), args, configuration)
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
  _emit_document(_retained_document(records(), configuration), args, configuration)
  return 0


def _grep_lines(
  name: str,
  text: str,
  regex: re.Pattern[str],
  colors: Colors,
  before: int = 0,
  after: int = 0,
) -> list[str]:
  """Return grep-style matching lines and optional context."""

  def highlight(match: re.Match[str]) -> str:
    return f'{colors.bold}{colors.red}{match.group(0)}{colors.reset}'

  lines = text.splitlines()
  match_indexes = {index for index, line in enumerate(lines) if regex.search(line) is not None}
  shown: set[int] = set()
  for index in match_indexes:
    shown.update(range(max(index - before, 0), min(index + after + 1, len(lines))))

  has_context = before > 0 or after > 0
  output: list[str] = []
  previous: Optional[int] = None
  for index in sorted(shown):
    if has_context and previous is not None and index > previous + 1:
      output.append(f'{colors.cyan}--{colors.reset}')
    previous = index
    line = lines[index]
    if index in match_indexes:
      separator = f'{colors.cyan}:{colors.reset}'
      if colors.enabled:
        line = regex.sub(highlight, line)
    else:
      separator = f'{colors.cyan}-{colors.reset}'
    output.append(
      f'{colors.magenta}{name}{colors.reset}{separator}'
      f'{colors.green}{index + 1}{colors.reset}{separator}{line}'
    )
  return output


def _command_grep(client: TrailsStore, args: dict[str, Any]) -> int:
  """Exit 0 when at least one line matched, 1 when none did; a trail that will not
  render is named on stderr and leaves the exit status alone."""
  try:
    regex = re.compile(args['pattern'], re.IGNORECASE if args.get('ignore_case', False) else 0)
  except re.error as exception:
    raise base_args.CLIError(f'invalid pattern {args["pattern"]!r}: {exception}') from exception

  context_value: Optional[int] = args.get('context')
  default_context = context_value if context_value is not None else 0
  after_value: Optional[int] = args.get('after_context')
  after = after_value if after_value is not None else default_context
  before_value: Optional[int] = args.get('before_context')
  before = before_value if before_value is not None else default_context
  if before < 0 or after < 0:
    raise base_args.CLIError('context lengths must be non-negative')
  has_context = before > 0 or after > 0

  trail_ids: list[str] = args.get('trails', [])
  if not trail_ids:
    trail_ids = [
      header['id']
      for header in islice(client.iter_trails(harness=args.get('harness')), _limit(args))
    ]

  log.info('searching %d trails', len(trail_ids))
  colors = Colors(should_color(args['color']))
  configuration = _configuration(args, PresetName.REWIND_GREP)
  groups: list[str] = []
  unrenderable_trails = 0
  for trail_id in trail_ids:
    adapter = RecordedAdapter(client)
    try:
      header = client.get_trail(trail_id)
      rendered = _retained_document(adapter.conversation_records(header), configuration)
    except DisplayDataError as exception:
      # one trail's malformed data must not cost the whole sweep its results
      unrenderable_trails += 1
      log.warning('skipping trail %s: %s', trail_id, exception)
      continue
    matches = _grep_lines(trail_id, rendered, regex, colors, before=before, after=after)
    if len(matches) > 0:
      groups.append('\n'.join(matches))
  if len(groups) > 0:
    separator = f'\n{colors.cyan}--{colors.reset}\n' if has_context else '\n'
    _emit_document(separator.join(groups) + '\n', args, configuration)
    sys.stdout.flush()
  if unrenderable_trails > 0:
    log.warning('%d of %d trails could not be rendered', unrenderable_trails, len(trail_ids))
  return 0 if len(groups) > 0 else 1


def _command_tree(client: TrailsStore, args: dict[str, Any]) -> int:
  adapter = RecordedAdapter(client)
  records = adapter.lineage_records(args['trail_id'])
  configuration = _configuration(args, PresetName.REWIND_TREE)
  _emit_document(_retained_document(records, configuration), args, configuration)
  return 0


_COMMANDS = ('list', 'show', 'steps', 'grep', 'tree')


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
  show_parser.set_handler(lambda **args: _dispatch(_command_show, args))

  steps_parser = subparsers.add_parser('steps', help='render one trail native record stream')
  _add_view_arguments(steps_parser)
  steps_parser.set_handler(lambda **args: _dispatch(_command_steps, args))

  grep_parser = subparsers.add_parser(
    'grep', help='grep rendered conversations as files: <id>:<line>:<text>'
  )
  grep_parser.add_argument('pattern', help='Python regular expression to search for')
  grep_parser.add_argument(
    'trails', nargs='*', help='trail ids to search (default: every trail, newest first)'
  )
  grep_parser.add_argument('--harness', help='filter by harness when searching every trail')
  grep_parser.add_argument('-i', '--ignore-case', action='store_true', help='ignore case')
  grep_parser.add_argument(
    '-A', '--after-context', type=int, metavar='N', help='print N lines of trailing context'
  )
  grep_parser.add_argument(
    '-B', '--before-context', type=int, metavar='N', help='print N lines of leading context'
  )
  grep_parser.add_argument(
    '-C',
    '--context',
    type=int,
    metavar='N',
    help='print N lines of leading and trailing context (-A / -B take precedence)',
  )
  grep_parser.add_argument(
    '--limit', type=int, default=None, help='max trails to search (default: all)'
  )
  _add_terminal_arguments(grep_parser)
  grep_parser.set_handler(lambda **args: _dispatch(_command_grep, args))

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
    PermissionDenied,
    TrailNotFound,
    TransientUnavailable,
  ) as exception:
    raise base_args.CLIError(str(exception)) from exception
