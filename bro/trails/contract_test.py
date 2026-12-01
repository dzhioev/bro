from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest

from bro.trails.contract_test_helper import (
  Clock,
  LocalFactory,
  Projection,
  StoreContract,
  StoreFactory,
  clock as clock,
  projection as projection,
  transfer_between,
)
from bro.trails.server.loopback_test_helper import NetworkFactory


@pytest.fixture
def local_factory(
  tmp_path: Path, projection: Projection, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> LocalFactory:
  return LocalFactory(tmp_path, projection, clock, monkeypatch)


@pytest.fixture(params=['local', 'network-local'])
def stores(request: pytest.FixtureRequest, local_factory: LocalFactory) -> Iterator[StoreFactory]:
  with ExitStack() as cleanup:
    if request.param == 'local':
      yield local_factory
    else:
      yield NetworkFactory(local_factory, local_factory.after_index_refresh, cleanup)


class TestContract(StoreContract):
  pass


@pytest.mark.parametrize(('source', 'destination'), [(False, True), (True, False)])
def test_transfer_between_local_and_network(
  local_factory: LocalFactory, tmp_path: Path, source: bool, destination: bool
) -> None:
  with ExitStack() as cleanup:
    network = NetworkFactory(local_factory, local_factory.after_index_refresh, cleanup)
    transfer_between(
      network if source else local_factory, network if destination else local_factory, tmp_path
    )
