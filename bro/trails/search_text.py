"""Derive search entries from projected messages and match them line by line."""

import json
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from time import monotonic
from typing import Any, Literal, NotRequired, TypedDict

import regex
from dateutil.parser import isoparser

from bro.llm import wires
from bro.trails.model import BuildStamp, InvalidRequest, search_revisions, timestamp
from bro.trails.projectors import IndexState, Message, MessageType, Projector

# Bump when derivation or its YAML rendering changes the persisted text.
TEXT_REVISION = 1
MAX_CONTEXT_LINES = 20

_MATCH_TIMEOUT_SECONDS = 2
_MAX_MATCHING_LINES = 50
_WINDOW_WIDTH = 400
_INDEXED_TYPES = frozenset(
  {
    'user_input',
    'assistant',
    'reasoning',
    'tool_call',
    'tool_result',
    'error',
    'notification',
    'system_prompt',
  }
)
_TOOL_TYPES = frozenset({'tool_call', 'tool_result'})
_ISO_TIMESTAMP = isoparser(sep='T')
_ISO_INSTANT = re.compile(
  r'(?P<date>[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|[0-9]{4}|-?[0-9]{3}|-W[0-9]{2}-[0-9]|W[0-9]{3}))'
  r'T(?P<clock>[0-9]{2}(?::[0-9]{2}(?::[0-9]{2})?|[0-9]{2}(?:[0-9]{2})?)?)'
  r'(?:[.,](?P<fraction>[0-9]+))?(?P<offset>Z|[-+][0-9]{2}(?::?[0-9]{2})?)'
)
_CLOCK_UNIT_MICROSECONDS = {2: 3_600_000_000, 4: 60_000_000, 6: 1_000_000}


class _Location(TypedDict):
  trail_id: str
  step: int
  position: int
  type: MessageType
  tool_name: NotRequired[str]
  event: NotRequired[str]
  ts: NotRequired[str]


class SearchEntry(_Location):
  call_id: NotRequired[str]
  text: str


class SearchLine(TypedDict):
  text: str
  match: bool
  spans: list[tuple[int, int]]
  clipped_start: NotRequired[bool]
  clipped_end: NotRequired[bool]


class SearchHit(_Location):
  lines: list[SearchLine]
  truncated: NotRequired[bool]


class MissingSearchWire(ValueError):
  def __init__(self, wire: object) -> None:
    if not isinstance(wire, str):
      raise ValueError('missing wire must be text')
    try:
      wire.encode('utf-8')
    except UnicodeEncodeError as error:
      raise ValueError('missing wire must be valid utf-8 text') from error
    self.wire = wire
    super().__init__(f'no decoder installed for wire {wire!r}')


class EntryMatchTimeout(TimeoutError):
  pass


def search_by(projector: Projector) -> str:
  return f'{projector.format}@{projector.messages_revision}/text@{TEXT_REVISION}'


def search_state(
  stamp: BuildStamp | None, extent: int, projector: Projector | None
) -> IndexState | Literal['incomparable']:
  if stamp is None:
    return 'absent'
  if projector is None:
    return 'newer'
  messages, text = search_revisions(stamp['by'], projector.format)
  older = messages < projector.messages_revision or text < TEXT_REVISION
  newer = messages > projector.messages_revision or text > TEXT_REVISION
  if older and newer:
    return 'incomparable'
  if newer:
    return 'newer'
  if older:
    return 'older'
  return 'current' if stamp['through'] == extent else 'behind'


def failure_active(stamp: BuildStamp) -> bool:
  failure = stamp.get('failed')
  if failure is None:
    return False
  if 'missing_wire' in failure:
    try:
      wires.registry.get(failure['missing_wire'])
    except wires.WireUnavailable:
      return True
    return False
  return True


