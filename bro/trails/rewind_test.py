import io
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from selectors import EVENT_READ, DefaultSelector
from threading import Barrier

import pytest

from bro.base import pager
from bro.base.ansi import Colors
from bro.base.args import run_cli
from bro.base.lulid import lulid
from bro.base.spawn import console_script
from bro.trails import rewind
from bro.trails.contract_test_helper import start_request
from bro.trails.derivations import empty_coverage
from bro.trails.display import ColorMode, preset
from bro.trails.local import LocalStore
from bro.trails.model import Edge, Record, TransientUnavailable, tools_sha256
from bro.trails.network import NetworkStore
from bro.trails.projectors import registry
from bro.trails.search import SearchCoverage, SearchPage
from bro.trails.selectors import TimeRange
from bro.trails.server.loopback_test_helper import ALL_PERMISSIONS, serve_store
from bro.trails.store import ROW_PAGE_SIZE, TrailsStore
from bro.trails.transfer import exported_header, import_trail
from bro.workspace.paths import TRAILS_ROOT_ENV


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
  tools: dict[str, list] | None = None,
) -> str:
  request = start_request(edge=edge)
  request['record'] = (
    record
    if record is not None
    else {'format': harness, 'version': 2 if harness == 'bro' else 1, 'id': request['id']}
  )
  request['run'].update(
    harness=harness, location={'workspace': 'workbench'}, recipe={'type': 'fixture', 'model': 'v2'}
  )
  trail_id = store.start_trail(request)['id']
  if records:
    store.append_records(trail_id, 0, list(records), tools=tools)
  return trail_id


def _native(text: str, kind: str = 'user_input') -> str:
  return json.dumps({'at': '2026-11-30T12:00:00Z', 'kind': kind, 'body': text})


def _claude_user(text: str) -> str:
  return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}})


def _native_call(tools: list) -> str:
  response = {
    'model': 'fixture-model',
    'status': 'completed',
    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'reply'}]}],
  }
  return json.dumps(
    {
      'at': '2026-11-30T12:00:00Z',
      'kind': 'llm_call',
      'wire': 'responses',
      'body': {'request': {}, 'response': response},
      'tools_sha256': tools_sha256(tools),
    }
  )


def test_system_prompt_and_tools_read_what_a_resumed_bro_trail_ran_under(open_reader, capsys):
  store = open_reader()
  parent_tools = [{'type': 'function', 'name': 'read', 'description': 'Read a file.\nWhole.'}]
  child_tools = [*parent_tools, {'type': 'function', 'name': 'write', 'description': 'Write é.'}]
  parent = _write(
    store,
    _native('Parent prompt.', 'system_prompt'),
    _native_call(parent_tools),
    _native('past the fork'),
    tools={tools_sha256(parent_tools): parent_tools},
  )
  child = _write(
    store,
    _native('Child prompt.', 'system_prompt'),
    _native('resumed'),
    _native_call(child_tools),
    edge={'trail_id': parent, 'step': 1, 'kind': 'resume'},
    tools={tools_sha256(child_tools): child_tools},
  )

  def printed(*arguments: str) -> str:
    assert rewind.main(['rewind', *arguments]) == 0
    return capsys.readouterr().out

  assert printed('system-prompt', parent) == 'Parent prompt.\n'
  assert printed('system-prompt', child) == 'Child prompt.\n'
  assert json.loads(printed('tools', child)) == child_tools
  assert json.loads(printed('tools', child, '--step', '1')) == parent_tools
  assert 'Write é.' in printed('tools', child)

  assert run_cli('bro.trails.rewind', ['rewind', 'tools', parent, '--step', '0']) == 1
  assert capsys.readouterr().err.endswith(f'no tool list is in force at step 0 of trail {parent}\n')
  assert run_cli('bro.trails.rewind', ['rewind', 'system-prompt', child, '--step', '3']) == 1
  assert 'step 3 lies outside the 3 rows' in capsys.readouterr().err


