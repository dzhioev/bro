import io
import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from bro.base.args import run_cli
from bro.trails import rewind
from bro.trails.contract_test_helper import start_request
from bro.trails.display import ColorMode, preset
from bro.trails.local import LocalStore
from bro.trails.model import Edge, Record, TransientUnavailable
from bro.trails.network import NetworkStore
from bro.trails.projectors import registry
from bro.trails.selectors import TimeRange
from bro.trails.server.loopback_test_helper import ALL_PERMISSIONS, serve_store
from bro.trails.store import ROW_PAGE_SIZE, TrailsStore
from bro.trails.transfer import exported_header, import_trail


@pytest.fixture(params=['local', 'network'])
def open_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
  with ExitStack() as stack:

    def open_store(backing: LocalStore | None = None) -> TrailsStore:
      local = backing if backing is not None else LocalStore(tmp_path / 'source')
      if request.param == 'network':
        url = stack.enter_context(serve_store(local))

        def connect() -> TrailsStore:
          return NetworkStore(url, ALL_PERMISSIONS)

        client = stack.enter_context(connect())
        monkeypatch.setattr(rewind, 'default_store', connect)
      else:
        client = local
        monkeypatch.setattr(rewind, 'default_store', lambda: local)
      return client

    yield open_store


@pytest.mark.parametrize(
  'options',
  [
    ['--start', '2026-11', '--end', '2026-11-01'],
    ['--start', '2026-12', '--end', '2026-11'],
    ['--start', '2026-02-29'],
    ['--end', '2026-11-30T12:00Z'],
    ['--bro', 'dev,,lead'],
  ],
)
def test_list_rejects_invalid_selection_even_when_limit_is_zero(open_reader, capsys, options):
  open_reader()
  assert run_cli('bro.trails.rewind', ['rewind', 'list', '--limit', '0', *options]) == 1
  assert not capsys.readouterr().out


@pytest.mark.parametrize('option', ['--harness', '--bro', '--provider', '--model'])
def test_list_rejects_a_repeated_name_selector(capsys, option):
  with pytest.raises(SystemExit) as error:
    rewind.main(['rewind', 'list', option, 'first,', f'{option}=second'])
  assert error.value.code == 2
  assert f'argument {option}: may only be specified once' in capsys.readouterr().err


@pytest.mark.parametrize(
  ('prefix', 'instant'),
  [
    ('0001', '0001-01-01T00:00:00.000000Z'),
    ('2024-02', '2024-02-01T00:00:00.000000Z'),
    ('2024-02-29', '2024-02-29T00:00:00.000000Z'),
    ('2024-02-29T23:59:58Z', '2024-02-29T23:59:58.000000Z'),
    ('2024-02-29T23:59:58.123Z', '2024-02-29T23:59:58.123000Z'),
  ],
)
def test_range_prefix_expands_to_first_instant(prefix: str, instant: str) -> None:
  assert TimeRange.parse(prefix, None).start == instant


def _write(
  store: TrailsStore,
  *records: str,
  edge: Edge | None = None,
  harness: str = 'bro',
  record: Record | None = None,
) -> str:
  request = start_request(edge=edge)
  request['record'] = (
    record
    if record is not None
    else {'format': harness, 'version': 2 if harness == 'bro' else 1, 'id': request['id']}
  )
  request['run'].update(harness=harness, location={'workspace': 'workbench'})
  trail_id = store.start_trail(request)['id']
  if records:
    store.append_records(trail_id, 0, list(records))
  return trail_id


def _native(text: str, kind: str = 'user_input') -> str:
  return json.dumps({'at': '2026-11-30T12:00:00Z', 'kind': kind, 'body': text})


def _claude_user(text: str) -> str:
  return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}})


def test_lists_shows_walks_and_greps_the_recorded_fork_through_the_contract(open_reader, capsys):
  store = open_reader()
  root = _write(store, _native('parent message'), _native('past the fork'))
  title = json.dumps({'type': 'ai-title', 'aiTitle': 'first transcript title'})
  child_line = _claude_user('child message with no timestamp')
  child = _write(
    store, title, child_line, harness='claude', edge={'trail_id': root, 'step': 0, 'kind': 'branch'}
  )
  store.end_trail(child, 'ok')

  assert rewind.main(['rewind', 'list', '--forked-from', root, '--limit', '1']) == 0
  listing = capsys.readouterr().out
  assert child in listing and 'workbench' in listing and 'branch' in listing
  assert 'first transcript title' in listing and 'done:ok' in listing

  assert rewind.main(['rewind', child]) == 0
  shown = capsys.readouterr().out
  assert shown.index('parent message') < shown.index('child message')
  assert 'past the fork' not in shown
  assert 'branch' in shown and 'first transcript title' in shown

  assert rewind.main(['rewind', 'steps', child]) == 0
  steps = capsys.readouterr().out
  assert child_line in steps and 'parent message' not in steps

  assert rewind.main(['rewind', 'tree', child]) == 0
  tree = capsys.readouterr().out
  assert tree.index(root) < tree.index(child)
  assert 'branch' in tree and 'here' in tree

  assert rewind.main(['rewind', 'grep', '-i', '-C', '1', 'PARENT MESSAGE', child]) == 0
  grep = capsys.readouterr().out
  assert any(
    line.startswith(f'{child}:') and 'parent message' in line for line in grep.splitlines()
  )
  assert any(line.startswith(f'{child}-') for line in grep.splitlines())
  assert rewind.main(['rewind', 'grep', 'past the fork', child]) == 1


