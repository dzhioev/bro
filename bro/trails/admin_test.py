import http.client
import json
from threading import Event

import pytest

from bro.base import credentials
from bro.base.args import CLIError, run_cli
from bro.trails import transfer, wire
from bro.trails.admin import main
from bro.trails.contract_test_helper import Projection, start_request
from bro.trails.local import LocalStore
from bro.trails.model import Edge, PermissionDenied
from bro.trails.network import NetworkStore
from bro.trails.server.loopback_test_helper import serve_store


def _start_trail(store: LocalStore, *, edge: Edge | None = None) -> str:
  trail_id = store.start_trail(start_request(edge=edge))['id']
  store.append_records(trail_id, 0, [f'record for {trail_id}'])
  return trail_id


@pytest.fixture
def store(tmp_path, monkeypatch):
  local = LocalStore(tmp_path)
  monkeypatch.setattr('bro.trails.admin.default_store', lambda: local)
  return local


def test_delete_takes_a_whole_lineage_whatever_order_it_is_named_in(store, capsys):
  root = _start_trail(store)
  child = _start_trail(store, edge={'trail_id': root, 'step': 0, 'kind': 'resume'})
  grandchild = _start_trail(store, edge={'trail_id': child, 'step': 0, 'kind': 'resume'})

  code = main(['trails', 'delete', root, child, grandchild])

  assert code == 0
  assert capsys.readouterr().err == ''
  assert store.list_trails()['trails'] == []


def test_delete_reports_what_stayed_and_exits_nonzero(store, capsys):
  root = _start_trail(store)
  _start_trail(store, edge={'trail_id': root, 'step': 0, 'kind': 'resume'})

  code = main(['trails', 'delete', root, 'absent'])

  errors = capsys.readouterr().err
  assert code == 1
  assert f'trail {root} has forks' in errors
  assert 'trail not found: absent' in errors
  assert [trail['id'] for trail in store.list_trails()['trails']] != []


def test_a_credential_without_the_admin_permission_stops_the_run(store, monkeypatch):
  trail_id = _start_trail(store)

  def refuse(_: str) -> dict:
    raise PermissionDenied('this trails token may not admin')

  monkeypatch.setattr(store, 'delete_trail', refuse)

  with pytest.raises(CLIError, match='is refused'):
    main(['trails', 'delete', trail_id])


@pytest.mark.parametrize('all_trails', [False, True])
def test_export_writes_store_layout_and_includes_fork_ancestry(store, tmp_path, all_trails):
  root = _start_trail(store)
  child = _start_trail(store, edge={'trail_id': root, 'step': 0, 'kind': 'resume'})
  independent = _start_trail(store)
  layout = tmp_path / 'layout'

  selection = ['--all'] if all_trails else [child]
  assert main(['trails', 'export', '-o', str(layout), '--jobs', '2', *selection]) == 0

  expected = [root, child, independent] if all_trails else [root, child]
  assert transfer.check_layout(layout) == sorted(
    [store.check(trail_id)[0] for trail_id in expected], key=lambda result: result['trail_id']
  )
  with LocalStore(tmp_path / 'imported') as imported:
    transfer.import_layout(layout, imported, jobs=2)
    assert imported.get_trail(child).get('forked_from') == {
      'trail_id': root,
      'step': 0,
      'kind': 'resume',
    }


@pytest.mark.parametrize('selection', [[], ['--all', 'trail']])
def test_export_requires_one_selection_mode(store, tmp_path, selection):
  with pytest.raises(CLIError, match='specify trail ids or --all'):
    main(['trails', 'export', '-o', str(tmp_path / 'layout'), *selection])


@pytest.fixture
def service(tmp_path):
  destination = LocalStore(tmp_path / 'destination')
  with serve_store(destination) as url:
    secrets = tmp_path / 'creds'
    secrets.mkdir()
    (secrets / 'trails.cred').write_text(json.dumps({'base_url': url, 'token': 'admin'}))
    with credentials.as_default_store(
      credentials.Store(credentials.default_registry(), tmp_path, {})
    ):
      yield destination, url