def derive_entries(trail_id: str, step: int, messages: Iterable[Message]) -> list[SearchEntry]:
  entries: list[SearchEntry] = []
  for position, message in enumerate(messages):
    if 'missing_wire' in message:
      raise MissingSearchWire(message['missing_wire'])
    kind = message['type']
    if kind not in _INDEXED_TYPES:
      continue
    value = message.get('arguments' if kind == 'tool_call' else 'content')
    text = _value_text(value, decode_json=kind in _TOOL_TYPES).replace('\0', '\ufffd').rstrip('\n')
    if not text and kind != 'tool_call':
      continue
    entry: SearchEntry = {
      'trail_id': trail_id,
      'step': step,
      'position': position,
      'type': kind,
      'text': text,
    }
    if (tool_name := message.get('tool_name')) is not None:
      entry['tool_name'] = tool_name
    if (call_id := message.get('call_id')) is not None:
      entry['call_id'] = call_id
    if (event := message.get('event')) is not None:
      entry['event'] = event
    if (instant := _normalize_timestamp(message['ts'])) is not None:
      entry['ts'] = instant
    entries.append(entry)
  return entries


def _normalize_timestamp(value: str | None) -> str | None:
  if value is None:
    return None
  match = _ISO_INSTANT.fullmatch(value)
  if match is None:
    return None
  date_text, clock, fraction, offset = match.groups()
  try:
    if 'W' in date_text:
      # dateutil accepts week 53 even in ISO years that have only 52 weeks.
      date_text = date.fromisoformat(date_text).isoformat()
    instant = _ISO_TIMESTAMP.isoparse(f'{date_text}T{clock}{offset}')
    if fraction is not None:
      if clock.startswith('24') and fraction.strip('0'):
        return None
      unit = _CLOCK_UNIT_MICROSECONDS[len(clock.replace(':', ''))]
      instant += timedelta(microseconds=_fraction_microseconds(fraction, unit))
    return timestamp(instant)
  except (ValueError, OverflowError):
    return None


def _fraction_microseconds(digits: str, unit: int) -> int:
  microseconds = 0
  for digit in reversed(digits):
    microseconds = (int(digit) * unit + microseconds) // 10
  return microseconds


def _value_text(value: Any, *, decode_json: bool) -> str:
  if value is None:
    return ''
  if isinstance(value, str):
    return _tool_text(value) if decode_json else value
  if isinstance(value, list) and all(
    isinstance(block, dict) and isinstance(block.get('type'), str) for block in value
  ):
    parts: list[str] = []
    for block in value:
      if block['type'] == 'text':
        text = block.get('text')
        if not isinstance(text, str):
          raise ValueError('content block of type text must carry a string')
        parts.append(text)
    return '\n'.join(parts)
  return yaml_block(value)


def _tool_text(value: str) -> str:
  trimmed = value.strip()
  if not trimmed.startswith(('{', '[')):
    return value
  try:
    rendered = yaml_block(json.loads(trimmed))
    rendered.encode('utf-8')
  except (ValueError, RecursionError):
    return value
  return rendered


def match_entry(
  entry: SearchEntry,
  pattern: regex.Pattern[str],
  *,
  before: int = 0,
  after: int = 0,
) -> list[SearchHit]:
  if not (0 <= before <= MAX_CONTEXT_LINES and 0 <= after <= MAX_CONTEXT_LINES):
    raise InvalidRequest(f'context must be between 0 and {MAX_CONTEXT_LINES} lines')
  text = entry['text']
  if not text:
    return []
  deadline = monotonic() + _MATCH_TIMEOUT_SECONDS
  try:
    matching, cutoff = _matching_lines(
      text,
      pattern.finditer(text, concurrent=True, timeout=_MATCH_TIMEOUT_SECONDS),
      deadline,
    )
    _check_deadline(deadline)
    hits = _render_hits(entry, matching, cutoff, before, after, deadline)
    _check_deadline(deadline)
  except TimeoutError as error:
    raise EntryMatchTimeout(
      f'matching timed out at {entry["trail_id"]}:{entry["step"]} position {entry["position"]}'
    ) from error
  return hits


