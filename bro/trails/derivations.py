"""Shared build state and failure reporting for trail derivations."""

from typing import Literal, TypedDict

from bro.base import log
from bro.trails.model import BuildFailure, BuildStamp, Index, StoredHeader
from bro.trails.projectors import IndexState, Projector, index_state, registry
from bro.trails.search_text import (
  TEXT_REVISION,
  MissingSearchWire,
  failure_active,
  search_by,
  search_state,
)

type Derivation = Literal['index', 'search']

BUILD_CHUNK_ROWS = 256
BUILD_CHUNK_BYTES = 4 * 1024 * 1024


class ProjectionError(Exception):
  def __init__(self, step: int, error: Exception) -> None:
    self.step = step
    self.error = error
    super().__init__(f'could not project step {step}: {error}')

  def failure(self) -> BuildFailure:
    failure: BuildFailure = {
      'step': self.step,
      'error': (str(self.error).strip() or type(self.error).__name__)
      .encode('utf-8', 'backslashreplace')
      .decode('utf-8'),
    }
    if isinstance(self.error, MissingSearchWire):
      failure['missing_wire'] = self.error.wire
    return failure


def derivation_state(
  header: StoredHeader,
  projector: Projector | None,
  derivation: Derivation,
  index: Index | None,
  search: BuildStamp | None,
) -> IndexState:
  stamp = index if derivation == 'index' else search
  return stamp_state(derivation, stamp, header['id'], header['extent'], projector)


def stamp_state(
  derivation: Derivation,
  stamp: BuildStamp | None,
  trail_id: str,
  extent: int,
  projector: Projector | None,
) -> IndexState:
  if derivation == 'index':
    return index_state(stamp, extent, projector)
  state = search_state(stamp, extent, projector)
  if state == 'incomparable':
    assert stamp is not None and projector is not None
    log.error(
      'incomparable search revisions for %s: %s and %s', trail_id, stamp['by'], search_by(projector)
    )
    return 'newer'
  return state


def should_build(state: IndexState, stamp: BuildStamp | None) -> bool:
  return state in ('older', 'absent') or (
    state == 'behind' and stamp is not None and not failure_active(stamp)
  )


class CoverageCounts(TypedDict):
  current: int
  behind: int
  older: int
  absent: int
  failed: int
  rows_behind: int


class ProjectorRevisions(TypedDict):
  fold: int
  messages: int


class Revisions(TypedDict):
  text: int
  projectors: dict[str, ProjectorRevisions]


class ReindexProgress(TypedDict):
  holder: str
  trail: str | None
  rebuilt: int
  rows_per_second: float


class IndexReport(TypedDict):
  revisions: Revisions
  index: CoverageCounts
  search: CoverageCounts
  reindexer: ReindexProgress | None


def _coverage_counts() -> CoverageCounts:
  return {'current': 0, 'behind': 0, 'older': 0, 'absent': 0, 'failed': 0, 'rows_behind': 0}


def register_revisions(report: IndexReport, projector: Projector) -> None:
  report['revisions']['projectors'][projector.format] = {
    'fold': projector.fold_revision,
    'messages': projector.messages_revision,
  }


def empty_report() -> IndexReport:
  report: IndexReport = {
    'revisions': {'text': TEXT_REVISION, 'projectors': {}},
    'index': _coverage_counts(),
    'search': _coverage_counts(),
    'reindexer': None,
  }
  for projector in registry.projectors():
    register_revisions(report, projector)
  return report


def count_coverage(
  counts: CoverageCounts,
  state: IndexState,
  stamp: BuildStamp | None,
  extent: int,
  *,
  earlier_entries: bool = False,
) -> None:
  through = 0 if stamp is None else stamp['through']
  if stamp is not None and state in ('behind', 'current') and failure_active(stamp):
    counts['failed'] += 1
  elif state == 'absent':
    counts['absent'] += 1
    counts['rows_behind'] += extent
  elif state == 'older' or earlier_entries:
    counts['older'] += 1
  elif through < extent:
    counts['behind'] += 1
    counts['rows_behind'] += extent - through
  else:
    counts['current'] += 1
