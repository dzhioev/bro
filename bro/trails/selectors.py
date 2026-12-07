"""Name selectors and UTC time ranges for trail queries."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from bro.trails.model import InvalidRequest, Run, timestamp

_TIME_PREFIX = re.compile(
  r"""
  ([0-9]{4})
  (?:-([0-9]{2})
    (?:-([0-9]{2})
      (?:T([0-9]{2})
        (?::([0-9]{2})
          (?::([0-9]{2})(?:\.([0-9]{1,6}))?Z?)?
        )?
      )?
    )?
  )?
  """,
  re.VERBOSE,
)


@dataclass(frozen=True)
class NameSelector:
  alternatives: tuple[str, ...]

  @classmethod
  def parse(cls, name: str, value: str) -> NameSelector:
    if not isinstance(value, str):
      raise InvalidRequest(f'{name} selector must be a string')
    try:
      value.encode('utf-8')
    except UnicodeEncodeError as error:
      raise InvalidRequest(f'{name} selector must be utf-8 text') from error
    alternatives = tuple(value.split(','))
    if '' in alternatives:
      raise InvalidRequest(f'{name} selector has an empty alternative: {value!r}')
    return cls(alternatives)

  @property
  def literals(self) -> tuple[str, ...] | None:
    if any('*' in name or '?' in name for name in self.alternatives):
      return None
    return self.alternatives

  def matches(self, value: object) -> bool:
    return isinstance(value, str) and any(
      fnmatch.fnmatchcase(value, name.replace('[', '[[]')) for name in self.alternatives
    )


@dataclass(frozen=True)
class TrailSelectors:
  harness: NameSelector | None
  bro: NameSelector | None
  provider: NameSelector | None
  model: NameSelector | None

  @classmethod
  def parse(
    cls,
    *,
    harness: str | None = None,
    bro: str | None = None,
    provider: str | None = None,
    model: str | None = None,
  ) -> TrailSelectors:
    arguments = (('harness', harness), ('bro', bro), ('provider', provider), ('model', model))
    return cls(
      *(None if value is None else NameSelector.parse(name, value) for name, value in arguments)
    )

  def matches(self, run: Run) -> bool:
    recipe = run.get('recipe', {})
    return all(
      selector is None or selector.matches(value)
      for selector, value in (
        (self.harness, run.get('harness')),
        (self.bro, run.get('bro')),
        (self.provider, recipe.get('type')),
        (self.model, recipe.get('model')),
      )
    )


def _time_bound(name: str, value: str | None) -> str | None:
  if value is None:
    return None
  match = _TIME_PREFIX.fullmatch(value) if isinstance(value, str) else None
  if match is None:
    raise InvalidRequest(f'invalid {name} time: {value!r}')
  year, month, day, hour, minute, second, fraction = match.groups()
  try:
    return timestamp(
      datetime(
        int(year),
        int(month or '1'),
        int(day or '1'),
        int(hour or '0'),
        int(minute or '0'),
        int(second or '0'),
        int((fraction or '').ljust(6, '0')),
        tzinfo=UTC,
      )
    )
  except ValueError as error:
    raise InvalidRequest(f'invalid {name} time: {value!r}') from error


@dataclass(frozen=True)
class TimeRange:
  start: str | None
  end: str | None

  @classmethod
  def parse(cls, start: str | None, end: str | None) -> TimeRange:
    start, end = _time_bound('start', start), _time_bound('end', end)
    if start is not None and end is not None and start >= end:
      raise InvalidRequest('start must be before end')
    return cls(start, end)

  def overlaps(self, first: str, last: str | None) -> bool:
    return (self.end is None or first < self.end) and (
      self.start is None or last is None or last >= self.start
    )