def test_grep_sweep_refreshes_the_header_before_searching_its_subject(
  open_reader, tmp_path, capsys
):
  installed = False
  local = LocalStore(
    tmp_path / 'backing', projector_for=lambda record: registry.get(record) if installed else None
  )
  title = 'subject from a rebuilt index'
  trail = _write(local, json.dumps({'type': 'ai-title', 'aiTitle': title}), harness='claude')
  installed = True
  open_reader(local)
  assert next(local.iter_trails())['index'] is None

  assert rewind.main(['rewind', 'grep', title]) == 0
  sweep = capsys.readouterr().out
  assert trail in sweep and title in sweep
  assert rewind.main(['rewind', 'grep', title, trail]) == 0
  assert capsys.readouterr().out == sweep


@pytest.mark.parametrize(('command', 'method'), [('show', 'get_messages'), ('steps', 'get_rows')])
def test_finite_snapshots_fetch_windows_concurrently_and_render_in_step_order(
  command, method, open_reader, monkeypatch, capsys
):
  store = open_reader()
  trail = _write(store, *(_native(f'entry {step:04}') for step in range(ROW_PAGE_SIZE + 1)))
  overlap = Barrier(2, timeout=15)
  fetch = getattr(store, method)

  def window(*args, **kwargs):
    overlap.wait()
    return fetch(*args, **kwargs)

  monkeypatch.setattr(store, method, window)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  assert rewind.main(['rewind', command, trail]) == 0
  output = capsys.readouterr().out
  assert output.index('entry 0000') < output.index(f'entry {ROW_PAGE_SIZE:04}')


def test_missing_trail_is_a_one_line_cli_error(open_reader, capsys):
  open_reader()
  assert run_cli('bro.trails.rewind', ['rewind', 'show', 'missing-trail']) == 1
  output = capsys.readouterr()
  assert output.out == ''
  errors = output.err.splitlines()
  assert len(errors) == 1 and errors[0].endswith('trail not found: missing-trail')


def test_unknown_format_prints_one_notice_then_raw_records(open_reader, capsys):
  store = open_reader()
  lines = ['not json', '  {"text": "keep this spacing"}  ']
  trail = _write(
    store, *lines, record={'format': 'uninstalled', 'version': 8, 'id': 'unprojectable-record'}
  )
  assert rewind.main(['rewind', 'show', trail]) == 0
  output = capsys.readouterr().out
  assert any(line.split() == ['index', 'absent'] for line in output.splitlines())
  assert output.count('showing raw records') == 1
  assert (
    output.index('showing raw records') < output.index(lines[0]) < output.index(lines[1].strip())
  )


def test_steps_keeps_the_complete_record_text_including_unicode_separators(open_reader, capsys):
  store = open_reader()
  line = '  ' + 'record content ' * 150 + '\u2028tail  '
  trail = _write(store, line)

  assert rewind.main(['rewind', 'steps', trail]) == 0
  assert any(output.endswith(line) for output in capsys.readouterr().out.split('\n'))


def test_empty_unknown_format_still_reports_that_it_cannot_project(open_reader, capsys):
  store = open_reader()
  trail = _write(
    store, record={'format': 'uninstalled', 'version': 8, 'id': 'unprojectable-record'}
  )
  assert rewind.main(['rewind', 'show', trail]) == 0
  assert 'showing raw records' in capsys.readouterr().out


def test_local_projection_fallback_does_not_fold_rows(open_reader, tmp_path, monkeypatch, capsys):
  installed = True
  local = LocalStore(
    tmp_path / 'backing', projector_for=lambda record: registry.get(record) if installed else None
  )
  trail = _write(local, _native('already indexed'))
  installed = False
  local.append_records(trail, 1, [_native('appended while the store had no projector')])
  open_reader(local)

  projector = registry.require('bro')
  folded: list[int] = []

  def fold(state, step, record):
    folded.append(step)
    return projector.fold(state, step, record)

  original = registry.get
  monkeypatch.setattr(
    registry,
    'get',
    lambda record: replace(projector, fold=fold) if record['format'] == 'bro' else original(record),
  )

  assert rewind.main(['rewind', 'list']) == 0
  assert 'behind' in capsys.readouterr().out
  assert not folded
  assert rewind.main(['rewind', 'show', trail]) == 0
  output = capsys.readouterr().out
  assert 'behind' in output
  assert 'already indexed' in output and 'appended while the store had no projector' in output
  assert 'showing raw records' not in output
  assert not folded


