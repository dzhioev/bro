from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from bro.trails.contract_test_helper import (
  Clock,
  Projection,
  StoreContract,
  StoreFactory,
  clock as clock,
  projection as projection,
)
from bro.trails.local import LocalStore
from bro.trails.projectors import Projector
from bro.trails.store import TrailsStore


@dataclass
class LocalFactory:
  root: Path
  projection: Projection
  clock: Clock
  patch: pytest.MonkeyPatch

  def __call__(self, name: str) -> TrailsStore:
    return LocalStore(self.root / name, projector_for=self.projection.get, clock=self.clock)

  def after_index_refresh(self, store: TrailsStore, callback: Callable[[], None]) -> None:
    assert isinstance(store, LocalStore)
    refresh = store._refresh_index

    def after(trail_id: str, projector: Projector) -> bool:
      result = refresh(trail_id, projector)
      callback()
      return result

    self.patch.setattr(store, '_refresh_index', after)


@pytest.fixture
def stores(
  tmp_path: Path, projection: Projection, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> StoreFactory:
  return LocalFactory(tmp_path, projection, clock, monkeypatch)


class TestLocalContract(StoreContract):
  pass
