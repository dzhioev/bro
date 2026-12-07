import errno
import fcntl
import json
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from typing import BinaryIO

import pytest

from bro.trails import directory, transfer
from bro.trails.contract_test_helper import Projection, start_request
from bro.trails.directory import Boundary
from bro.trails.local import LocalStore
from bro.trails.model import (
  InvalidRequest,
  PermissionDenied,
  StoredHeader,
  StoredRow,
  TrailCollision,
  TrailHasForks,
  canonical_json_bytes,
  tools_sha256,
)
from bro.trails.store import ROW_PAGE_SIZE, ExportSnapshot
from bro.trails.transfer import exported_header


def test_next_append_cuts_back_uncommitted_bytes(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  store = LocalStore(tmp_path)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['committed'])

  def fail(*args: object) -> None:
    raise OSError('header not published')

  with monkeypatch.context() as patch:
    patch.setattr(Boundary, 'write', fail)
    with pytest.raises(OSError, match='header not published'):
      store.append_records(trail, 1, ['uncommitted row long enough to leave a tail'])
  path = tmp_path / 'trails' / trail
  assert b'uncommitted row' in (path / 'rows.jsonl').read_bytes()
  assert [row['record'] for row in store.get_rows(trail)['rows']] == ['committed']
  store.append_records(trail, 1, ['next'])
  content = (path / 'rows.jsonl').read_bytes()
  assert b'uncommitted' not in content
  assert len(content) == json.loads((path / 'header.json').read_bytes())['bytes']
  assert [row['record'] for row in store.get_rows(trail)['rows']] == ['committed', 'next']