def _export(root, output, *trails):
  with LocalStore(root) as source:
    for request, record in trails:
      source.start_trail(request)
      source.append_records(request['id'], 0, [record])
    transfer.export_trails(source, None, output)


def test_import_and_check_need_admin_but_not_read_or_write(tmp_path, service, capsys):
  destination, _ = service
  layout = tmp_path / 'layout'
  request = start_request()
  _export(tmp_path / 'source', layout, (request, 'original'))

  assert main(['trails', 'check']) == 0
  assert capsys.readouterr().out == '0 trails checked\n'
  assert main(['trails', 'import', '--jobs', '2', str(layout)]) == 0
  assert main(['trails', 'import', str(layout)]) == 0
  assert main(['trails', 'check', '--against', str(layout)]) == 0
  assert capsys.readouterr().out.endswith('1 trails checked\n')
  assert destination.get_row(request['id'], 0)['record'] == 'original'


@pytest.mark.parametrize(
  ('damaged_file', 'diagnostic'),
  [('layout', 'invalid layout.json'), ('rows', 'committed rows end before the byte boundary')],
)
def test_import_reports_damaged_input_without_a_traceback(
  tmp_path, service, capsys, damaged_file, diagnostic
):
  del service
  layout = tmp_path / 'layout'
  request = start_request()
  _export(tmp_path / 'source', layout, (request, 'original'))
  damaged = (
    layout / 'layout.json'
    if damaged_file == 'layout'
    else layout / 'trails' / request['id'] / 'rows.jsonl'
  )
  damaged.write_bytes(b'{')

  assert run_cli('bro.trails.admin', ['trails', 'import', str(layout)]) == 1
  output = capsys.readouterr()
  assert output.out == ''
  assert diagnostic in output.err and 'Traceback' not in output.err


def test_check_compares_digests_and_both_id_sets(tmp_path, service, capsys):
  old, new = tmp_path / 'old', tmp_path / 'new'
  shared, extra, missing = start_request(), start_request(), start_request()
  _export(tmp_path / 'old-source', old, (shared, 'original'), (extra, 'same'))
  _export(tmp_path / 'new-source', new, (shared, 'changed'), (missing, 'same'))
  assert main(['trails', 'import', str(old)]) == 0
  capsys.readouterr()

  assert main(['trails', 'check', '--against', str(new)]) == 1

  output = capsys.readouterr()
  assert output.out == '2 trails checked\n'
  assert f'{shared["id"]}: trail digest differs' in output.err
  assert f'{missing["id"]}: missing from store' in output.err
  assert f'{extra["id"]}: missing from directory' in output.err
  assert main(['trails', 'check', '--against', str(old), shared['id']]) == 0
  assert capsys.readouterr().out == '1 trails checked\n'


def test_reindex_reports_both_stamps_for_local_storage(tmp_path, service, capsys):
  destination, url = service
  request = start_request()
  trail_id = request['id']
  request['record'] = {'format': 'bro', 'version': 2, 'id': trail_id}
  request['run']['harness'] = 'bro'
  with NetworkStore(url, 'write') as writer:
    writer.start_trail(request)
    writer.append_records(trail_id, 0, ['record'])
  index = tmp_path / 'destination' / 'trails' / trail_id / 'fold.json'
  index.unlink()

  assert main(['trails', 'reindex', trail_id]) == 0
  rebuilt = json.loads(capsys.readouterr().out)
  assert rebuilt['trail_id'] == trail_id
  for derivation in ('index', 'search'):
    assert rebuilt[derivation]['current'] and rebuilt[derivation]['through'] == 1
  assert index.is_file()
  assert destination.get_trail(trail_id)['extent'] == 1