def test_displays_absent_earlier_declarations_launch_context_and_summon_call(
  open_reader, tmp_path, capsys
):
  store = open_reader()
  source = LocalStore(tmp_path / 'import-source')
  trail = _write(source, _native('converted record'))
  earlier = exported_header(source.get_trail(trail))
  del earlier['run']['bro'], earlier['run']['recipe']
  earlier['run']['launch_context'] = [
    {
      'kind': 'message',
      'subtype': 'prompt',
      'title': 'launch prompt',
      'content': 'archived launch text',
    }
  ]
  earlier['summoned_by'] = {'trail_id': 'summoner', 'step': 4, 'call_id': 'named-tool-call'}
  with source.export_snapshot(trail) as (_, rows):
    import_trail(store, earlier, rows, source.get_tool)

  assert rewind.main(['rewind', 'show', trail]) == 0
  output = capsys.readouterr().out
  fields = [line.split() for line in output.splitlines()]
  assert ['bro', 'absent'] in fields and ['recipe', 'absent'] in fields
  assert 'archived launch text' in output
  assert 'summoner @ step 4: call named-tool-call' in output


def test_follow_drains_final_rows_from_the_counted_cursor_and_retries_transient_reads(
  open_reader, monkeypatch, capsys
):
  store = open_reader()
  trail = _write(
    store, _native('initial prompt'), _native('invisible system text', 'system_prompt')
  )
  get_trail = store.get_trail
  reads = 0

  def header(trail_id):
    nonlocal reads
    reads += 1
    if reads == 2:
      raise TransientUnavailable('temporarily busy')
    if reads == 3:
      store.append_records(trail, 2, [_native('final notification', 'notification')])
      store.end_trail(trail, 'ok')
    return get_trail(trail_id)

  get_messages = store.get_messages
  requested: list[int | None] = []

  def messages(trail_id, **kwargs):
    requested.append(kwargs.get('after'))
    return get_messages(trail_id, **kwargs)

  monkeypatch.setattr(store, 'get_trail', header)
  monkeypatch.setattr(store, 'get_messages', messages)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  monkeypatch.setattr(rewind.time, 'sleep', lambda _: None)
  assert rewind.main(['rewind', 'show', '--follow', trail]) == 0
  output = capsys.readouterr()
  assert output.out.count('initial prompt') == 1 and output.out.count('final notification') == 1
  assert 'invisible system text' not in output.out
  assert 'temporarily busy' in output.err
  assert requested == [None, 1]


class TTYBuffer(io.StringIO):
  def isatty(self) -> bool:
    return True


def test_pager_is_only_used_for_a_finite_retained_tty_document(monkeypatch):
  target = TTYBuffer()
  paged: list[str] = []
  monkeypatch.setattr(rewind.sys, 'stdout', target)
  monkeypatch.setattr(rewind.pager, 'page', paged.append)
  configuration = preset('rewind-show', color=ColorMode.NEVER)

  rewind._emit_document('finite', {'no_pager': False, 'follow': False}, configuration)
  rewind._emit_document('follow', {'no_pager': False, 'follow': True}, configuration)

  assert paged == ['finite']
  assert target.getvalue() == 'follow'


@pytest.mark.parametrize('can_project', [True, False], ids=['readable', 'broken'])
@pytest.mark.parametrize('follow', [False, True], ids=['finite', 'follow'])
def test_show_names_both_stamp_states_and_the_failed_step(
  tmp_path,
  open_reader,
  capsys,
  can_project,
  follow,
):
  fail_search = True

  def broken_messages(step: int, record: str):
    raise ValueError('cannot derive search text')

  def projector_for(record: Record):
    projector = registry.get(record)
    if projector is not None and fail_search:
      return replace(projector, messages=broken_messages)
    return projector

  backing = LocalStore(tmp_path / 'backing', projector_for=projector_for)
  trail = _write(backing, _native('still readable'))
  backing.reindex(trail)
  backing.end_trail(trail, 'ok')
  fail_search = not can_project
  client = open_reader(backing)
  argv = ['rewind', 'show', trail] + (['--follow'] if follow else [])

  assert run_cli('bro.trails.rewind', argv) == (0 if can_project else 1)
  shown, diagnostic = capsys.readouterr()
  fields = dict(
    line.split(maxsplit=1)
    for line in shown.splitlines()
    if line.split()[:1] in (['index'], ['search'])
  )
  assert fields['index'].startswith('current')
  assert fields['search'].startswith('behind')
  assert 'failed at step 0: cannot derive search text' in fields['search']
  assert ('still readable' in shown) == can_project
  if not can_project:
    assert (
      'HTTP 500' if isinstance(client, NetworkStore) else 'malformed recorded trail'
    ) in diagnostic