def test_reads_the_committed_prefix_while_writer_holds_lock(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  store = LocalStore(tmp_path, projector_for=Projection().get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  written = Event()
  publish = Event()
  write_rows = directory.write_rows

  def pause_after_rows(stream: BinaryIO, rows: Iterable[StoredRow]) -> int:
    length = write_rows(stream, rows)
    written.set()
    assert publish.wait(10), 'header publication was not released'
    return length

  monkeypatch.setattr(directory, 'write_rows', pause_after_rows)

  @contextmanager
  def paused_writer(executor: ThreadPoolExecutor):
    future = executor.submit(store.append_records, trail, 1, ['second', 'third'])
    try:
      assert written.wait(10), 'writer did not sync the rows'
      yield
    finally:
      publish.set()
      future.result(timeout=10)

  with ThreadPoolExecutor(max_workers=2) as executor, paused_writer(executor):
    page = executor.submit(store.get_rows, trail).result(timeout=10)
    assert [row['record'] for row in page['rows']] == ['first']
  assert store.get_trail(trail)['extent'] == 3


def test_read_only_index_repair_is_served_but_not_saved(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  original = store.get_trail(trail)['index']
  projection.fold_revision += 1
  replace_bytes = directory.replace_bytes

  def reject_index(path: Path, data: bytes) -> None:
    if path.name == 'fold.json':
      raise OSError(errno.EROFS, 'read-only filesystem')
    replace_bytes(path, data)

  monkeypatch.setattr(directory, 'replace_bytes', reject_index)
  assert store.get_trail(trail)['index'] != original
  assert store.get_messages(trail)['messages'][0].get('content') == 'first'
  assert store.list_trails()['trails'][0]['index'] == original


def test_index_snapshot_reads_a_current_fold_without_parsing_records(tmp_path, monkeypatch):
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['record'])

  def forbid_row_reads(*args, **kwargs):
    pytest.fail('index snapshot parsed raw rows')

  monkeypatch.setattr(directory, 'read_rows', forbid_row_reads)
  with store.index_snapshot(trail) as (header, entries):
    assert header['extent'] == 1
    assert list(entries) == [(0, {'kind': 'input', 'ts': None})]


def test_read_only_index_snapshot_folds_rows_once_even_across_page_bounds(tmp_path):
  projection = Projection(folded=[])
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  extent = ROW_PAGE_SIZE + 1
  store.append_records(trail, 0, ['record'] * extent)
  (tmp_path / 'trails' / trail / 'fold.json').unlink()
  assert projection.folded is not None
  projection.folded.clear()

  with (
    LocalStore(tmp_path, read_only=True, projector_for=projection.get) as reader,
    reader.index_snapshot(trail) as (header, entries),
  ):
    assert header['extent'] == extent
    assert [step for step, _ in entries] == list(range(extent))
  assert projection.folded == list(range(extent))


def test_newer_fold_is_served_but_not_advanced_or_rebuilt(tmp_path: Path) -> None:
  projection = Projection(fold_revision=10)
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  stamp = store.get_trail(trail)['index']
  assert stamp is not None

  projection.fold_revision = 9
  store.append_records(trail, 1, ['second'])
  assert store.get_trail(trail)['index'] == stamp
  first, second = store.get_rows(trail)['rows']
  assert first['index'] is not None
  assert second['index'] is None
  assert [event.get('content') for event in store.get_messages(trail)['messages']] == [
    'first',
    'second',
  ]
  outcome = store.reindex(trail)['index']
  assert outcome is not None and outcome.get('refused')
  assert outcome['build'] == stamp['build']
  assert store.list_trails()['trails'][0]['index'] == stamp


def test_an_explicitly_read_only_store_cannot_change_the_directory(tmp_path: Path) -> None:
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  request = start_request()
  trail = store.start_trail(request)['id']
  store.append_records(trail, 0, ['first'])
  projection.fold_revision += 1
  index_path = tmp_path / 'trails' / trail / 'fold.json'
  original = index_path.read_bytes()
  (tmp_path / 'staging').rmdir()

  with LocalStore(tmp_path, read_only=True, projector_for=projection.get) as reader:
    assert reader.get_messages(trail)['messages'][0].get('content') == 'first'
    with pytest.raises(PermissionDenied, match='read-only'):
      reader.start_trail(start_request())
    with pytest.raises(PermissionDenied, match='read-only'):
      reader.end_trail(trail, 'ok')

  assert not (tmp_path / 'staging').exists()
  assert index_path.read_bytes() == original
  assert store.get_trail(trail)['end'] is None


def test_check_reports_digest_mismatch(tmp_path: Path) -> None:
  store = LocalStore(tmp_path)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  good = store.check(trail)[0]
  rows = tmp_path / 'trails' / trail / 'rows.jsonl'
  rows.write_bytes(rows.read_bytes().replace(b'first', b'other'))
  assert store.check(trail) == [{**good, 'ok': False}]


def test_rejects_newer_layout(tmp_path: Path) -> None:
  LocalStore(tmp_path)
  layout = tmp_path / 'layout.json'
  schema = json.loads(layout.read_bytes())['schema']
  layout.write_bytes(canonical_json_bytes({'schema': schema + 1}))
  with pytest.raises(InvalidRequest, match='unsupported'):
    LocalStore(tmp_path)


def test_import_may_leave_a_fork_parent_in_another_store(tmp_path: Path) -> None:
  source = LocalStore(tmp_path / 'source')
  request = start_request(edge={'trail_id': 'external', 'step': 1, 'kind': 'trail'})
  trail = source.start_trail(request)['id']
  header = exported_header(source.get_trail(trail))
  store = LocalStore(tmp_path / 'destination', allow_external_parents=True)
  answer = store.begin_import(header)
  store.seal_import(trail, answer['digest'])
  served = store.get_trail(trail)
  assert 'forked_from' in served and served['forked_from']['trail_id'] == 'external'


def test_strict_import_holds_the_parent_until_the_fork_is_published(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  source = LocalStore(tmp_path / 'source')
  store = LocalStore(tmp_path / 'destination')
  parent = store.start_trail(start_request())['id']
  request = start_request(edge={'trail_id': parent, 'step': 0, 'kind': 'resume'})
  child = source.start_trail(request)['id']
  header = exported_header(source.get_trail(child))
  create = store._create
  publishing = Event()
  publish = Event()

  def pause_before_create(document: StoredHeader) -> bool:
    assert document['id'] == child
    publishing.set()
    assert publish.wait(10), 'import was not allowed to publish'
    return create(document)

  monkeypatch.setattr(store, '_create', pause_before_create)
  with ThreadPoolExecutor(max_workers=2) as executor, ExitStack() as signals:
    imported = executor.submit(store.begin_import, header)
    signals.callback(publish.set)
    assert publishing.wait(10), 'import did not reach publication'
    with (tmp_path / 'destination' / 'trails' / parent / '.lock').open('rb') as lock:
      with pytest.raises(BlockingIOError):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    deleted = executor.submit(store.delete_trail, parent)
    publish.set()
    assert imported.result(timeout=10)['created']
    with pytest.raises(TrailHasForks) as refused:
      deleted.result(timeout=10)
    assert refused.value.forks == [child]


def test_export_refuses_replacement_before_opening_its_snapshot(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  store = LocalStore(tmp_path / 'source')
  request = start_request()
  trail = store.start_trail(request)['id']
  store.append_records(trail, 0, ['original record'])
  snapshot = store.export_snapshot

  @contextmanager
  def replace_before_open(trail_id: str) -> Iterator[ExportSnapshot]:
    store.delete_trail(trail_id)
    store.start_trail({**request, 'run': {**request['run'], 'bro': 'replacement'}})
    store.append_records(trail_id, 0, ['replacement record'])
    with snapshot(trail_id) as captured:
      yield captured

  monkeypatch.setattr(store, 'export_snapshot', replace_before_open)
  output = tmp_path / 'export'
  with pytest.raises(TrailCollision):
    transfer.export_trails(store, [trail], output)
  assert not (output / 'trails' / trail).exists()


def test_export_keeps_the_prefix_its_snapshot_counted_when_the_source_appends(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  store = LocalStore(tmp_path / 'source')
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['original'])
  original = store.check(trail)
  snapshot = store.export_snapshot

  @contextmanager
  def append_after_capture(trail_id: str) -> Iterator[ExportSnapshot]:
    with snapshot(trail_id) as captured:
      store.append_records(trail_id, 1, ['late row'])
      yield captured

  monkeypatch.setattr(store, 'export_snapshot', append_after_capture)
  output = tmp_path / 'export'
  assert transfer.export_trails(store, [trail], output)[0]['extent'] == 1
  with LocalStore(tmp_path / 'copy') as destination:
    transfer.import_layout(output, destination)
    assert destination.check(trail) == original
  assert store.check(trail)[0]['extent'] == 2


def test_list_uses_the_same_header_for_filtering_and_serving(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  store = LocalStore(tmp_path)
  request = start_request()
  trail = store.start_trail(request)['id']
  read_boundary = directory.read_boundary
  replaced = False

  def replace_after_header(descriptor: int) -> Boundary:
    nonlocal replaced
    boundary = read_boundary(descriptor)
    if not replaced:
      replaced = True
      store.delete_trail(trail)
      store.start_trail({**request, 'run': {**request['run'], 'bro': 'replacement'}})
    return boundary

  monkeypatch.setattr(directory, 'read_boundary', replace_after_header)
  assert [header['run'].get('bro') for header in store.list_trails(bro='dev')['trails']] == ['dev']
  assert store.list_trails(bro='dev')['trails'] == []
  assert [header['id'] for header in store.list_trails(bro='replacement')['trails']] == [trail]


def test_list_skips_an_entry_that_disappeared_but_refuses_a_non_directory(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  store = LocalStore(tmp_path)
  entry = tmp_path / 'trails' / 'vanishing'
  entry.mkdir()
  lstat = Path.lstat

  def remove_before_stat(path: Path):
    if path == entry:
      path.rmdir()
    return lstat(path)

  with monkeypatch.context() as patch:
    patch.setattr(Path, 'lstat', remove_before_stat)
    assert not store.list_trails()['trails']
  entry.touch()
  with pytest.raises(ValueError, match='invalid trail directory'):
    store.list_trails()


def test_export_releases_snapshot_before_fetching_tools(tmp_path: Path) -> None:
  class SingleReader(LocalStore):
    pinned = False

    @contextmanager
    def export_snapshot(self, trail_id: str) -> Iterator[ExportSnapshot]:
      with super().export_snapshot(trail_id) as snapshot:
        self.pinned = True
        try:
          yield snapshot
        finally:
          self.pinned = False

    def get_tool(self, digest: str) -> list:
      assert not self.pinned, 'tool read would wait for the only available connection'
      return super().get_tool(digest)

  tools = [{'name': 'tool'}]
  digest = tools_sha256(tools)
  store = SingleReader(tmp_path / 'source')
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['row'], tools={digest: tools})
  output = tmp_path / 'export'
  transfer.export_trails(store, [trail], output)
  with LocalStore(tmp_path / 'copy') as destination:
    transfer.import_layout(output, destination)
    assert destination.get_tool(digest) == tools
