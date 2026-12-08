"""Search queries and the resumable walk over trails and their entries."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
from time import monotonic
from typing import Literal, NamedTuple, NotRequired, TypedDict, cast

import regex

from bro.trails.derivations import CoverageCounts, count_coverage, empty_coverage, stamp_state
from bro.trails.model import (
  BuildStamp,
  InvalidRequest,
  Record,
  canonical_json_bytes,
  is_trail_id,
)
from bro.trails.pattern import Pattern
from bro.trails.projectors import IndexState, Projector
from bro.trails.search_plan import (
  NamedPlan,
  SearchTrail,
  Segment,
  SegmentKey,
  instant,
  ordinal,
  segment_key,
)
from bro.trails.search_text import (
  MAX_CONTEXT_LINES,
  EntryMatchTimeout,
  SearchEntry,
  SearchHit,
  SearchKey,
  match_entry,
)
from bro.trails.selectors import NameSelector, TimeRange, TrailSelectors

_PAGE_SECONDS = 5.0
_PAGE_CHARACTERS = 1_000_000
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 500
HEADER_WINDOW = 128
_INITIAL_BATCH = 4
_MAX_BATCH = 128


class SearchQuery(TypedDict):
  pattern: str
  ignore_case: NotRequired[bool]
  trails: NotRequired[list[str]]
  chain: NotRequired[bool]
  harness: NotRequired[str | None]
  bro: NotRequired[str | None]
  provider: NotRequired[str | None]
  model: NotRequired[str | None]
  start: NotRequired[str | None]
  end: NotRequired[str | None]
  types: NotRequired[str | None]
  tool: NotRequired[str | None]
  system_prompts: NotRequired[bool]
  before: NotRequired[int]
  after: NotRequired[int]


class SearchCoverage(CoverageCounts):
  trails: int


class SearchSkip(TypedDict):
  trail_id: str
  step: NotRequired[int]
  position: NotRequired[int]


class SearchPage(TypedDict):
  hits: list[SearchHit]
  next: str | None
  reached: str | None
  budget_exhausted: bool
  skipped: list[SearchSkip]
  coverage: SearchCoverage


type EntryKey = tuple[int, int]
type FilePosition = tuple[str, int]


def _selector(name: str, value: str | None) -> NameSelector | None:
  return None if value is None else NameSelector.parse(name, value)


class Search:
  def __init__(self, query: SearchQuery) -> None:
    if not isinstance(query, dict) or not query.keys() <= SearchQuery.__annotations__.keys():
      raise InvalidRequest('invalid search query fields')
    if not isinstance(query.get('pattern'), str):
      raise InvalidRequest('pattern must be a string')
    for name in ('ignore_case', 'chain', 'system_prompts'):
      if name in query and type(query.get(name)) is not bool:
        raise InvalidRequest(f'{name} must be a boolean')
    for name in ('before', 'after'):
      value = query.get(name)
      if name in query and (type(value) is not int or not 0 <= value <= MAX_CONTEXT_LINES):
        raise InvalidRequest(f'{name} context must be between 0 and {MAX_CONTEXT_LINES} lines')
    trails = query.get('trails', [])
    if not isinstance(trails, list) or any(
      not isinstance(trail, str) or not is_trail_id(trail) for trail in trails
    ):
      raise InvalidRequest('trails must be a list of trail ids')
    self.trails = tuple(dict.fromkeys(trails))
    self.chain = query.get('chain', False)
    self.selectors = TrailSelectors.parse(
      harness=query.get('harness'),
      bro=query.get('bro'),
      provider=query.get('provider'),
      model=query.get('model'),
    )
    self.time = TimeRange.parse(query.get('start'), query.get('end'))
    self.types = _selector('types', query.get('types'))
    self.tool = _selector('tool', query.get('tool'))
    self.system_prompts = query.get('system_prompts', False) or (
      self.types is not None and 'system_prompt' in self.types.alternatives
    )
    self.before = query.get('before', 0)
    self.after = query.get('after', 0)
    self.pattern = Pattern(query['pattern'], ignore_case=query.get('ignore_case', False))
    self.fingerprint = sha256(canonical_json_bytes(query)).hexdigest()

  def matches(self, entry: SearchKey) -> bool:
    kind = entry['type']
    prompt = kind == 'system_prompt' or (
      kind == 'notification' and entry.get('event') == 'prompt_snapshot'
    )
    if prompt and not self.system_prompts:
      return False
    if self.types is not None and not (
      self.types.matches(kind) or prompt and self.types.matches('system_prompt')
    ):
      return False
    if self.tool is not None and (
      kind not in ('tool_call', 'tool_result') or not self.tool.matches(entry.get('tool_name'))
    ):
      return False
    started, ended = self.time.start, self.time.end
    stamp = entry.get('ts')
    return (started is None and ended is None) or (
      stamp is not None
      and (started is None or started <= stamp)
      and (ended is None or stamp < ended)
    )


@dataclass(frozen=True)
class SearchStatus:
  extent: int
  state: IndexState
  stamp: BuildStamp | None
  earlier_entries: bool = False

  @classmethod
  def read(
    cls,
    trail_id: str,
    extent: int,
    record: Record,
    stamp: BuildStamp | None,
    projector_for: Callable[[Record], Projector | None],
    *,
    earlier_entries: bool = False,
  ) -> SearchStatus:
    return cls(
      extent,
      stamp_state('search', stamp, trail_id, extent, projector_for(record)),
      stamp,
      earlier_entries,
    )

  @property
  def build(self) -> str | None:
    return None if self.stamp is None else self.stamp['build']

  @property
  def older(self) -> bool:
    return self.state == 'older' or self.earlier_entries


@dataclass(frozen=True)
class Visit:
  build: str | None
  older: bool


type CoverageState = Literal['current', 'behind', 'older', 'absent', 'failed']
_COVERAGE_STATES: tuple[CoverageState, ...] = ('current', 'behind', 'older', 'absent', 'failed')


class Completion(NamedTuple):
  trail_id: str
  started_at: str
  state: CoverageState
  rows_behind: int


@dataclass(frozen=True)
class Position:
  segment: SegmentKey
  inside: bool
  after: EntryKey | None
  file: FilePosition | None = None


@dataclass(frozen=True)
class _Passage:
  position: Position
  reached: str
  visits: dict[str, Visit]
  skipped_trails: set[str]
  hit_count: int
  skip_count: int


class Walk:
  def __init__(self, search: Search, cursor: str | None, limit: int | None) -> None:
    if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_LIMIT):
      raise InvalidRequest(f'limit must be between 1 and {_MAX_LIMIT}')
    self.search = search
    self.limit = _DEFAULT_LIMIT if limit is None else limit
    self.position: Position | None = None
    self.visits: dict[str, Visit] = {}
    self.named = NamedPlan(search.trails, chain=search.chain) if search.trails else None
    self._skipped_trails: set[str] = set()
    self.batch_size = _INITIAL_BATCH
    self.header_size = HEADER_WINDOW
    self.resume_single = False
    self.pending: list[Completion] = []
    self._unpublished_reached: str | None = None
    self._first_unsettled: _Passage | None = None
    self.reached: str | None = None
    if cursor is not None:
      self._decode(cursor)
    self.hits: list[SearchHit] = []
    self.skipped: list[SearchSkip] = []
    self.coverage: SearchCoverage = {**empty_coverage(), 'trails': 0}
    self._progressed = False
    self._entries = 0
    self._characters = 0
    self._deadline = 0.0

  @property
  def deadline(self) -> float:
    return self._deadline

  @property
  def progressed(self) -> bool:
    return self._progressed or (self.named is not None and self.named.discovered)

  def start(self) -> None:
    self._deadline = monotonic() + _PAGE_SECONDS

  def full(self) -> bool:
    return (
      self._entries >= self.limit
      or self._characters > _PAGE_CHARACTERS
      or self.remaining_seconds() <= 0
    )

  def remaining_seconds(self) -> float:
    return self.deadline - monotonic()

  def remaining_named(self) -> Iterator[Segment]:
    assert self.named is not None
    position = self.position
    for segment in self.named.remaining(
      None if position is None else position.segment,
      inclusive=position is not None and position.inside,
    ):
      yield replace(segment, skipped=True) if segment.trail.id in self._skipped_trails else segment

  def remaining_trails(self, trails: Iterable[SearchTrail]) -> Iterator[Segment]:
    position = self.position
    for trail in trails:
      if position is not None and (
        trail.location > position.segment[:2]
        or trail.location == position.segment[:2]
        and not position.inside
      ):
        continue
      yield Segment(trail.location, selected=trail.selected)

  def after(self, segment: Segment) -> EntryKey:
    if (
      self.position is not None
      and self.position.segment == segment.key
      and self.position.after is not None
    ):
      return self.position.after
    return segment.lower, 2**31 - 1

  def enter(self, segment: Segment) -> None:
    if self.position is None or self.position.segment != segment.key:
      self.position = Position(segment.key, inside=True, after=None)

  def observe(self, segment: Segment, status: SearchStatus) -> None:
    self.visits.setdefault(segment.trail.id, Visit(status.build, status.older))

  def advance(
    self, segment: Segment, step: int, position: int, *, file: FilePosition | None = None
  ) -> None:
    self.position = Position(segment.key, inside=True, after=(step, position), file=file)
    self._progressed = True

  def offset(self, segment: Segment, build: str | None) -> int:
    if self.position is not None and self.position.segment == segment.key:
      file = self.position.file
      if file is not None and file[0] == build:
        return file[1]
    return 0

  def match(self, entry: SearchEntry, pattern: regex.Pattern[str]) -> None:
    try:
      hits = match_entry(entry, pattern, before=self.search.before, after=self.search.after)
    except EntryMatchTimeout:
      self.skipped.append(
        {'trail_id': entry['trail_id'], 'step': entry['step'], 'position': entry['position']}
      )
      return
    if hits:
      self.hits.extend(hits)
      self._entries += 1
      self._characters += sum(len(line['text']) for hit in hits for line in hit['lines'])

  def passed(self, segment: Segment) -> None:
    self.position = Position(segment.key, inside=False, after=None)
    self._progressed = True
    if self.pending:
      self._unpublished_reached = segment.trail.started_at
      if self._first_unsettled is None:
        self._first_unsettled = _Passage(
          self.position,
          segment.trail.started_at,
          self.visits.copy(),
          self._skipped_trails.copy(),
          len(self.hits),
          len(self.skipped),
        )
    else:
      self.reached = segment.trail.started_at

  def complete(self, segment: Segment, status: SearchStatus) -> None:
    if not segment.last:
      return
    visit = self.visits[segment.trail.id]
    if segment.broken:
      completion = Completion(segment.trail.id, segment.trail.started_at, 'failed', 0)
    else:
      counts = empty_coverage()
      count_coverage(
        counts,
        status.state,
        status.stamp,
        status.extent,
        earlier_entries=status.earlier_entries or visit.older or status.build != visit.build,
      )
      state: CoverageState = next(state for state in _COVERAGE_STATES if counts[state])
      completion = Completion(
        segment.trail.id, segment.trail.started_at, state, counts['rows_behind']
      )
    self.pending.append(completion)

  def settle(self, builds: Mapping[str, str | None]) -> None:
    for completion in self.pending:
      self._progressed = True
      visit = self.visits.pop(completion.trail_id)
      state = completion.state
      if state != 'failed' and builds.get(completion.trail_id) != visit.build:
        state = 'older'
      self.coverage[state] += 1
      self.coverage['trails'] += 1
      if state in ('absent', 'behind'):
        self.coverage['rows_behind'] += completion.rows_behind
      self.reached = completion.started_at
    self.pending.clear()
    self._first_unsettled = None
    if self._unpublished_reached is not None:
      self.reached = self._unpublished_reached
      self._unpublished_reached = None

  def forget(self, segment: Segment) -> None:
    if segment.last:
      self.visits.pop(segment.trail.id, None)

  def skip(self, segment: Segment) -> None:
    self.visits.pop(segment.trail.id, None)
    if self.named is not None and not segment.last:
      self._skipped_trails.add(segment.trail.id)
    self.skipped.append({'trail_id': segment.trail.id})
    self.passed(segment)

  def resize(self, *, grow: bool) -> None:
    self.batch_size = min(_MAX_BATCH, self.batch_size * 2) if grow else max(1, self.batch_size // 2)

  def _restore_publishable_prefix(self) -> None:
    passage = self._first_unsettled
    if passage is None:
      return
    self.position = passage.position
    self._unpublished_reached = passage.reached
    self.visits = passage.visits
    self._skipped_trails = passage.skipped_trails
    del self.hits[passage.hit_count :]
    del self.skipped[passage.skip_count :]
    del self.pending[1:]
    self._first_unsettled = None

  def page(self, *, finished: bool = False, budget_exhausted: bool = False) -> SearchPage:
    self._restore_publishable_prefix()
    assert not finished or not self.pending
    return {
      'hits': self.hits,
      'next': None if finished else self._encode(),
      'reached': self.reached,
      'budget_exhausted': not finished and (budget_exhausted or self.remaining_seconds() <= 0),
      'skipped': self.skipped,
      'coverage': self.coverage,
    }

  def _encode(self) -> str:
    position = self.position
    payload = [
      self.search.fingerprint,
      None
      if position is None
      else [position.segment, position.inside, position.after, position.file],
      self.batch_size,
      self.reached,
      {trail: [visit.build, visit.older] for trail, visit in self.visits.items()},
      None if self.named is None else self.named.encode(),
      sorted(self._skipped_trails),
      self.header_size,
      self.pending,
      self._unpublished_reached,
      self.resume_single,
    ]
    return base64.urlsafe_b64encode(canonical_json_bytes(payload)).decode('ascii')

  def _decode(self, cursor: str) -> None:
    try:
      if not isinstance(cursor, str):
        raise ValueError
      (
        fingerprint,
        position,
        batch,
        reached,
        visits,
        named,
        skipped,
        window,
        pending,
        unpublished,
        resume,
      ) = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
      if (
        fingerprint != self.search.fingerprint
        or type(batch) is not int
        or not 1 <= batch <= _MAX_BATCH
        or (reached is not None and not instant(reached))
        or type(window) is not int
        or not 1 <= window <= HEADER_WINDOW
        or not isinstance(pending, list)
        or len(pending) > 1
        or type(resume) is not bool
        or (unpublished is not None and (not pending or not instant(unpublished)))
        or not isinstance(visits, dict)
        or not isinstance(skipped, list)
        or not all(is_trail_id(trail) for trail in skipped)
        or (named is None) != (self.named is None)
      ):
        raise ValueError
      for trail, visit in visits.items():
        if (
          not is_trail_id(trail)
          or not isinstance(visit, list)
          or len(visit) != 2
          or (visit[0] is not None and not isinstance(visit[0], str))
          or type(visit[1]) is not bool
        ):
          raise ValueError
        self.visits[trail] = Visit(*visit)
      if self.named is not None:
        self.named.decode(named)
      self._skipped_trails.update(skipped)
      self.position = None if position is None else _position(position)
      if resume and (self.position is None or not self.position.inside):
        raise ValueError
      self.resume_single = resume
      finished: set[str] = set()
      for completion in pending:
        if not isinstance(completion, list) or len(completion) != 4:
          raise ValueError
        trail_id, started_at, state, rows_behind = completion
        if (
          not is_trail_id(trail_id)
          or not instant(started_at)
          or trail_id not in self.visits
          or trail_id in finished
          or state not in _COVERAGE_STATES
          or not ordinal(rows_behind)
        ):
          raise ValueError
        self.pending.append(Completion(trail_id, started_at, state, rows_behind))
        finished.add(trail_id)
      self.batch_size = batch
      self.header_size = window
      self.reached = reached
      self._unpublished_reached = unpublished
    except (ValueError, TypeError, RecursionError) as error:
      raise InvalidRequest('invalid search cursor') from error


def _position(value: object) -> Position:
  if not isinstance(value, list) or len(value) != 4:
    raise ValueError('invalid search position')
  segment, inside, after, file = value
  if (
    type(inside) is not bool
    or (
      after is not None
      and (
        not inside
        or not isinstance(after, list)
        or len(after) != 2
        or not all(ordinal(key) for key in after)
      )
    )
    or (
      file is not None
      and (
        after is None
        or not isinstance(file, list)
        or len(file) != 2
        or not isinstance(file[0], str)
        or type(file[1]) is not int
        or not 0 < file[1] < 2**63
      )
    )
  ):
    raise ValueError('invalid search position')
  return Position(
    segment_key(segment),
    inside,
    None if after is None else cast(EntryKey, tuple(after)),
    None if file is None else cast(FilePosition, tuple(file)),
  )
