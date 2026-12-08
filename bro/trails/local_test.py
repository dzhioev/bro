import errno
import fcntl
import json
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import BinaryIO, cast

import pytest

from bro.llm import wires
from bro.trails import directory, local, local_search, transfer
from bro.trails.contract_test_helper import Projection, start_request
from bro.trails.directory import Boundary
from bro.trails.local import LocalStore
from bro.trails.model import (
  Fold,
  InvalidRequest,
  PermissionDenied,
  Record,
  RowEntry,
  StoredHeader,
  StoredRow,
  TrailCollision,
  TrailHasForks,
  canonical_json_bytes,
  tools_sha256,
)
from bro.trails.projectors import Message, Projector, message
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


def test_next_search_writer_cuts_back_unpublished_entries(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['committed'])
  with store._search_snapshot(trail) as first:
    assert first.commit is not None
    path = tmp_path / 'trails' / trail / first.commit.filename
    original = path.read_bytes()

  def stop_before_publication(commit: local_search.SearchCommit, directory: Path) -> None:
    raise OSError('search commit not published')

  record = 'a long row whose unpublished copy must be removed'
  with monkeypatch.context() as patch:
    patch.setattr(local_search.SearchCommit, 'write', stop_before_publication)
    store.append_records(trail, 1, [record])
  assert record.encode() in path.read_bytes()[len(original) :]
  with store._search_snapshot(trail) as view:
    assert view.stamp == first.stamp
    assert view.header['extent'] == 2
    assert [entry['text'] for entry in view.entries()] == ['committed']

  store._build(trail, 'search')
  with store._search_snapshot(trail) as view:
    assert view.commit is not None and view.commit.filename == path.name
    assert view.commit.length == path.stat().st_size
    assert [entry['text'] for entry in view.entries()] == ['committed', record]
  assert path.read_bytes().count(record.encode()) == 1