def test_system_prompt_and_tools_follow_a_claude_request_to_the_shape_its_parent_holds(
  open_reader, capsys
):
  store = open_reader()
  shape = {
    'system': [
      {'type': 'text', 'text': 'You are Claude Code.'},
      {'type': 'text', 'text': '\nBro.'},
    ],
    'tools': [{'name': 'Read', 'description': 'Read a file.', 'input_schema': {}}],
  }
  request = json.dumps({'type': 'api-request', 'shapeHash': 'fixture-shape', 'keep': 0, 'tail': []})
  parent = _write(
    store,
    json.dumps({'type': 'api-request-shape', 'shapeHash': 'fixture-shape', 'shape': shape}),
    request,
    harness='claude',
  )
  child = _write(
    store,
    _claude_user('resumed'),
    request,
    harness='claude',
    edge={'trail_id': parent, 'step': 1, 'kind': 'resume'},
  )

  assert rewind.main(['rewind', 'system-prompt', child]) == 0
  assert capsys.readouterr().out == 'You are Claude Code.\nBro.\n'
  assert rewind.main(['rewind', 'tools', child]) == 0
  assert json.loads(capsys.readouterr().out) == shape['tools']


def test_in_force_reads_reach_a_fork_ancestor_only_when_the_value_lies_there(open_reader, capsys):
  store = open_reader()
  missing = lulid()
  orphan = _write(
    store,
    _native('Child prompt.', 'system_prompt'),
    edge={'trail_id': missing, 'step': 4, 'kind': 'resume'},
  )
  assert rewind.main(['rewind', 'system-prompt', orphan]) == 0
  assert capsys.readouterr().out == 'Child prompt.\n'
  assert run_cli('bro.trails.rewind', ['rewind', 'tools', orphan]) == 1
  assert capsys.readouterr().err.endswith(f'trail not found: {missing}\n')


def test_tools_read_fetches_only_the_row_windows_back_to_the_latest_call(
  open_reader, monkeypatch, capsys
):
  store = open_reader()
  tools = [{'type': 'function', 'name': 'read', 'description': 'Read a file.'}]
  records = [
    _native('Prompt.', 'system_prompt'),
    *(_native(f'input {step}') for step in range(2 * ROW_PAGE_SIZE)),
    _native_call(tools),
  ]
  trail = _write(store, *records, tools={tools_sha256(tools): tools})
  fetch = store.get_rows
  requested: list[int | None] = []

  def get_rows(trail_id, *, after=None, limit=None):
    requested.append(after)
    return fetch(trail_id, after=after, limit=limit)

  monkeypatch.setattr(store, 'get_rows', get_rows)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  assert rewind.main(['rewind', 'tools', trail]) == 0
  assert json.loads(capsys.readouterr().out) == tools
  assert requested and all(
    after is not None and after >= len(records) - ROW_PAGE_SIZE - 1 for after in requested
  )


def test_in_force_reads_name_a_format_no_installed_projector_reads(open_reader, capsys):
  store = open_reader()
  trail = _write(store, 'raw', record={'format': 'uninstalled', 'version': 8, 'id': 'record'})
  assert run_cli('bro.trails.rewind', ['rewind', 'system-prompt', trail]) == 1
  assert 'no projector for uninstalled record version 8' in capsys.readouterr().err


def test_lists_shows_walks_and_searches_the_recorded_fork_through_the_contract(open_reader, capsys):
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
  assert '\n1 USER ' in shown and 'child message' in shown
  assert 'parent message' not in shown

  assert rewind.main(['rewind', 'show', '--chain', child]) == 0
  shown = capsys.readouterr().out
  assert f'── trail {root} ' in shown and f'── trail {child} (branch)' in shown
  assert '\n0 USER ' in shown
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

  search = ['rewind', 'search', '-i', 'PARENT MESSAGE', child]
  assert rewind.main(search) == 1
  assert rewind.main([*search[:2], '--chain', '--harness', 'clau*', *search[2:]]) == 0
  assert capsys.readouterr().out == f'{root}:0:user_input:parent message\n'
  assert rewind.main(['rewind', 'search', '--chain', 'past the fork', child]) == 1


def test_show_keeps_the_readable_segments_of_a_broken_chain(open_reader, capsys):
  store = open_reader()
  ancestor = _write(store, _native('ancestor beyond break'))
  root = _write(
    store, _native('reachable parent'), edge={'trail_id': ancestor, 'step': 0, 'kind': 'branch'}
  )
  short = _write(
    store, _native('child message'), edge={'trail_id': root, 'step': 3, 'kind': 'branch'}
  )
  missing = lulid()
  orphan = _write(
    store, _native('orphan message'), edge={'trail_id': missing, 'step': 0, 'kind': 'branch'}
  )

  assert rewind.main(['rewind', 'show', '--chain', short]) == 0
  shown = capsys.readouterr().out
  assert 'ancestor beyond break' not in shown
  assert (
    shown.index(f'fork step 3 lies past the 1 rows trail {root} holds')
    < shown.index('reachable parent')
    < shown.index('child message')
  )

  assert rewind.main(['rewind', 'show', '--chain', orphan]) == 0
  shown = capsys.readouterr().out
  assert shown.index(f'fork chain breaks: trail not found: {missing}') < shown.index(
    'orphan message'
  )


