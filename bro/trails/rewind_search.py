"""Stream paged trail search results to the terminal."""

import sys
from collections.abc import Callable
from typing import Any

from bro.base import log, pager
from bro.base.ansi import Colors, should_color
from bro.base.args import CLIError, Parser
from bro.trails.derivations import empty_coverage
from bro.trails.directory import StoreDirectoryError
from bro.trails.display.core import sanitize_text
from bro.trails.model import InvalidRequest, PermissionDenied, TrailNotFound, TransientUnavailable
from bro.trails.network import HTTPStatusError
from bro.trails.search import Search, SearchCoverage, SearchPage, SearchQuery, SearchSkip
from bro.trails.search_text import MAX_CONTEXT_LINES, SearchHit, SearchLine
from bro.trails.store import TrailsStore


def add_search_command(parser: Parser, open_store: Callable[[], TrailsStore]) -> None:
  parser.add_argument('pattern', help='trail search pattern (see the trails reference)')
  parser.add_argument(
    'trails', nargs='*', help='trail ids to search (default: every trail, newest first)'
  )
  parser.add_argument('-i', '--ignore-case', action='store_true', help='ignore case')
  for short, name, description in (
    ('-A', '--after-context', 'trailing'),
    ('-B', '--before-context', 'leading'),
    ('-C', '--context', 'leading and trailing'),
  ):
    parser.add_argument(
      short,
      name,
      type=int,
      metavar='N',
      help=f'print up to {MAX_CONTEXT_LINES} {description} lines',
    )
  parser.add_argument(
    '-m', '--max-count', type=int, metavar='N', help='stop after N matching lines (N > 0)'
  )
  parser.add_argument('--chain', action='store_true', help='include fork ancestors of named trails')
  for name in ('harness', 'bro', 'provider', 'model', 'type', 'tool'):
    parser.add_argument(
      f'--{name}', action='store_once', help=f'{name} selector (comma-separated, with * and ?)'
    )
  parser.add_argument('--start', help='inclusive utc time prefix for messages')
  parser.add_argument('--end', help='exclusive utc time prefix for messages')
  parser.add_argument('--system-prompts', action='store_true', help='include system prompts')
  parser.set_handler(lambda **args: _command_search(open_store, args))


def _query(args: dict[str, Any]) -> SearchQuery:
  context = args['context']
  for length in (context, args['before_context'], args['after_context']):
    if length is not None and not 0 <= length <= MAX_CONTEXT_LINES:
      raise InvalidRequest(f'context must be between 0 and {MAX_CONTEXT_LINES} lines')
  before, after = args['before_context'], args['after_context']
  return SearchQuery(
    pattern=args['pattern'],
    trails=args['trails'],
    ignore_case=args['ignore_case'],
    chain=args['chain'],
    harness=args['harness'],
    bro=args['bro'],
    provider=args['provider'],
    model=args['model'],
    start=args['start'],
    end=args['end'],
    types=args['type'],
    tool=args['tool'],
    system_prompts=args['system_prompts'],
    before=before if before is not None else context or 0,
    after=after if after is not None else context or 0,
  )


def _command_search(open_store: Callable[[], TrailsStore], args: dict[str, Any]) -> int:
  try:
    query = _query(args)
    Search(query)
    maximum = args['max_count']
    if maximum is not None and maximum <= 0:
      raise InvalidRequest('max count must be positive')
    colors = Colors(should_color(args['color'], sys.stdout))
    with open_store() as store:
      return _search(
        store, query, maximum, colors, use_pager=sys.stdout.isatty() and not args['no_pager']
      )
  except (
    CLIError,
    HTTPStatusError,
    InvalidRequest,
    OSError,
    PermissionDenied,
    StoreDirectoryError,
    TrailNotFound,
    TransientUnavailable,
  ) as error:
    log.error('%s', sanitize_text(str(error), newlines=False))
    return 2


