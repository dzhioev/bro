"""Shared build state and failure reporting for trail derivations."""

from typing import Literal

from bro.base import log
from bro.trails.model import BuildFailure, BuildStamp, Index, StoredHeader
from bro.trails.projectors import IndexState, Projector, index_state
from bro.trails.search_text import MissingSearchWire, search_by, search_state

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
  if derivation == 'index':
    return index_state(index, header['extent'], projector)
  state = search_state(search, header['extent'], projector)
  if state == 'incomparable':
    assert search is not None and projector is not None
    log.error(
      'incomparable search revisions for %s: %s and %s',
      header['id'],
      search['by'],
      search_by(projector),
    )
    return 'newer'
  return state