def test_search_prints_a_hit_at_the_same_step_as_show(open_reader, capsys):
  store = open_reader()
  trail = _write(store, _native('other message'), _native('an indexed message'))

  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'indexed']) == 0
  assert capsys.readouterr().out == f'{trail}:1:user_input:an indexed message\n'
  assert run_cli('bro.trails.rewind', ['rewind', 'show', trail]) == 0
  assert '\n1 USER 2026-11-30 12:00:00\n  an indexed message\n' in capsys.readouterr().out


@pytest.mark.parametrize(
  'options',
  [
    ['-C', '21'],
    ['-B', '-1'],
    ['-m', '-1'],
    ['-m', '0'],
    ['--start', '2025-02-29'],
    ['--bro', 'a,,b'],
    ['--type', 'a,'],
    ['--tool', ',a'],
  ],
)
def test_search_usage_errors_exit_two_before_opening_the_store(monkeypatch, capsys, options):
  def unexpected_store():
    pytest.fail('invalid options opened the store')

  monkeypatch.setattr(rewind, 'default_store', unexpected_store)
  assert run_cli('bro.trails.rewind', ['rewind', 'search', *options, 'target']) == 2
  shown, diagnostic = capsys.readouterr()
  assert not shown and 'ERROR' in diagnostic


def test_search_unknown_option_exits_two(capsys):
  with pytest.raises(SystemExit) as failure:
    run_cli('bro.trails.rewind', ['rewind', 'search', '--unknown', 'target'])
  assert failure.value.code == 2
  assert 'unrecognized arguments: --unknown' in capsys.readouterr().err


def test_search_distinguishes_invalid_patterns_and_missing_trails_from_no_match(
  open_reader, capsys
):
  store = open_reader()
  trail = _write(store, _native('unrelated message'))
  assert run_cli('bro.trails.rewind', ['rewind', 'search', '(?=no)']) == 2
  assert 'lookaround' in capsys.readouterr().err
  missing = lulid()
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target', missing]) == 2
  assert missing in capsys.readouterr().err
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target', trail]) == 1
  assert capsys.readouterr() == ('', '')


def test_search_exits_two_when_the_service_is_unreachable(tmp_path, monkeypatch, capsys):
  with serve_store(LocalStore(tmp_path / 'source')) as url:
    pass
  monkeypatch.setattr(rewind, 'default_store', lambda: NetworkStore(url, ALL_PERMISSIONS))
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target']) == 2
  shown, diagnostic = capsys.readouterr()
  assert not shown and 'ERROR' in diagnostic and 'Traceback' not in diagnostic


def test_search_streams_pages_and_counts_matches_not_context(open_reader, capsys, monkeypatch):
  store = open_reader()
  trail = _write(
    store,
    _native('before first\nfirst match\nafter first'),
    _native('before second\nsecond match\nafter second\nthird match'),
    _native('fourth match'),
  )
  search = store.search
  printed = []
  cursors = []

  def one_entry(query, cursor=None):
    printed.append(capsys.readouterr().out)
    cursors.append(cursor)
    return search(query, cursor, limit=1)

  monkeypatch.setattr(store, 'search', one_entry)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  args = ['rewind', 'search', '-C', '2', '-B', '0', '-A', '1', '-m', '2', 'match', trail]
  assert run_cli('bro.trails.rewind', args) == 0
  assert cursors[0] is None and len(cursors) == 2 and cursors[1] is not None
  assert printed == [
    '',
    f'{trail}:0:user_input:first match\n{trail}-0-user_input-after first\n',
  ]
  assert capsys.readouterr().out == (
    f'--\n{trail}:1:user_input:second match\n{trail}-1-user_input-after second\n'
  )


