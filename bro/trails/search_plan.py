"""Ordered trail segments and resumable discovery of named fork chains."""

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import NamedTuple

from bro.trails.model import Edge, InvalidRequest, TrailNotFound, is_trail_id
from bro.trails.selectors import TimeRange

type TrailKey = tuple[str, str]
type SegmentKey = tuple[str, str, int, bool, int | None]


class TrailLocation(NamedTuple):
  started_at: str
  id: str


@dataclass(frozen=True)
class SearchTrail:
  location: TrailLocation
  selected: bool
  extent: int
  fork: tuple[str, int] | None

  @classmethod
  def from_header(
    cls, trail_id: str, started_at: str, extent: int, edge: Edge | None, *, selected: bool
  ) -> 'SearchTrail':
    fork = None if edge is None else (edge['trail_id'], edge['step'])
    return cls(TrailLocation(started_at, trail_id), selected, extent, fork)


@dataclass(frozen=True)
class Segment:
  trail: TrailLocation
  selected: bool = True
  lower: int = -1
  upper: int | None = None
  last: bool = True
  broken: bool = False
  skipped: bool = False

  @property
  def key(self) -> SegmentKey:
    return self.trail.started_at, self.trail.id, self.lower, self.selected, self.upper

  @property
  def searchable(self) -> bool:
    return self.selected and not self.skipped


class NamedPlan:
  def __init__(self, names: tuple[str, ...], *, chain: bool) -> None:
    self._names = names
    self._chain = chain
    self._headers: dict[str, SearchTrail | None] = {}
    self._segments: list[Segment] | None = None
    self.discovered = False

  def discover(
    self,
    fetch: Callable[[Sequence[str]], Iterable[SearchTrail]],
    *,
    window: int,
    expired: Callable[[], bool],
  ) -> bool:
    if self._segments is not None:
      return True
    while True:
      required = self._required()
      if not required:
        self._segments = self._plan()
        self._headers.clear()
        return True
      for start in range(0, len(required), window):
        if expired():
          return False
        names = required[start : start + window]
        found = {trail.location.id: trail for trail in fetch(names)}
        self._headers.update((name, found.get(name)) for name in names)
        self.discovered = True

  def _required(self) -> list[str]:
    missing_headers = [name for name in self._names if name not in self._headers]
    if missing_headers:
      return missing_headers
    waiting: dict[str, None] = {}
    for name in self._names:
      trail = self._headers[name]
      if trail is None:
        raise TrailNotFound(name)
      if self._chain and trail.selected:
        _, _, missing = self._ancestry(trail)
        if missing is not None:
          waiting[missing] = None
    return list(waiting)

  def _ancestry(
    self, root: SearchTrail
  ) -> tuple[list[tuple[SearchTrail, int | None]], bool, str | None]:
    chain: list[tuple[SearchTrail, int | None]] = [(root, None)]
    seen = {root.location.id}
    while self._chain and (edge := chain[-1][0].fork) is not None:
      parent_id, upper = edge
      if parent_id in seen:
        return chain, True, None
      if parent_id not in self._headers:
        return chain, False, parent_id
      parent = self._headers[parent_id]
      if parent is None:
        return chain, True, None
      if upper >= parent.extent:
        chain.append((parent, parent.extent - 1))
        return chain, True, None
      chain.append((parent, upper))
      seen.add(parent_id)
    return chain, False, None

  def _plan(self) -> list[Segment]:
    roots = []
    for name in self._names:
      root = self._headers[name]
      assert root is not None
      roots.append(root)
    covered: dict[str, int | None] = {}
    broken: set[str] = set()
    segments: list[Segment] = []
    for root in sorted(roots, key=lambda trail: trail.location, reverse=True):
      if not root.selected:
        segments.append(Segment(root.location, selected=False))
        continue
      chain, cut, missing = self._ancestry(root)
      assert missing is None
      if cut:
        broken.add(root.location.id)
      for trail, upper in reversed(chain):
        trail_id = trail.location.id
        lower = covered.get(trail_id, -1)
        if lower is None or (trail_id in covered and upper is not None and upper <= lower):
          continue
        segments.append(Segment(trail.location, lower=lower, upper=upper))
        covered[trail_id] = upper
    last = {segment.trail.id: index for index, segment in enumerate(segments) if segment.selected}
    return [
      replace(segment, last=last[segment.trail.id] == index, broken=segment.trail.id in broken)
      if segment.selected
      else segment
      for index, segment in enumerate(segments)
    ]

  def remaining(self, key: SegmentKey | None, *, inclusive: bool) -> Iterator[Segment]:
    assert self._segments is not None
    for segment in self._segments:
      if key is not None:
        if segment.key != key:
          continue
        key = None
        if not inclusive:
          continue
      yield segment
    if key is not None:
      raise InvalidRequest('search cursor does not name a segment of the query')

  def encode(self) -> list:
    if self._segments is None:
      return [
        None,
        {
          name: None
          if trail is None
          else [trail.location.started_at, trail.selected, trail.extent, trail.fork]
          for name, trail in self._headers.items()
        },
      ]
    return [[[*segment.key, segment.last, segment.broken] for segment in self._segments], None]

  def decode(self, encoded: object) -> None:
    if not isinstance(encoded, list) or len(encoded) != 2:
      raise ValueError('invalid search plan')
    segments, headers = encoded
    if isinstance(headers, dict) and segments is None:
      self._headers = {name: _header(name, value) for name, value in headers.items()}
    elif isinstance(segments, list) and headers is None:
      self._segments = [_segment(value) for value in segments]
    else:
      raise ValueError('invalid search plan')


def instant(value: object) -> bool:
  return isinstance(value, str) and len(value) == 27 and TimeRange.parse(value, None).start == value


def ordinal(value: object, *, minimum: int = 0) -> bool:
  return type(value) is int and minimum <= value < 2**31


def segment_key(value: object) -> SegmentKey:
  if not isinstance(value, list) or len(value) != 5:
    raise ValueError('invalid search segment')
  started_at, trail_id, lower, selected, upper = value
  if not (
    instant(started_at)
    and is_trail_id(trail_id)
    and ordinal(lower, minimum=-1)
    and type(selected) is bool
    and (upper is None or ordinal(upper, minimum=-1))
  ):
    raise ValueError('invalid search segment')
  return started_at, trail_id, lower, selected, upper


def _segment(value: object) -> Segment:
  if not isinstance(value, list) or len(value) != 7:
    raise ValueError('invalid search segment')
  started_at, trail_id, lower, selected, upper = segment_key(value[:5])
  last, broken = value[5:]
  if type(last) is not bool or type(broken) is not bool:
    raise ValueError('invalid search segment')
  return Segment(TrailLocation(started_at, trail_id), selected, lower, upper, last, broken)


def _header(name: object, value: object) -> SearchTrail | None:
  if not isinstance(name, str) or not is_trail_id(name):
    raise ValueError('invalid search trail id')
  if value is None:
    return None
  if not isinstance(value, list) or len(value) != 4:
    raise ValueError('invalid search header')
  started_at, selected, extent, fork = value
  if not (instant(started_at) and type(selected) is bool and ordinal(extent)):
    raise ValueError('invalid search header')
  if fork is not None:
    if not (
      isinstance(fork, list)
      and len(fork) == 2
      and is_trail_id(fork[0])
      and type(fork[1]) is int
      and fork[1] >= 0
    ):
      raise ValueError('invalid search edge')
    fork = (fork[0], fork[1])
  return SearchTrail(TrailLocation(started_at, name), selected, extent, fork)