def _check_deadline(deadline: float) -> None:
  if monotonic() >= deadline:
    raise TimeoutError('entry deadline expired')


def _render_hits(
  entry: SearchEntry,
  matching: dict[int, '_LineWindow'],
  cutoff: int | None,
  before: int,
  after: int,
  deadline: float,
) -> list[SearchHit]:
  text = entry['text']
  hits: list[SearchHit] = []
  for start, stop in _hit_ranges(text, matching, before, after, cutoff, deadline):
    hit: SearchHit = {
      'trail_id': entry['trail_id'],
      'step': entry['step'],
      'position': entry['position'],
      'type': entry['type'],
      'lines': [],
    }
    for key in ('tool_name', 'event', 'ts'):
      if (value := entry.get(key)) is not None:
        hit[key] = value
    while start < stop:
      window = matching.get(start)
      matched = window is not None
      if window is None:
        window = _LineWindow.open(text, start, start)
      hit['lines'].append(window.render(text, matched))
      _check_deadline(deadline)
      start = window.stop + 1
    hits.append(hit)
  if cutoff is not None:
    hits[-1]['truncated'] = True
  return hits


@dataclass
class _LineWindow:
  start: int
  stop: int
  visible_start: int
  visible_stop: int
  spans: list[tuple[int, int]] = field(default_factory=list)

  @classmethod
  def open(cls, text: str, start: int, first_match: int) -> '_LineWindow':
    stop = _line_end(text, start)
    visible_start = start
    if stop - start > _WINDOW_WIDTH:
      visible_start = max(start, first_match - _WINDOW_WIDTH // 2)
    return cls(start, stop, visible_start, min(stop, visible_start + _WINDOW_WIDTH))

  def add_span(self, start: int, stop: int) -> None:
    start = max(self.start, start)
    stop = min(self.stop, stop)
    if start == stop:
      if not self.visible_start <= start <= self.visible_stop:
        return
      if start == self.visible_stop < self.stop:
        return
    else:
      start = max(start, self.visible_start)
      stop = min(stop, self.visible_stop)
      if start >= stop:
        return
    offset = self.visible_start - int(self.visible_start > self.start)
    self.spans.append((start - offset, stop - offset))

  def render(self, text: str, matched: bool) -> SearchLine:
    clipped_start = self.visible_start > self.start
    clipped_end = self.visible_stop < self.stop
    visible = text[self.visible_start : self.visible_stop]
    line: SearchLine = {'text': visible, 'match': matched, 'spans': self.spans}
    if clipped_start or clipped_end:
      line['text'] = ('…' if clipped_start else '') + visible + ('…' if clipped_end else '')
      line['clipped_start'] = clipped_start
      line['clipped_end'] = clipped_end
    return line


def _line_end(text: str, start: int) -> int:
  stop = text.find('\n', start)
  return len(text) if stop < 0 else stop


def _matching_lines(
  text: str,
  matches: Iterable[regex.Match[str]],
  deadline: float,
) -> tuple[dict[int, _LineWindow], int | None]:
  lines: dict[int, _LineWindow] = {}
  line: _LineWindow | None = None
  for match in matches:
    _check_deadline(deadline)
    start, stop = match.span()
    if line is None or start > line.stop:
      line_start = text.rfind('\n', 0 if line is None else line.stop, start) + 1
      if len(lines) == _MAX_MATCHING_LINES:
        return lines, line_start
      line = lines[line_start] = _LineWindow.open(text, line_start, start)
    while True:
      line.add_span(start, stop)
      if stop <= line.stop + 1:
        break
      line_start = line.stop + 1
      if len(lines) == _MAX_MATCHING_LINES:
        return lines, line_start
      _check_deadline(deadline)
      line = lines[line_start] = _LineWindow.open(text, line_start, start)
  return lines, None


def _hit_ranges(
  text: str,
  matching: dict[int, _LineWindow],
  before: int,
  after: int,
  cutoff: int | None,
  deadline: float,
) -> Iterator[tuple[int, int]]:
  limit = len(text) if cutoff is None else cutoff
  group: tuple[int, int] | None = None
  for line in matching.values():
    start, stop = line.start, min(limit, line.stop + 1)
    for _ in range(before):
      if start == 0:
        break
      start = text.rfind('\n', 0, start - 1) + 1
      _check_deadline(deadline)
    for _ in range(after):
      if stop == limit:
        break
      stop = min(limit, _line_end(text, stop) + 1)
      _check_deadline(deadline)
    if group is None:
      group = start, stop
    elif start <= group[1]:
      group = group[0], max(group[1], stop)
    else:
      yield group
      group = start, stop
  if group is not None:
    yield group


_INDENT = 2

# what a YAML 1.1 or 1.2 parser resolves to something other than a string
_RESOLVED_AS_NON_STRING = re.compile(
  r"""^(?:
    [~=]|<<
    |(?:null|Null|NULL|true|True|TRUE|false|False|FALSE|yes|Yes|YES|no|No|NO
       |on|On|ON|off|Off|OFF|y|Y|n|N)
    |[-+]?(?:0b[01_]+|0o?[0-7_]*|0x[0-9a-fA-F_]+|[0-9][0-9_]*(?::[0-5]?[0-9])*)
    |[-+]?(?:[0-9][0-9_]*)?\.[0-9_]*(?:[eE][-+]?[0-9]+)?
    |[-+]?[0-9][0-9_]*(?:\.[0-9_]*)?[eE][-+]?[0-9]+
    |[-+]?\.(?:inf|Inf|INF|nan|NaN|NAN)
    |[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[Tt ].*)?
  )$""",
  re.VERBOSE,
)
# YAML 1.1 treats U+2028 and U+2029 as line breaks even inside quoted scalars.
_ESCAPE_IN_YAML = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufffe\uffff]')
_INDICATORS = frozenset("""-?:,[]{}#&*!|>'"%@`""")