def test_search_applies_name_and_time_selectors_and_system_prompt_opt_in(open_reader, capsys):
  store = open_reader()
  native = _write(store, _native('target prompt', 'system_prompt'), _native('target input'))
  _write(store, _claude_user('target in other harness'), harness='claude')
  command = [
    'rewind',
    'search',
    '--harness',
    'br?',
    '--bro',
    'lead,d*',
    '--provider',
    'fix*',
    '--model',
    'v2',
    '--start',
    '2026-11-30T12',
    '--end',
    '2026-11-30T13',
  ]
  assert rewind.main([*command, 'target']) == 0
  user_hit = f'{native}:1:user_input:target input\n'
  prompt_hit = f'{native}:0:system_prompt:target prompt\n'
  assert capsys.readouterr().out == user_hit
  assert rewind.main([*command, '--system-prompts', 'target']) == 0
  assert capsys.readouterr().out == prompt_hit + user_hit
  assert rewind.main([*command, '--type', 'system_prompt', 'target']) == 0
  assert capsys.readouterr().out == prompt_hit


def test_tool_search_over_recorded_labels_and_show_call_result_steps(open_reader, capsys):
  store = open_reader()
  name = 'look\x1b\x9b\nup'
  call = json.dumps(
    {
      'type': 'assistant',
      'message': {
        'model': 'fixture',
        'id': 'answer',
        'usage': {},
        'content': [{'type': 'tool_use', 'id': 'call', 'name': name, 'input': {}}],
      },
    }
  )
  result = json.dumps(
    {
      'type': 'user',
      'message': {
        'role': 'user',
        'content': [
          {'type': 'tool_result', 'tool_use_id': 'call', 'content': 'found\x1b\x9b\ttext'}
        ],
      },
    }
  )
  trail = _write(store, call, result, harness='claude')
  assert rewind.main(['rewind', 'show', trail]) == 0
  shown = capsys.readouterr().out
  assert '\n0–1 ASSISTANT ' in shown and 'found' in shown
  assert '\x1b' not in shown and '\x9b' not in shown

  assert (
    rewind.main(
      [
        'rewind',
        'search',
        '--type',
        'tool_result',
        '--tool',
        'look*up',
        '--color',
        'always',
        'found.',
      ]
    )
    == 0
  )
  line = capsys.readouterr().out
  color = Colors(True)
  highlight = f'{color.bold}{color.red}found�{color.reset}'
  assert f'tool_result look���up{color.cyan}:{color.reset}{highlight}�\ttext\n' in line
  assert '\x9b' not in line


def test_search_reports_gaps_and_skipped_locations_without_changing_no_match_status(
  open_reader, capsys, monkeypatch
):
  store = open_reader()
  trail = _write(store, _native('no matching rows'))

  def pages(query, cursor=None) -> SearchPage:
    coverage: SearchCoverage = {**empty_coverage(), 'trails': 2}
    if cursor is None:
      coverage.update(absent=1, rows_behind=8, behind=1)
    else:
      coverage.update(older=1, failed=1)
    return {
      'hits': [],
      'next': 'continuation' if cursor is None else None,
      'reached': '2026-11-30T12:00:00Z',
      'budget_exhausted': cursor is None,
      'skipped': [{'trail_id': trail, 'step': 3, 'position': 1}] if cursor is None else [],
      'coverage': coverage,
    }

  monkeypatch.setattr(store, 'search', pages)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target']) == 1
  shown, diagnostic = capsys.readouterr()
  assert not shown
  assert f'skipped {trail}:3:' in diagnostic
  assert 'searched 2 trails, back to 2026-11-30' in diagnostic
  assert (
    'searched 4 trails; 1 with text from an older revision; '
    '2 trails (8 rows) not yet indexed; 1 trail failed'
  ) in diagnostic


def test_search_reports_singular_trail_and_row_counts(tmp_path, capsys, monkeypatch):
  store = LocalStore(tmp_path / 'store')
  trail = _write(store, _native('no matching rows'))

  def pages(query, cursor=None) -> SearchPage:
    coverage: SearchCoverage = {**empty_coverage(), 'trails': 0}
    if cursor is None:
      coverage.update(trails=1, absent=1, rows_behind=1)
    return {
      'hits': [],
      'next': 'continuation' if cursor is None else None,
      'reached': '2026-11-30T12:00:00Z',
      'budget_exhausted': cursor is None,
      'skipped': [],
      'coverage': coverage,
    }

  monkeypatch.setattr(store, 'search', pages)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target', trail]) == 1
  shown, diagnostic = capsys.readouterr()
  assert not shown
  assert 'searched 1 trail, back to 2026-11-30' in diagnostic
  assert 'searched 1 trail; 1 trail (1 row) not yet indexed' in diagnostic


