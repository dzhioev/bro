"""The trails search pattern language and its engine forms."""

from bisect import bisect_left
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import regex

from bro.trails.model import InvalidRequest

_META = frozenset(r'\ . [ ] ( ) | * + ? { } ^ $'.split())
_LINEFEED = ord('\n')
_MAX_CODEPOINT = 0x10FFFF
_MAX_REPEAT = 255

type _Range = tuple[int, int]
type _Ranges = tuple[_Range, ...]

_DIGIT: _Ranges = ((ord('0'), ord('9')),)
_WORD: _Ranges = (*_DIGIT, (ord('A'), ord('Z')), (ord('_'), ord('_')), (ord('a'), ord('z')))
_SPACE: _Ranges = ((ord('\t'), ord('\t')), (ord('\v'), ord('\r')), (ord(' '), ord(' ')))
_CLASS_ESCAPES = {'d': _DIGIT, 'w': _WORD, 's': _SPACE}
_CONTROLS = {r'\t': '\t', r'\n': '\n', r'\r': '\r'}
_CONTROL_ESCAPES = {character: escape for escape, character in _CONTROLS.items()}


class Pattern:
  def __init__(self, source: str, *, ignore_case: bool = False) -> None:
    for character in source:
      if character == '\0':
        raise InvalidRequest('pattern contains U+0000')
      if 0xD800 <= ord(character) <= 0xDFFF:
        raise InvalidRequest(f'pattern contains a Unicode surrogate: U+{ord(character):04X}')
    self._expression = _Parser(source, ignore_case).parse()

  def compile_postgres(self) -> str:
    return '(?n)' + self._expression

  def compile_python(self) -> regex.Pattern[str]:
    try:
      return regex.compile(self._expression, regex.MULTILINE)
    except (regex.error, RecursionError) as error:
      raise InvalidRequest(f'invalid regular expression: {error}') from error


@contextmanager
def postgres_pattern_errors() -> Iterator[None]:
  """Translate a PostgreSQL regex compilation failure when executing its statement."""
  from psycopg.errors import InvalidRegularExpression

  try:
    yield
  except InvalidRegularExpression as error:
    raise InvalidRequest(str(error)) from error


def _merge(ranges: Iterable[_Range]) -> _Ranges:
  merged: list[_Range] = []
  for start, end in sorted(ranges):
    if merged and start <= merged[-1][1] + 1:
      merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    else:
      merged.append((start, end))
  return tuple(merged)


def _complement(ranges: _Ranges) -> _Ranges:
  result: list[_Range] = []
  start = 1
  for first, last in ranges:
    if start < first:
      result.append((start, first - 1))
    start = last + 1
  if start <= _MAX_CODEPOINT:
    result.append((start, _MAX_CODEPOINT))
  return tuple(result)


def _negated(ranges: _Ranges) -> _Ranges:
  return _complement(_merge((*ranges, (_LINEFEED, _LINEFEED))))


@cache
def _case_folds() -> tuple[dict[int, tuple[int, ...]], tuple[int, ...]]:
  groups: dict[int, list[int]] = {}
  for line in Path(__file__).with_name('case_folding.txt').read_text(encoding='utf-8').splitlines():
    fields = line.partition('#')[0].strip()
    if not fields:
      continue
    source, status, target, _ = fields.split(';')
    if status.strip() in ('C', 'S'):
      folded = int(target, 16)
      groups.setdefault(folded, [folded]).append(int(source, 16))
  counterparts: dict[int, tuple[int, ...]] = {}
  for group in groups.values():
    members = tuple(group)
    counterparts.update((codepoint, members) for codepoint in members)
  return counterparts, tuple(sorted(counterparts))


def _expand_case(ranges: _Ranges) -> _Ranges:
  counterparts, codepoints = _case_folds()
  additions = (
    (member, member)
    for start, end in ranges
    for codepoint in codepoints[bisect_left(codepoints, start) : bisect_left(codepoints, end + 1)]
    for member in counterparts[codepoint]
  )
  return _merge((*ranges, *additions))


def _class_character(codepoint: int) -> str:
  character = chr(codepoint)
  if character in r'[]\^-' or not character.isprintable():
    return f'\\u{codepoint:04x}' if codepoint <= 0xFFFF else f'\\U{codepoint:08x}'
  return character


def _class_members(ranges: _Ranges) -> str:
  parts: list[str] = []
  for start, end in ranges:
    parts.append(_class_character(start))
    if end == start + 1:
      parts.append(_class_character(end))
    elif end > start:
      parts.extend(('-', _class_character(end)))
  return ''.join(parts)


def _character_class(ranges: _Ranges) -> str:
  if not ranges:
    return '(?:(?!))'
  positive = f'[{_class_members(ranges)}]'
  exclusions = _complement(ranges)
  if not any(start <= _LINEFEED <= end for start, end in exclusions):
    return positive
  if exclusions == ((_LINEFEED, _LINEFEED),):
    return '.'
  negative = f'[^{_class_members(exclusions)}]'
  return min(positive, negative, key=len)


_WORD_CLASS = _character_class(_WORD)
_BOUNDARY = f'(?:(?<!{_WORD_CLASS})(?={_WORD_CLASS})|(?<={_WORD_CLASS})(?!{_WORD_CLASS}))'


def _escape(character: str) -> str:
  if character in _META:
    return '\\' + character
  return _CONTROL_ESCAPES.get(character, character)