def yaml_flow(value: Any) -> str:
  """One-line YAML: flow collections, and quotes around any string with a line break."""
  if isinstance(value, dict):
    entries = (
      f'{_string(_key(name), in_flow=True)}: {yaml_flow(item)}' for name, item in value.items()
    )
    return '{' + ', '.join(entries) + '}'
  if isinstance(value, list):
    return '[' + ', '.join(yaml_flow(item) for item in value) + ']'
  return _scalar(value, in_flow=True)


def yaml_block(value: Any) -> str:
  """Multi-line YAML: one entry per line, strings with line breaks as literal scalars.

  Ends with a line break, which a trailing literal block needs to keep its own final one.
  """
  return _block(value, 0) + '\n'


def render_yaml(value: Any, *, width: int) -> str:
  """`flow` where it fits `width` and no string carries a line break, `block` otherwise."""
  if not _has_line_break(value):
    line = yaml_flow(value)
    if len(line) <= width:
      return line
  return yaml_block(value)


def _block(value: Any, indent: int) -> str:
  pad = ' ' * indent
  if isinstance(value, dict) and len(value) > 0:
    return '\n'.join(
      _entry(f'{pad}{_string(_key(name), in_flow=False)}:', item, indent)
      for name, item in value.items()
    )
  if isinstance(value, list) and len(value) > 0:
    return '\n'.join(_sequence_entry(item, indent) for item in value)
  if isinstance(value, str) and _fits_literal(value):
    return pad + _literal(value, indent + _INDENT)
  return pad + _inline(value)


def _entry(prefix: str, item: Any, indent: int) -> str:
  if isinstance(item, str) and _fits_literal(item):
    return f'{prefix} {_literal(item, indent + _INDENT)}'
  if isinstance(item, (dict, list)) and len(item) > 0:
    return f'{prefix}\n{_block(item, indent + _INDENT)}'
  return f'{prefix} {_inline(item)}'