def test_import_runs_independent_trails_together_but_waits_for_the_parent_seal(
  tmp_path, service, monkeypatch
):
  destination, _ = service
  parent, independent = start_request(), start_request()
  parent_id, independent_id = parent['id'], independent['id']
  child = start_request(edge={'trail_id': parent_id, 'step': 0, 'kind': 'resume'})
  layout = tmp_path / 'layout'
  _export(
    tmp_path / 'source', layout, (parent, 'parent'), (independent, 'sibling'), (child, 'child')
  )
  parent_started, independent_started, parent_sealed = Event(), Event(), Event()
  begin, seal = destination.begin_import, destination.seal_import

  def begin_together(header, *, replace=False):
    trail_id = header['id']
    if trail_id == parent_id:
      parent_started.set()
      assert independent_started.wait(timeout=5)
    elif trail_id == independent_id:
      independent_started.set()
      assert parent_started.wait(timeout=5)
    else:
      assert trail_id == child['id'] and parent_sealed.is_set()
    return begin(header, replace=replace)

  def observe_seal(trail_id, digest):
    answer = seal(trail_id, digest)
    if trail_id == parent_id:
      parent_sealed.set()
    return answer

  monkeypatch.setattr(destination, 'begin_import', begin_together)
  monkeypatch.setattr(destination, 'seal_import', observe_seal)
  assert main(['trails', 'import', '--jobs', '2', str(layout)]) == 0
  assert main(['trails', 'check', '--against', str(layout)]) == 0


def test_import_bounds_serialized_append_bodies_but_sends_a_larger_record_alone(
  tmp_path, service, monkeypatch
):
  destination, _ = service
  request = start_request()
  trail_id = request['id']
  records = ['é', '\n', 'longer', 'longest', 'x' * 60, 'last']
  layout = tmp_path / 'layout'
  with LocalStore(tmp_path / 'source') as source:
    source.start_trail(request)
    source.append_records(trail_id, 0, records)
    transfer.export_trails(source, None, layout)

  budget = len(b'{"offset":0,"records":["\xc3\xa9","\\n"]}')
  monkeypatch.setattr(wire, 'APPEND_MAX_BYTES', budget)
  bodies: list[bytes] = []
  send = http.client.HTTPConnection.request

  def capture(connection, method, url, body=None, headers=None, **options):
    if url.endswith('/import/rows'):
      assert isinstance(body, bytes)
      bodies.append(body)
    return send(connection, method, url, body, headers or {}, **options)

  monkeypatch.setattr(http.client.HTTPConnection, 'request', capture)
  assert main(['trails', 'import', str(layout)]) == 0
  assert len(bodies[0]) == budget
  assert [json.loads(body)['records'] for body in bodies] == [
    records[:2],
    *([record] for record in records[2:]),
  ]
  assert [len(body) > budget for body in bodies] == [False, False, False, True, False]
  assert [row['record'] for row in destination.get_rows(trail_id)['rows']] == records


def test_local_index_reports_coverage_without_rebuilding(tmp_path, monkeypatch, capsys):
  old = Projection(fold_revision=1, messages_revision=1)
  new = Projection(fold_revision=2, messages_revision=2)
  with (
    LocalStore(tmp_path, projector_for=old.get) as writer,
    LocalStore(tmp_path, projector_for=lambda _: None) as unprojected,
    LocalStore(tmp_path, projector_for=new.get) as reader,
  ):
    _start_trail(writer)
    _start_trail(unprojected)
    _start_trail(reader)
    monkeypatch.setattr('bro.trails.admin.default_store', lambda: reader)

    assert main(['trails', 'index']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['reindexer'] is None
    assert report['revisions']['projectors']['fixture'] == {
      'fold': new.fold_revision,
      'messages': new.messages_revision,
    }
    for derivation in ('index', 'search'):
      assert report[derivation] == {
        'current': 1,
        'behind': 0,
        'older': 1,
        'absent': 1,
        'failed': 0,
        'rows_behind': 1,
      }
    assert reader.index_report() == report