class _Parser:
  def __init__(self, source: str, ignore_case: bool) -> None:
    self.source = source
    self.ignore_case = ignore_case
    self.position = 0

  def _peek(self) -> str:
    return self.source[self.position : self.position + 1]

  def _take(self) -> str:
    character = self._peek()
    self.position += bool(character)
    return character

  def _consume(self, token: str) -> bool:
    if self.source.startswith(token, self.position):
      self.position += len(token)
      return True
    return False

  def _error(self, reason: str) -> InvalidRequest:
    return InvalidRequest(f'{reason} at pattern offset {self.position}')

  def parse(self) -> str:
    parts: list[str] = []
    depth = 0
    repeatable = False
    while character := self._take():
      if character == '(':
        self._group()
        parts.append('(?:')
        depth += 1
        repeatable = False
      elif character == ')':
        if not depth:
          raise self._error('unmatched closing parenthesis')
        parts.append(')')
        depth -= 1
        repeatable = True
      elif character == '|':
        parts.append('|')
        repeatable = False
      elif character in '*+?{':
        if not repeatable:
          raise self._error('quantifier without an operand')
        quantifier = self._repetition() if character == '{' else character
        if self._consume('?'):
          raise self._error('lazy quantifier')
        if self._consume('+'):
          raise self._error('possessive quantifier')
        if parts[-1] in ('^', '$'):
          parts[-1] = f'(?:{parts[-1]})'
        parts.append(quantifier)
        repeatable = False
      else:
        parts.append(self._atom(character))
        repeatable = True
    if depth:
      raise self._error('unclosed group')
    return ''.join(parts)

  def _group(self) -> None:
    if not self._consume('?') or self._consume(':'):
      return
    if any(self.source.startswith(token, self.position) for token in ('=', '!', '<=', '<!')):
      raise self._error('lookaround')
    if self._consume('P='):
      raise self._error('named backreference')
    if self._consume('<') or self._consume('P<') or self._consume("'"):
      raise self._error('named group')
    character = self._peek()
    if character and (character in 'R&0123456789' or self.source.startswith('P>', self.position)):
      raise self._error('subroutine group')
    reason = {
      '>': 'atomic group',
      '#': 'comment group',
      '(': 'conditional group',
      '|': 'branch reset group',
    }
    if character and (character.isalpha() or character == '-'):
      raise self._error('inline flags')
    raise self._error(reason.get(character, 'unsupported group construct'))

  def _number(self) -> int:
    start = self.position
    while (character := self._peek()) and '0' <= character <= '9':
      self.position += 1
    if start == self.position:
      raise self._error('bounded repetition needs a decimal bound')
    digits = self.source[start : self.position].lstrip('0')
    bound = int(digits or '0') if len(digits) <= len(str(_MAX_REPEAT)) else _MAX_REPEAT + 1
    if bound > _MAX_REPEAT:
      raise self._error(f'bounded repetition exceeds {_MAX_REPEAT}')
    return bound

  def _repetition(self) -> str:
    minimum = self._number()
    if self._consume('}'):
      return f'{{{minimum}}}'
    if self._consume(','):
      if self._consume('}'):
        return f'{{{minimum},}}'
      maximum = self._number()
      if maximum < minimum:
        raise self._error('reversed repetition bounds')
      if self._consume('}'):
        return f'{{{minimum},{maximum}}}'
    raise self._error('malformed bounded repetition')

  def _atom(self, character: str) -> str:
    if character == '[':
      return _character_class(self._bracket_class())
    if character == '\\':
      if self._consume('b'):
        return _BOUNDARY
      member = self._escaped_member()
      if isinstance(member, tuple):
        return _character_class(member)
      character = chr(member)
    elif character in '.^$':
      return character
    elif character in ']}':
      raise self._error(f'unmatched {character!r}')
    if self.ignore_case:
      counterparts, _ = _case_folds()
      if members := counterparts.get(ord(character)):
        return _character_class(_merge((member, member) for member in members))
    return _escape(character)

  def _escaped_member(self) -> int | _Ranges:
    character = self._take()
    if not character:
      raise self._error('trailing backslash')
    if character in _META:
      return ord(character)
    escape = '\\' + character
    if escape in _CONTROLS:
      return ord(_CONTROLS[escape])
    if character.isascii() and (ranges := _CLASS_ESCAPES.get(character.lower())):
      return _negated(ranges) if character.isupper() else ranges
    if character in '123456789gk':
      raise self._error('backreference')
    if character in 'pP':
      raise self._error(f'Unicode property escape \\{character}')
    if character == 'b':
      raise self._error(r'word boundary \b inside a bracket class')
    raise self._error(f'unsupported escape \\{character}')

  def _class_member(self) -> int | _Ranges:
    character = self._take()
    if not character or character == ']':
      raise self._error('unclosed bracket class' if not character else 'missing range endpoint')
    if character == '[':
      reason = {
        ':': 'POSIX character class',
        '.': 'POSIX collating element',
        '=': 'POSIX equivalence class',
      }
      raise self._error(reason.get(self._peek(), 'nested bracket class'))
    if character == '\\':
      return self._escaped_member()
    return ord(character)

  def _bracket_class(self) -> _Ranges:
    negate = self._consume('^')
    literals: list[_Range] = []
    escapes: list[_Range] = []
    while not self._consume(']'):
      member = self._class_member()
      if self._peek() == '-' and not self.source.startswith('-]', self.position):
        self._take()
        end = self._class_member()
        if not isinstance(member, int) or not isinstance(end, int):
          raise self._error('range endpoints must be literal characters')
        if end < member:
          raise self._error('reversed character range')
        if member < _LINEFEED < end:
          literals.extend(((member, _LINEFEED - 1), (_LINEFEED + 1, end)))
        else:
          literals.append((member, end))
      elif isinstance(member, int):
        literals.append((member, member))
      else:
        escapes.extend(member)
    if not literals and not escapes:
      raise self._error('empty bracket class')
    members = _merge(literals)
    if self.ignore_case:
      members = _expand_case(members)
    ranges = _merge((*members, *escapes))
    return _negated(ranges) if negate else ranges