def test_search_snapshot_retries_each_switch_and_keeps_an_open_build(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  store = LocalStore(tmp_path, projector_for=Projection().get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  open_file = directory.open_file
  attempted: list[str] = []

  @contextmanager
  def switch_before_open(
    descriptor: int, name: str, *, writable: bool = False
  ) -> Iterator[BinaryIO]:
    if not writable and name.startswith('search-'):
      attempted.append(name)
      if len(attempted) <= 2:
        store.append_records(trail, len(attempted), [f'append {len(attempted)}'])
        rebuilt = store.reindex(trail)['search']
        assert rebuilt is not None and rebuilt['current']
    with open_file(descriptor, name, writable=writable) as stream:
      yield stream

  with store._search_snapshot(trail) as pinned:
    monkeypatch.setattr(directory, 'open_file', switch_before_open)
    with store._search_snapshot(trail) as current:
      assert current.commit is not None and pinned.commit is not None
      assert len(set(attempted)) == 3
      assert attempted[0] == pinned.commit.filename
      assert attempted[-1] == current.commit.filename
      assert current.stamp is not None and current.stamp['through'] == current.header['extent'] == 3
      assert [entry['text'] for entry in current.entries()] == ['first', 'append 1', 'append 2']
      trail_path = tmp_path / 'trails' / trail
      assert sorted(path.name for path in trail_path.glob('search-*.jsonl')) == [attempted[-1]]
      assert [entry['text'] for entry in pinned.entries()] == ['first']


def test_search_snapshot_refuses_a_still_current_missing_entries_file(tmp_path: Path) -> None:
  store = LocalStore(tmp_path, projector_for=Projection().get)
  trail = store.start_trail(start_request())['id']
  with store._search_snapshot(trail) as view:
    assert view.commit is not None
    path = tmp_path / 'trails' / trail / view.commit.filename
  path.unlink()
  with pytest.raises(FileNotFoundError) as error, store._search_snapshot(trail):
    pytest.fail('a snapshot was opened without its committed entries file')
  assert error.value.filename == path.name


def test_read_only_search_snapshot_reads_a_stale_build_without_writing(tmp_path: Path) -> None:
  projection = Projection()
  writer = LocalStore(tmp_path, projector_for=projection.get)
  trail = writer.start_trail(start_request())['id']
  writer.append_records(trail, 0, ['older build'])
  projection.messages_revision += 1
  writer.append_records(trail, 1, ['new row'])
  original = writer.get_trail(trail)['search']
  files = tmp_path / 'trails' / trail
  before = {path.name: path.read_bytes() for path in files.iterdir()}

  with (
    LocalStore(tmp_path, projector_for=projection.get, read_only=True) as reader,
    reader._search_snapshot(trail) as view,
  ):
    assert reader.get_trail(trail)['search'] == view.stamp == original
    assert view.header['extent'] == 2
    assert [entry['text'] for entry in view.entries()] == ['older build']
    with pytest.raises(PermissionDenied):
      reader.reindex(trail)

  assert {path.name: path.read_bytes() for path in files.iterdir()} == before


def test_search_build_resumes_when_the_missing_decoder_is_installed(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  projection = Projection()
  wire = 'fixture-wire'
  decoder_present = False
  calls: list[int] = []

  def decoder(name: str) -> wires.DecodeSide:
    assert name == wire
    if not decoder_present:
      raise wires.WireUnavailable(name)
    return cast(wires.DecodeSide, object())

  def messages(step: int, record: str) -> list[Message]:
    calls.append(step)
    if step == 1 and not decoder_present:
      return [message(step, None, 'harness_event', missing_wire=wire)]
    return projection.messages(step, record)

  def projector_for(record: Record) -> Projector | None:
    projector = projection.get(record)
    assert projector is not None
    return replace(projector, messages=messages)

  monkeypatch.setattr(wires.registry, 'get', decoder)
  monkeypatch.setattr(local, 'BUILD_CHUNK_ROWS', 1)
  store = LocalStore(tmp_path, projector_for=projector_for)
  trail = store.start_trail(start_request())['id']
  decoder_present = True
  store.append_records(trail, 0, ['first', 'second', 'third'])
  decoder_present = False
  rebuilt = store.reindex(trail)['search']
  assert rebuilt is not None and not rebuilt['current'] and rebuilt['through'] == 1
  assert (failure := rebuilt.get('failed')) is not None
  assert failure.get('missing_wire') == wire and failure['step'] == 1
  with store._search_snapshot(trail) as view:
    assert [entry['text'] for entry in view.entries()] == ['first']

  calls.clear()
  store._build(trail, 'search')
  assert calls == []
  decoder_present = True
  store._build(trail, 'search')
  assert calls == [1, 2]
  with store._search_snapshot(trail) as view:
    assert view.stamp is not None and view.stamp['build'] == rebuilt['build']
    assert view.stamp['through'] == 3 and 'failed' not in view.stamp
    assert [entry['text'] for entry in view.entries()] == ['first', 'second', 'third']


def test_invalid_search_entry_never_commits_as_current(tmp_path: Path) -> None:
  projection = Projection()

  def projector_for(record: Record) -> Projector | None:
    projector = projection.get(record)
    assert projector is not None

    def messages(step: int, text: str) -> list[Message]:
      if step == 1:
        return [message(step, None, 'tool_result', content=text, call_id=17)]
      return projection.messages(step, text)

    return replace(projector, messages=messages)

  store = LocalStore(tmp_path, projector_for=projector_for)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['valid'])
  good = store.get_trail(trail)['search']
  store.append_records(trail, 1, ['invalid'])
  with store._search_snapshot(trail) as view:
    assert view.stamp == good and view.header['extent'] == 2
    assert [entry['text'] for entry in view.entries()] == ['valid']

  rebuilt = store.reindex(trail)
  assert rebuilt['index'] and rebuilt['index']['current']
  failed = rebuilt['search']
  assert failed and not failed['current'] and failed['through'] == 0
  assert failed.get('failed') == {'step': 1, 'error': 'invalid search entry'}
  with store._search_snapshot(trail) as view:
    assert list(view.entries()) == []


@pytest.mark.parametrize('invalid', ['kind', 'turns', 'summary'])
def test_invalid_fold_leaves_the_previous_commit_readable(tmp_path: Path, invalid: str) -> None:
  projection = Projection()

  def projector_for(record: Record) -> Projector | None:
    projector = projection.get(record)
    assert projector is not None

    def fold(state: Fold, step: int, text: str) -> tuple[Fold, RowEntry]:
      state, entry = projection.fold(state, step, text)
      if step == 1:
        if invalid == 'kind':
          entry['kind'] = cast(str, 17)
        elif invalid == 'turns':
          state['turns'] = -1
        else:
          state = cast(Fold, 17)
      return state, entry

    return replace(projector, fold=fold)

  store = LocalStore(tmp_path, projector_for=projector_for)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['valid'])
  good = store.get_trail(trail)['index']
  store.append_records(trail, 1, ['invalid'])
  assert store.list_trails()['trails'][0]['index'] == good
  rebuilt = store.reindex(trail)
  assert rebuilt['search'] and rebuilt['search']['current']
  failed = rebuilt['index']
  assert failed and not failed['current'] and failed['through'] == 0
  assert (failure := failed.get('failed')) is not None and failure['step'] == 1
  assert store.get_row(trail, 1)['record'] == 'invalid'


def test_failed_fold_leaves_nested_state_at_the_committed_prefix(tmp_path: Path) -> None:
  projection = Projection()
  broken = False

  def projector_for(record: Record) -> Projector | None:
    projector = projection.get(record)
    if projector is None:
      return None

    def fold(state: Fold, step: int, text: str) -> tuple[Fold, RowEntry]:
      state['kinds']['seen'] = state['kinds'].get('seen', 0) + 1
      if broken and step == 2:
        raise ValueError('broken fold')
      return state, {'kind': 'seen', 'ts': None}

    return replace(projector, fold=fold)

  store = LocalStore(tmp_path, projector_for=projector_for)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  header = store.get_trail(trail)
  committed = header['index']
  assert committed and committed['kinds'] == {'seen': 1}
  broken = True
  store.append_records(trail, 1, ['second', 'third'])

  with LocalStore(tmp_path, read_only=True, projector_for=projector_for) as reader:
    assert reader.get_trail(trail)['index'] == committed
  store._build(trail, 'index')
  assert store.get_trail(trail)['index'] == {
    **committed,
    'failed': {'step': 2, 'error': 'broken fold'},
  }


def test_local_fold_continues_from_a_deep_committed_summary(tmp_path: Path) -> None:
  projection = Projection()
  counts: dict = {'tokens': 1}
  for _ in range(600):
    counts = {'nested': counts}

  def projector_for(record: Record) -> Projector | None:
    projector = projection.get(record)
    if projector is None:
      return None

    def fold(state: Fold, step: int, text: str) -> tuple[Fold, RowEntry]:
      if step == 0:
        state['usage']['fixture'] = counts
      return projection.fold(state, step, text)

    return replace(projector, fold=fold)

  store = LocalStore(tmp_path, projector_for=projector_for)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  first = store.list_trails()['trails'][0]['index']
  assert first and first['through'] == 1

  projection.installed = False
  store.append_records(trail, 1, ['second'])
  projection.installed = True
  rebuilt = store.get_trail(trail)['index']
  assert rebuilt and rebuilt['through'] == 2 and rebuilt['build'] == first['build']
  assert 'failed' not in rebuilt


def test_resuming_a_search_build_rechecks_the_position_after_an_unlocked_scan(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['initial'] * 20)
  with store._search_snapshot(trail) as view:
    assert view.stamp is not None
    build = view.stamp['build']
    start = view.header['extent']
  trail_path = tmp_path / 'trails' / trail
  position = local._RowPosition(start, (trail_path / 'rows.jsonl').stat().st_size)
  projection.installed = False
  store.append_records(trail, start, ['first unbuilt', 'second unbuilt'])
  projection.installed = True
  monkeypatch.setattr(local, 'BUILD_CHUNK_ROWS', 1)
  seek_rows = local._Snapshot.seek_rows
  sought: list[int] = []

  def compete_during_seek(
    snapshot: local._Snapshot, through: int, cached: local._RowPosition
  ) -> local._RowPosition:
    with (trail_path / '.lock').open('rb') as lock:
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    sought.append(through)
    if through == start:
      advanced = store._build_chunk(trail, 'search', build, position, blocking=False)
      assert advanced is not None and advanced.step == start + 1
    return seek_rows(snapshot, through, cached)

  monkeypatch.setattr(local._Snapshot, 'seek_rows', compete_during_seek)
  store._build(trail, 'search')
  assert sought == [start, start + 1]
  with store._search_snapshot(trail) as view:
    assert view.stamp and view.stamp['build'] == build and view.stamp['through'] == start + 2
    assert [entry['text'] for entry in view.entries()] == ['initial'] * start + [
      'first unbuilt',
      'second unbuilt',
    ]


def test_a_build_switch_reclaims_entries_left_by_interrupted_cleanup(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  store = LocalStore(tmp_path, projector_for=Projection().get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['first'])
  with store._search_snapshot(trail) as previous:
    assert previous.commit is not None
    trail_path = tmp_path / 'trails' / trail
    orphan = trail_path / previous.commit.filename
    unlink = Path.unlink

    def interrupt(path: Path, *args, **kwargs) -> None:
      if path == orphan:
        raise OSError('interrupted build cleanup')
      unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
      patch.setattr(Path, 'unlink', interrupt)
      with pytest.raises(OSError, match='interrupted build cleanup'):
        store.reindex(trail)
    assert orphan.exists()
    successful = store.reindex(trail)['search']
    assert successful and successful['current']
    with store._search_snapshot(trail) as view:
      assert view.commit is not None and view.commit.stamp['build'] == successful['build']
      assert [path.name for path in trail_path.glob('search-*.jsonl')] == [view.commit.filename]
    assert [entry['text'] for entry in previous.entries()] == ['first']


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


@pytest.mark.parametrize('error_number', [errno.EROFS, errno.ENOSPC, errno.EDQUOT])
def test_in_memory_index_repair_when_the_fold_cannot_be_written(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int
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
      raise OSError(error_number, 'index write unavailable')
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


def test_search_commits_rebuild_chunks_before_its_budget_ends(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails import search

  projection = Projection(installed=False)
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['target'] * 3)
  projection.installed = True
  query: search.SearchQuery = {'pattern': 'target'}
  ticks = 0.0
  chunk = store._build_chunk

  def advance_chunk(*args, **kwargs):
    nonlocal ticks
    result = chunk(*args, **kwargs)
    ticks += 6.0
    return result

  monkeypatch.setattr(local, 'BUILD_CHUNK_ROWS', 1)
  monkeypatch.setattr(search, 'monotonic', lambda: ticks)
  monkeypatch.setattr(local, 'monotonic', lambda: ticks)
  monkeypatch.setattr(store, '_build_chunk', advance_chunk)
  with LocalStore(tmp_path, read_only=True, projector_for=projection.get) as reader:
    assert reader.search(query)['coverage']['absent'] == 1
    first = store.search(query)
    assert first['hits'] == [] and first['next'] is not None and first['reached'] is None
    partial = reader.search(query)
    assert [hit['step'] for hit in partial['hits']] == [0]
    assert partial['coverage']['behind'] == 1 and partial['coverage']['rows_behind'] == 2
    second = store.search(query, first['next'])
    assert second['hits'] == [] and second['next'] is not None
    assert [hit['step'] for hit in reader.search(query)['hits']] == [0, 1]
  cursor = second['next']
  hits = []
  while cursor is not None:
    page = store.search(query, cursor)
    hits.extend(hit['step'] for hit in page['hits'])
    cursor = page['next']
  assert hits == [0, 1, 2]
  assert store.search(query)['coverage']['current'] == 1


def test_search_coverage_does_not_count_a_prefix_extended_during_matching(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  from bro.trails.search import Walk

  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['target first'])
  projection.fail_messages_at = 1
  store.append_records(trail, 1, ['target second'])
  projection.fail_messages_at = None
  match = Walk.match

  def extend_prefix(self, entry, pattern):
    store._build(trail, 'search')
    return match(self, entry, pattern)

  with LocalStore(tmp_path, read_only=True, projector_for=projection.get) as reader:
    with monkeypatch.context() as patch:
      patch.setattr(Walk, 'match', extend_prefix)
      page = reader.search({'pattern': 'target'})
    assert [hit['step'] for hit in page['hits']] == [0]
    assert page['next'] is None
    assert page['coverage']['behind'] == 1 and page['coverage']['rows_behind'] == 1
    assert [hit['step'] for hit in reader.search({'pattern': 'target'})['hits']] == [0, 1]


def test_search_reads_an_older_stamp_when_the_directory_cannot_be_written(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  projection = Projection()
  store = LocalStore(tmp_path, projector_for=projection.get)
  trail = store.start_trail(start_request())['id']
  store.append_records(trail, 0, ['target'])
  projection.messages_revision += 1

  def unwritable(path: Path, projector: Projector) -> local_search.SearchCommit:
    raise PermissionError(errno.EACCES, 'readable directory denies writes', path)

  monkeypatch.setattr(local_search, 'start_build', unwritable)
  page = store.search({'pattern': 'target'})
  assert [hit['trail_id'] for hit in page['hits']] == [trail]
  assert page['coverage']['older'] == 1 and page['coverage']['current'] == 0
