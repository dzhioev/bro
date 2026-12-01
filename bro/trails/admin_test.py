import http.client
import json
from threading import Event

import pytest

from bro.base import credentials
from bro.base.args import CLIError
from bro.trails import transfer, wire
from bro.trails.admin import main
from bro.trails.contract_test_helper import start_request
from bro.trails.legacy import model
from bro.trails.legacy.local import LocalStore
from bro.trails.legacy.model import StartRequest
from bro.trails.legacy.store import PermissionDenied
from bro.trails.local import LocalStore as RecordStore
from bro.trails.network import NetworkStore
from bro.trails.server.loopback_test_helper import serve_store


def _start_trail(store: LocalStore, **overrides) -> str:
  return store.start_trail(
    StartRequest(
      harness='bro',
      bro='dev',
      version='test',
      interactive=False,
      surface='ask',
      native={'llm': {'type': 'echo', 'model': 'echo'}},
      body={'records': [{'kind': 'system_prompt', 'body': 'prompt'}]},
      **overrides,
    )
  )['id']


@pytest.fixture
def store(tmp_path, monkeypatch):
  local = LocalStore(tmp_path)
  monkeypatch.setattr('bro.trails.admin.default_store', lambda: local)
  return local


def test_migrate_reports_the_current_format(store, capsys):
  trail_id = _start_trail(store)

  code = main(['trails', 'migrate', trail_id])

  assert code == 0
  assert capsys.readouterr().out == (f'{trail_id}: format {model.TRAIL_FORMAT}, 0 rows migrated\n')


def test_delete_takes_a_whole_lineage_whatever_order_it_is_named_in(store, capsys):
  root = _start_trail(store)
  child = _start_trail(store, forked_from={'trail_id': root, 'step_id': 0})
  grandchild = _start_trail(store, forked_from={'trail_id': child, 'step_id': 0})

  code = main(['trails', 'delete', root, child, grandchild])

  assert code == 0
  assert capsys.readouterr().err == ''
  assert store.list_trails()['trails'] == []


def test_delete_reports_what_stayed_and_exits_nonzero(store, capsys):
  root = _start_trail(store)
  _start_trail(store, forked_from={'trail_id': root, 'step_id': 0})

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


def test_legacy_export_keeps_its_layout(store, capsys, tmp_path):
  trail_id = _start_trail(store)
  layout = tmp_path / 'layout'

  assert main(['trails', 'export', '-o', str(layout), trail_id]) == 0

  assert capsys.readouterr().out == f'{trail_id}: 1 steps\n'
  assert LocalStore(layout).get_trail(trail_id) == store.get_trail(trail_id)


@pytest.fixture
def service(tmp_path):
  destination = RecordStore(tmp_path / 'destination')
  with serve_store(destination) as url:
    secrets = tmp_path / 'creds'
    secrets.mkdir()
    (secrets / 'trails.cred').write_text(json.dumps({'base_url': url, 'token': 'admin'}))
    with credentials.as_default_store(
      credentials.Store(credentials.default_registry(), tmp_path, {})
    ):
      yield destination, url


def _export(root, output, *trails):
  with RecordStore(root) as source:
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


def test_all_reindex_modes_use_the_admin_routes(tmp_path, service, capsys):
  destination, url = service
  request = start_request()
  trail_id = request['id']
  request['record'] = {'format': 'bro', 'version': 2, 'id': trail_id}
  request['run']['harness'] = 'bro'
  with NetworkStore(url, 'write') as writer:
    writer.start_trail(request)
    writer.append_records(trail_id, 0, ['record'])
  index = tmp_path / 'destination' / 'trails' / trail_id / 'index.json'
  index.unlink()

  assert main(['trails', 'reindex', '--stale']) == 0
  assert trail_id in capsys.readouterr().out
  assert index.is_file()
  assert main(['trails', 'reindex', '--stale']) == 0
  assert capsys.readouterr().out == '0 trails reindexed\n'
  assert main(['trails', 'reindex', trail_id]) == 0
  assert trail_id in capsys.readouterr().out
  assert main(['trails', 'reindex']) == 0
  assert trail_id in capsys.readouterr().out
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
  with RecordStore(tmp_path / 'source') as source:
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