def test_search_reports_store_line_truncation_on_a_hit(open_reader, capsys):
  store = open_reader()
  trail = _write(store, _native('target\n' * 100))
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target', trail]) == 0
  shown, diagnostic = capsys.readouterr()
  assert len(shown.splitlines()) == 50
  assert '1 message cut at the matching-line limit' in diagnostic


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

  rewind._emit_document('finite', {'no_pager': False, 'follow': False}, paging=configuration.paging)
  rewind._emit_document('follow', {'no_pager': False, 'follow': True}, paging=configuration.paging)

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


def test_search_stops_requesting_pages_when_the_pager_exits(open_reader, monkeypatch, capsys):
  store = open_reader()
  trail = _write(store, _native('first target'), _native('another target'))
  search = store.search

  def first_page(query, cursor=None):
    assert cursor is None, 'requested another page after pager exit'
    page = search(query, limit=1)
    assert page['next'] is not None
    (hit,) = page['hits']
    return {
      **page,
      'budget_exhausted': True,
      'hits': [{**hit, 'truncated': True}],
      'skipped': [{'trail_id': trail, 'step': 1}],
    }

  @contextmanager
  def quitting_pager(*, enabled):
    assert enabled
    with subprocess.Popen(
      [sys.executable, '-c', 'import sys; sys.stdin.readline()'],
      stdin=subprocess.PIPE,
      text=True,
    ) as child:
      assert child.stdin is not None

      class OneLinePager(pager.PagerOutput):
        def write(self, text: str) -> bool:
          written = super().write(text)
          assert child.wait(timeout=5) == 0
          return written

      yield OneLinePager(child.stdin, child)
      assert not capsys.readouterr().err

  monkeypatch.setattr(store, 'search', first_page)
  monkeypatch.setattr(rewind, 'default_store', lambda: store)
  monkeypatch.setattr(pager, 'output', quitting_pager)
  monkeypatch.setattr(rewind.sys.stdout, 'isatty', lambda: True)
  assert run_cli('bro.trails.rewind', ['rewind', 'search', 'target', trail]) == 0
  shown, diagnostic = capsys.readouterr()
  assert not shown and 'back to' not in diagnostic
  assert '1 message cut at the matching-line limit' in diagnostic
  assert f'skipped {trail}:1:' in diagnostic


@pytest.mark.parametrize('follow', [False, True], ids=['finite', 'follow'])
def test_chain_keeps_orphan_tool_results_in_their_segment(open_reader, capsys, follow):
  store = open_reader()
  orphan = json.dumps(
    {
      'at': '2026-11-30T12:00:00Z',
      'kind': 'tool_result',
      'call_id': 'a-call-outside-this-trail',
      'body': 'orphan tool output',
    }
  )
  parent = _write(store, orphan)
  child = _write(
    store, _native('child message'), edge={'trail_id': parent, 'step': 0, 'kind': 'branch'}
  )
  store.end_trail(child, 'ok')
  options = ['--follow'] if follow else []
  assert rewind.main(['rewind', 'show', '--chain', *options, child]) == 0
  shown = capsys.readouterr().out
  assert shown.index(f'── trail {parent}') < shown.index('orphan tool output')
  assert shown.index('orphan tool output') < shown.index(f'── trail {child}')
  assert shown.index(f'── trail {child}') < shown.index('child message')


def test_search_status_survives_a_closed_output_pipe(tmp_path):
  environment = {**os.environ, TRAILS_ROOT_ENV: str(tmp_path), 'BRO_STORE': str(tmp_path)}
  store = LocalStore(tmp_path / 'store')
  record = _native(('target ' + 'x' * 400 + '\n') * 50)
  trail = _write(store, *([record] * 8))

  with (
    subprocess.Popen(
      [console_script('rewind'), 'search', 'target', trail],
      env=environment,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      pipesize=4096,
    ) as process,
    ExitStack() as cleanup,
  ):
    cleanup.callback(process.kill)
    assert process.stdout is not None and process.stderr is not None
    with process.stdout as pipe, DefaultSelector() as ready:
      ready.register(pipe, EVENT_READ)
      assert ready.select(timeout=10), 'rewind did not write its first line'
      first_line = pipe.readline()
    assert process.wait(timeout=10) == 0, process.stderr.read()
    assert first_line.startswith(f'{trail}:0:user_input:target'.encode())
    assert process.stderr.read() == b''