def _format_line(hit: SearchHit, line: SearchLine, label: str, colors: Colors) -> str:
  text = sanitize_text(line['text'], newlines=False)
  if colors.enabled:
    parts: list[str] = []
    previous = 0
    for start, end in line['spans']:
      if start == end:
        continue
      parts.extend(
        (text[previous:start], f'{colors.bold}{colors.red}{text[start:end]}{colors.reset}')
      )
      previous = end
    parts.append(text[previous:])
    text = ''.join(parts)
  separator = f'{colors.cyan}{":" if line["match"] else "-"}{colors.reset}'
  return (
    f'{colors.magenta}{hit["trail_id"]}{colors.reset}{separator}'
    f'{colors.green}{hit["step"]}{colors.reset}{separator}{label}{separator}{text}\n'
  )


class _Output:
  def __init__(self, destination: pager.PagerOutput, colors: Colors, *, context: bool):
    self.destination = destination
    self.colors = colors
    self.context = context
    self.matches = 0

  def hit(self, hit: SearchHit, maximum: int | None) -> bool:
    kind = hit['type']
    name = hit.get('event') if kind == 'notification' else hit.get('tool_name')
    label = kind if name is None else f'{kind} {sanitize_text(name, newlines=False)}'
    if self.context and self.matches:
      if not self.destination.write(f'{self.colors.cyan}--{self.colors.reset}\n'):
        return False
    for line in hit['lines']:
      if line['match'] and self.matches == maximum:
        return False
      if not self.destination.write(_format_line(hit, line, label, self.colors)):
        return False
      self.matches += line['match']
    return self.matches != maximum


class _Report:
  def __init__(self) -> None:
    self.coverage: SearchCoverage = {**empty_coverage(), 'trails': 0}
    self.cut_messages = 0
    self.skipped: list[SearchSkip] = []
    self.reached: str | None = None

  def add(self, page: SearchPage) -> None:
    for key in ('trails', 'current', 'older', 'behind', 'absent', 'failed', 'rows_behind'):
      self.coverage[key] += page['coverage'][key]
    self.reached = page['reached']
    self.cut_messages += sum(hit.get('truncated', False) for hit in page['hits'])
    self.skipped.extend(page['skipped'])

  def progress(self) -> None:
    count = self.coverage['trails']
    if self.reached is None:
      log.info('searched %s trails', f'{count:,}')
    else:
      log.info('searched %s trails, back to %s', f'{count:,}', self.reached[:10])

  def summarize(self) -> None:
    for skipped in self.skipped:
      location = skipped['trail_id']
      if 'step' in skipped:
        location += f':{skipped["step"]}'
      log.warning('skipped %s: too slow to search', location)
    counts = self.coverage
    gaps = []
    if older := counts['older']:
      gaps.append(f'{older:,} with text from an older revision')
    if unindexed := counts['behind'] + counts['absent']:
      label = 'trail' if unindexed == 1 else 'trails'
      rows = 'row' if counts['rows_behind'] == 1 else 'rows'
      gaps.append(f'{unindexed:,} {label} ({counts["rows_behind"]:,} {rows}) not yet indexed')
    if failed := counts['failed']:
      label = 'trail' if failed == 1 else 'trails'
      gaps.append(f'{failed:,} {label} failed')
    if self.cut_messages:
      label = 'message' if self.cut_messages == 1 else 'messages'
      gaps.append(f'{self.cut_messages:,} {label} cut at the matching-line limit')
    if gaps:
      log.warning('searched %s trails; %s', f'{counts["trails"]:,}', '; '.join(gaps))


def _search(
  store: TrailsStore,
  query: SearchQuery,
  maximum: int | None,
  colors: Colors,
  *,
  use_pager: bool,
) -> int:
  report = _Report()
  with pager.output(enabled=use_pager) as destination:
    output = _Output(destination, colors, context=bool(query.get('before') or query.get('after')))
    cursor = None
    while not destination.closed:
      page = store.search(query, cursor)
      report.add(page)
      more = all(output.hit(hit, maximum) for hit in page['hits'])
      if page['budget_exhausted'] and not destination.paged:
        report.progress()
      cursor = page['next']
      if not more or cursor is None:
        break
  report.summarize()
  return 0 if output.matches else 1