def _inline(value: Any) -> str:
  """The one-line rendering of a value an entry of a block carries."""
  if isinstance(value, (dict, list)):
    return yaml_flow(value)
  return _scalar(value, in_flow=False)


def _sequence_entry(item: Any, indent: int) -> str:
  prefix = f'{" " * indent}-'
  if isinstance(item, (dict, list)) and len(item) > 0:
    nested = _block(item, indent + _INDENT)
    return f'{prefix} {nested[indent + _INDENT :]}'
  return _entry(prefix, item, indent)


def _literal(text: str, indent: int) -> str:
  """A literal block scalar: its header, then the content indented to `indent`."""
  pad = ' ' * indent
  trailing = len(text) - len(text.rstrip('\n'))
  body = text[: len(text) - trailing]
  header = '|' if trailing == 1 else '|-' if trailing == 0 else '|+'
  if body.lstrip('\n').startswith((' ', '\t')):
    # content opening on whitespace needs the indentation spelled out, relative to the
    # entry the block belongs to
    header += str(_INDENT)
  lines = [header]
  lines.extend(f'{pad}{line}' if len(line) > 0 else '' for line in body.split('\n'))
  lines.extend('' for _ in range(max(trailing - 1, 0)))
  return '\n'.join(lines)


def _fits_literal(text: str) -> bool:
  if '\n' not in text or len(text.strip()) == 0:
    return False
  if _ESCAPE_IN_YAML.search(text) is not None:
    return False
  # a whitespace-only line is indistinguishable from an empty one once indented
  return all(len(line.strip()) > 0 or len(line) == 0 for line in text.split('\n'))


def _scalar(value: Any, *, in_flow: bool) -> str:
  if value is None:
    return 'null'
  if value is True:
    return 'true'
  if value is False:
    return 'false'
  if isinstance(value, str):
    return _string(value, in_flow=in_flow)
  if isinstance(value, int):
    return str(value)
  if isinstance(value, float):
    if not math.isfinite(value):
      raise ValueError(f'display value is not finite: {value!r}')
    rendered = repr(value)
    # exponent form needs its decimal point spelled out to read back as a float
    return rendered if '.' in rendered else rendered.replace('e', '.0e')
  raise TypeError(f'display value has no YAML rendering: {value!r}')


def _string(text: str, *, in_flow: bool) -> str:
  if _fits_plain(text, in_flow=in_flow):
    return text
  quoted = json.dumps(text, ensure_ascii=False)
  return _ESCAPE_IN_YAML.sub(lambda match: f'\\u{ord(match[0]):04x}', quoted)


def _fits_plain(text: str, *, in_flow: bool) -> bool:
  if len(text) == 0 or text != text.strip():
    return False
  if _RESOLVED_AS_NON_STRING.match(text) is not None:
    return False
  if '\t' in text or '\n' in text or _ESCAPE_IN_YAML.search(text) is not None:
    return False
  first = text[0]
  # an indicator opens a plain scalar only where nothing can follow it as one: a flow
  # collection reads even `?x` as a key marker, block context only `? x`
  openers = '-' if in_flow else '-?:'
  if first in _INDICATORS and not (first in openers and len(text) > 1 and text[1] != ' '):
    return False
  if ': ' in text or text.endswith(':') or ' #' in text:
    return False
  return not (in_flow and any(character in text for character in ',[]{}:'))


def _key(name: Any) -> str:
  if not isinstance(name, str):
    raise TypeError(f'display mapping key is not a string: {name!r}')
  return name


def _has_line_break(value: Any) -> bool:
  if isinstance(value, dict):
    return any(_has_line_break(item) for item in value.values())
  if isinstance(value, list):
    return any(_has_line_break(item) for item in value)
  return isinstance(value, str) and '\n' in value
