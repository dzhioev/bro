from collections.abc import Iterator
from pathlib import Path

import pytest

from bro.trails.contract_test_helper import start_request
from bro.trails.history import History, HistoryError, read_history, read_history_header
from bro.trails.local import LocalStore
from bro.trails.model import Edge, tools_sha256
from bro.trails.network import NetworkStore
from bro.trails.server.auth import Permission
from bro.trails.server.loopback_test_helper import serve_store
from bro.trails.store import ROW_PAGE_SIZE, TrailsStore
from bro.trails.transfer import exported_header


@pytest.fixture
def store(tmp_path: Path) -> Iterator[LocalStore]:
  with LocalStore(tmp_path) as store:
    yield store


def _start(
  store: TrailsStore, records: list[str], *, parent: str | None = None, step: int = 0
) -> str:
  edge: Edge | None = (
    None if parent is None else {'trail_id': parent, 'step': step, 'kind': 'branch'}
  )
  request = start_request(edge=edge)
  trail = store.start_trail(request)['id']
  store.append_records(trail, 0, records)
  return trail


@pytest.fixture
def name(tmp_path: Path) -> str:
  return f'the local store at {tmp_path}'


def _read(store: LocalStore, trail: str, name: str, at: int | None = None) -> History:
  header = read_history_header(store, trail, store_name=name)
  return read_history(store, header, store_name=name, at=at)


@pytest.mark.parametrize('at', [None, 1])
def test_history_reads_fork_bounds_and_tools(store: LocalStore, name: str, at: int | None) -> None:
  root_rows = [f'root {step}' for step in range(ROW_PAGE_SIZE + 2)]
  root = _start(store, root_rows)
  branch = _start(store, ['branch', 'after the next fork'], parent=root, step=len(root_rows) - 2)
  leaf_rows = ['leaf 0', 'leaf 1', 'leaf 2']
  leaf = _start(store, leaf_rows, parent=branch)
  tools = [{'name': 'one_tool'}]
  digest = tools_sha256(tools)
  store.append_records(leaf, len(leaf_rows), [], tools={digest: tools})

  history = _read(store, leaf, name, at)

  assert [trail.header for trail in history] == [
    store.get_trail(trail_id) for trail_id in (root, branch, leaf)
  ]
  assert [[(row.step, row.record) for row in trail.rows] for trail in history] == [
    list(enumerate(root_rows[:-1])),
    [(0, 'branch')],
    list(enumerate(leaf_rows if at is None else leaf_rows[: at + 1])),
  ]
  assert [trail.tools for trail in history] == [{}, {}, {digest: tools}]


def test_open_trail_stops_at_its_captured_header(store: LocalStore, name: str) -> None:
  trail = _start(store, ['captured'])
  header = read_history_header(store, trail, store_name=name)
  assert header['end'] is None
  store.append_records(trail, 1, ['later'])

  (segment,) = read_history(store, header, store_name=name)

  assert segment.header == header
  assert [row.record for row in segment.rows] == ['captured']


def test_replaced_trail_with_too_few_rows_is_refused(store: LocalStore, name: str) -> None:
  request = start_request()
  trail = store.start_trail(request)['id']
  store.append_records(trail, 0, ['first', 'second'])
  header = read_history_header(store, trail, store_name=name)
  store.delete_trail(trail)
  store.start_trail(request)
  store.append_records(trail, 0, ['replacement'])

  with pytest.raises(HistoryError) as refused:
    read_history(store, header, store_name=name)

  assert str(refused.value) == f'trail {trail} in {name} returned 1 rows, expected 2'


def test_missing_named_trail_is_refused(store: LocalStore, name: str) -> None:
  with pytest.raises(HistoryError) as refused:
    _read(store, 'missing', name)
  assert str(refused.value) == f'trail missing not found in {name}'


def test_service_refuses_history_to_write_only_token(store: LocalStore) -> None:
  trail = _start(store, ['first'])
  with serve_store(store) as url, NetworkStore(url, Permission.WRITE.value) as client:
    with pytest.raises(HistoryError) as refused:
      read_history_header(client, trail, store_name=f'service {url}')
    assert str(refused.value) == (
      f'cannot read trail {trail} from service {url}: the trails token lacks the read permission'
    )


def test_missing_parent_is_refused(store: LocalStore, name: str) -> None:
  trail = _start(store, ['child'], parent='missing', step=3)
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == (
    f'trail {trail} forks from step 3 of trail missing, which {name} does not hold'
  )


def test_parent_missing_its_fork_step_is_refused(store: LocalStore, name: str) -> None:
  parent = _start(store, ['root'])
  trail = _start(store, ['child'], parent=parent, step=2)
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert (
    str(refused.value) == f'trail {trail} forks from step 2 of trail {parent}, which holds 1 rows'
  )


def test_cycle_is_refused(store: LocalStore, name: str) -> None:
  tail = start_request()
  parent = _start(store, ['parent'], parent=tail['id'])
  tail['forked_from'] = {'trail_id': parent, 'step': 0, 'kind': 'branch'}
  trail = store.start_trail(tail)['id']
  store.append_records(trail, 0, ['child'])
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == f'the chain of trail {trail} returns to trail {trail}'


@pytest.mark.parametrize('ancestor', [False, True])
def test_importing_trail_is_refused(
  store: LocalStore, name: str, tmp_path: Path, ancestor: bool
) -> None:
  with LocalStore(tmp_path / 'source') as source:
    importing = _start(source, ['first'])
    store.begin_import(exported_header(source.get_trail(importing)))
  trail = _start(store, ['child'], parent=importing) if ancestor else importing
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == (
    f'trail {importing} is being imported into {name}: continue it once the import is sealed'
  )


@pytest.mark.parametrize('at', [-1, 2])
def test_step_outside_named_trail_is_refused(store: LocalStore, name: str, at: int) -> None:
  trail = _start(store, ['one', 'two'])
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name, at=at)
  assert str(refused.value) == f'trail {trail} holds no step {at}: it holds 2 rows'


def test_empty_root_is_refused(store: LocalStore, name: str) -> None:
  trail = _start(store, [])
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == f'trail {trail} holds no row to continue from'


def test_empty_fork_refusal_names_the_parent_and_step_to_continue(
  store: LocalStore, name: str
) -> None:
  parent = _start(store, ['one', 'two'])
  trail = _start(store, [], parent=parent, step=1)
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == (
    f'trail {trail} holds no row: it forks from step 1 of trail {parent}, '
    f'which --from-trail {parent} --at 1 continues'
  )


def test_empty_fork_checks_the_ancestry_before_suggesting_its_parent(
  store: LocalStore, name: str
) -> None:
  parent = _start(store, ['first'], parent='missing', step=4)
  trail = _start(store, [], parent=parent)
  with pytest.raises(HistoryError) as refused:
    _read(store, trail, name)
  assert str(refused.value) == (
    f'trail {parent} forks from step 4 of trail missing, which {name} does not hold'
  )
