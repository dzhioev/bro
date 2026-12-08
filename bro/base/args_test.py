#!/usr/bin/env python
import re
import sys
from types import SimpleNamespace

import pytest

from bro.base.args import (
  REMAINDER,
  ArgumentTypeError,
  CLIError,
  Parser,
  canonical_cli_name,
  command_signature,
  current_cli_name,
  list_parser,
  moment_parser,
  run_cli,
)


def test_store_once_rejects_repetition_across_aliases_without_retaining_state(capsys):
  parser = Parser()
  parser.add_argument('--value', '-v', action='store_once', default='default')
  assert parser.parse(['command', '--value', 'default']) == {'value': 'default'}
  with pytest.raises(SystemExit) as error:
    parser.parse(['command', '-v', 'default', '--value', 'other'])
  assert error.value.code == 2
  assert 'may only be specified once' in capsys.readouterr().err
  assert parser.parse(['command', '--value', 'other']) == {'value': 'other'}


class TestExclusiveGroups:
  def test_exclusive_groups_allows_first_group(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    args = parser.parse_args(['--start', '2024-01-01', '--end', '2024-01-02'])
    assert args.start == '2024-01-01'
    assert args.end == '2024-01-02'
    assert args.yesterday is False

  def test_exclusive_groups_allows_second_group(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    args = parser.parse_args(['--yesterday'])
    assert args.start is None
    assert args.end is None
    assert args.yesterday is True

  def test_exclusive_groups_allows_partial_first_group(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    args = parser.parse_args(['--start', '2024-01-01'])
    assert args.start == '2024-01-01'
    assert args.end is None

  def test_exclusive_groups_rejects_mixed_usage(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    with pytest.raises(SystemExit):
      parser.parse_args(['--start', '2024-01-01', '--yesterday'])

  def test_exclusive_groups_rejects_all_groups(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    with pytest.raises(SystemExit):
      parser.parse_args(['--start', '2024-01-01', '--end', '2024-01-02', '--yesterday'])

  def test_exclusive_groups_in_help(self):
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start', 'end'], ['yesterday'])

    help_text = parser.format_help()
    assert 'Constraints:' in help_text
    assert '{--start, --end}' in help_text
    assert '--yesterday' in help_text
    assert 'mutually exclusive' in help_text

  def test_exclusive_groups_single_item_group_no_braces(self):
    parser = Parser()
    parser.add_argument('--foo')
    parser.add_argument('--bar')
    parser.add_exclusive_groups(['foo'], ['bar'])

    help_text = parser.format_help()
    assert '--foo | --bar' in help_text
    assert '{--foo}' not in help_text

  def test_exclusive_groups_hyphenated_args(self):
    parser = Parser()
    parser.add_argument('--group-by')
    parser.add_argument('--quick', action='store_true')
    parser.add_exclusive_groups(['group_by'], ['quick'])

    help_text = parser.format_help()
    assert '--group-by' in help_text

  def test_no_exclusive_groups_no_constraints_in_help(self):
    parser = Parser()
    parser.add_argument('--foo')

    help_text = parser.format_help()
    assert 'Constraints:' not in help_text


class TestMomentParser:
  def test_parses_date(self):
    m = moment_parser('2024-01-15')
    assert m.year == 2024
    assert m.month == 1
    assert m.day == 15

  def test_parses_datetime(self):
    m = moment_parser('2024-01-15T10:30:00')
    assert m.hour == 10
    assert m.minute == 30

  def test_parses_now(self):
    m = moment_parser('now')
    assert m is not None

  def test_invalid_raises_argument_type_error(self):
    with pytest.raises(ArgumentTypeError):
      moment_parser('invalid-date')


class TestListParser:
  def test_parses_single_item(self):
    result = list_parser('foo')
    assert result == ['foo']

  def test_parses_multiple_items(self):
    result = list_parser('foo,bar,baz')
    assert result == ['foo', 'bar', 'baz']

  def test_strips_whitespace(self):
    result = list_parser('foo , bar , baz')
    assert result == ['foo', 'bar', 'baz']


def _parse_env_table(out: str) -> list[dict[str, str]]:
  lines = [line for line in out.splitlines() if line.strip() != '']
  assert len(lines) > 0, 'expected at least a header row'
  header = re.split(r'\s{2,}', lines[0].strip())
  rows = []
  for line in lines[1:]:
    cells = re.split(r'\s{2,}', line.strip())
    assert len(cells) == len(header), f'row/header width mismatch: {cells!r} vs {header!r}'
    rows.append(dict(zip(header, cells, strict=True)))
  return rows


def _row_for(rows: list[dict[str, str]], env_name: str) -> dict[str, str]:
  matching = [r for r in rows if r['ENV_NAME'] == env_name]
  assert len(matching) == 1, f'expected exactly one row for {env_name}, got {matching!r}'
  return matching[0]


class TestParser:
  def test_parse_method(self):
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse(['script.py', '--foo', 'bar'])
    assert args == {'foo': 'bar'}

  def test_parse_records_only_the_program_basename(self):
    Parser().parse(['/opt/tools/rewind'])

    assert current_cli_name() == 'rewind'


class TestVersion:
  def test_prints_the_supplied_line_and_exits(self, capsys):
    parser = Parser()
    parser.add_version(lambda: 'demo 1.0')

    with pytest.raises(SystemExit) as exited:
      parser.parse(['demo', '--version'])

    assert exited.value.code == 0
    assert capsys.readouterr().out == 'demo 1.0\n'

  def test_computes_the_line_only_when_asked(self):
    def version() -> str:
      raise AssertionError('computed without --version')

    parser = Parser()
    parser.add_version(version)
    parser.add_argument('--foo')

    assert parser.parse(['demo', '--foo', 'bar']) == {'foo': 'bar'}


class TestRunCli:
  def test_runs_the_named_module_under_its_canonical_name(self, tmp_path, monkeypatch):
    (tmp_path / 'package').mkdir()
    (tmp_path / 'package' / '__init__.py').write_text('')
    (tmp_path / 'package' / 'time_util.py').write_text('def main(argv):\n  return argv\n')
    monkeypatch.syspath_prepend(str(tmp_path))

    assert run_cli('package.time_util', ['rewind', '--flag']) == ['rewind', '--flag']
    assert canonical_cli_name() == 'package.time-util'

  def test_reports_a_cli_error_without_escaping(self, monkeypatch, caplog):
    def fail(_argv):
      raise CLIError('malformed user configuration')

    monkeypatch.setattr(
      'bro.base.args.importlib.import_module',
      lambda _module: SimpleNamespace(main=fail),
    )

    assert run_cli('package.command', ['command']) == 1
    assert 'malformed user configuration' in caplog.text

  def test_global_flags_removed_from_args(self):
    parser = Parser()
    args = parser.parse(['script.py', '--allow-env'])
    assert 'log' not in args
    assert 'verbose' not in args
    assert 'info' not in args
    assert 'print_env' not in args
    assert 'allow_env' not in args


class TestEnvVarBasics:
  def test_env_ignored_without_allow_env(self, monkeypatch):
    monkeypatch.setenv('FOO', 'from_env')
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse_args([])
    assert args.foo is None

  def test_env_applied_with_allow_env(self, monkeypatch):
    monkeypatch.setenv('FOO', 'from_env')
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse_args(['--allow-env'])
    assert args.foo == 'from_env'

  def test_cli_overrides_env(self, monkeypatch):
    monkeypatch.setenv('FOO', 'from_env')
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse_args(['--allow-env', '--foo', 'from_cli'])
    assert args.foo == 'from_cli'

  def test_env_name_hyphen_to_underscore(self, monkeypatch):
    monkeypatch.setenv('SERVER_URL', 'http://foo')
    parser = Parser()
    parser.add_argument('--server-url')
    args = parser.parse_args(['--allow-env'])
    assert args.server_url == 'http://foo'

  def test_default_used_when_env_unset(self):
    parser = Parser()
    parser.add_argument('--foo', default='default')
    args = parser.parse_args(['--allow-env'])
    assert args.foo == 'default'


class TestEnvTypeCoercion:
  def test_int_type(self, monkeypatch):
    monkeypatch.setenv('PORT', '8080')
    parser = Parser()
    parser.add_argument('--port', type=int)
    args = parser.parse_args(['--allow-env'])
    assert args.port == 8080

  def test_list_parser(self, monkeypatch):
    monkeypatch.setenv('ITEMS', 'a,b,c')
    parser = Parser()
    parser.add_argument('--items', type=list_parser)
    args = parser.parse_args(['--allow-env'])
    assert args.items == ['a', 'b', 'c']

  def test_moment_parser(self, monkeypatch):
    monkeypatch.setenv('WHEN', '2024-01-15')
    parser = Parser()
    parser.add_argument('--when', type=moment_parser)
    args = parser.parse_args(['--allow-env'])
    assert args.when.year == 2024
    assert args.when.month == 1
    assert args.when.day == 15

  def test_bad_type_errors_cleanly(self, monkeypatch):
    monkeypatch.setenv('PORT', 'not-a-number')
    parser = Parser()
    parser.add_argument('--port', type=int)
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env'])


class TestEnvBooleans:
  def test_store_true_env_1(self, monkeypatch):
    monkeypatch.setenv('FLAG', '1')
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    args = parser.parse_args(['--allow-env'])
    assert args.flag is True

  def test_store_true_env_0(self, monkeypatch):
    monkeypatch.setenv('FLAG', '0')
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    args = parser.parse_args(['--allow-env'])
    assert args.flag is False

  def test_store_true_env_invalid(self, monkeypatch, capsys):
    monkeypatch.setenv('FLAG', 'yes')
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env'])
    error = capsys.readouterr().err
    assert re.search(r'invalid value for env FLAG', error)

  def test_store_false_env_1_yields_false(self, monkeypatch):
    # store_false default is True; passing the flag sets to False.
    # VAR=1 == "fire the flag" == value becomes False.
    monkeypatch.setenv('QUIET', '1')
    parser = Parser()
    parser.add_argument('--quiet', action='store_false')
    args = parser.parse_args(['--allow-env'])
    assert args.quiet is False

  def test_store_false_env_0_yields_default_true(self, monkeypatch):
    monkeypatch.setenv('QUIET', '0')
    parser = Parser()
    parser.add_argument('--quiet', action='store_false')
    args = parser.parse_args(['--allow-env'])
    assert args.quiet is True

  def test_verbose_env_triggered(self, monkeypatch):
    import logging as _logging

    from bro.base import log

    monkeypatch.setenv('VERBOSE', '1')
    log.set_level(_logging.INFO)
    parser = Parser()
    parser.parse_args(['--allow-env'])
    assert _logging.getLogger('bro').level == log.VERBOSE
    log.set_level(_logging.INFO)

  def test_allow_env_itself_not_env_backed(self, monkeypatch):
    monkeypatch.setenv('ALLOW_ENV', '1')
    monkeypatch.setenv('FOO', 'from_env')
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse_args([])
    assert args.foo is None


class TestEnvRequiredAndExclusive:
  def test_required_satisfied_by_env(self, monkeypatch):
    monkeypatch.setenv('TOKEN', 'secret')
    parser = Parser()
    parser.add_argument('--token', required=True)
    args = parser.parse_args(['--allow-env'])
    assert args.token == 'secret'

  def test_required_still_errors_without_env_and_without_allow_env(self):
    parser = Parser()
    parser.add_argument('--token', required=True)
    with pytest.raises(SystemExit):
      parser.parse_args([])

  def test_required_errors_without_env_even_with_allow_env(self):
    parser = Parser()
    parser.add_argument('--token', required=True)
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env'])

  def test_exclusive_groups_fire_on_env_values(self, monkeypatch):
    monkeypatch.setenv('START', '2024-01-01')
    parser = Parser()
    parser.add_argument('--start')
    parser.add_argument('--yesterday', action='store_true')
    parser.add_exclusive_groups(['start'], ['yesterday'])
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env', '--yesterday'])


class TestHelpAnnotation:
  def test_help_annotates_env_name(self):
    parser = Parser()
    parser.add_argument('--server-url', help='server URL')
    parser.parse_args(['--allow-env'])
    help_text = parser.format_help()
    assert '(env: SERVER_URL)' in help_text

  def test_help_annotates_without_user_help(self):
    parser = Parser()
    parser.add_argument('--foo')
    parser.parse_args(['--allow-env'])
    help_text = parser.format_help()
    assert '(env: FOO)' in help_text

  def test_help_omits_env_name_without_allow_env(self):
    parser = Parser()
    parser.add_argument('--server-url', help='server URL')
    help_text = parser.format_help()
    assert '(env: SERVER_URL)' not in help_text

  def test_no_annotation_for_env_false(self):
    parser = Parser()
    parser.add_argument('--token', env=False, help='token')
    help_text = parser.format_help()
    assert '(env: TOKEN)' not in help_text

  def test_no_annotation_for_positional(self):
    parser = Parser()
    parser.add_argument('target', help='target id')
    help_text = parser.format_help()
    assert '(env: TARGET)' not in help_text

  def test_no_annotation_for_allow_env_and_print_env(self):
    parser = Parser()
    help_text = parser.format_help()
    assert '(env: ALLOW_ENV)' not in help_text
    assert '(env: PRINT_ENV)' not in help_text

  def test_no_annotation_for_unsupported_action(self):
    parser = Parser()
    parser.add_argument('--items', nargs='*', help='items')
    help_text = parser.format_help()
    assert '(env: ITEMS)' not in help_text


class TestEnvOptOut:
  def test_env_false_ignores_env(self, monkeypatch):
    monkeypatch.setenv('TOKEN', 'from_env')
    parser = Parser()
    parser.add_argument('--token', env=False)
    args = parser.parse_args(['--allow-env'])
    assert args.token is None

  def test_positional_ignores_env(self, monkeypatch):
    monkeypatch.setenv('TARGET', 'from_env')
    parser = Parser()
    parser.add_argument('target')
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env'])


class TestUnsupportedActions:
  def test_nargs_star_registers_ok(self):
    parser = Parser()
    parser.add_argument('--items', nargs='*', default=[])
    args = parser.parse_args([])
    assert args.items == []

  def test_nargs_star_raises_when_env_set(self, monkeypatch):
    monkeypatch.setenv('ITEMS', 'a,b,c')
    parser = Parser()
    parser.add_argument('--items', nargs='*', default=[])
    with pytest.raises(NotImplementedError):
      parser.parse_args(['--allow-env'])

  def test_nargs_star_silent_when_allow_env_off(self, monkeypatch):
    monkeypatch.setenv('ITEMS', 'a,b,c')
    parser = Parser()
    parser.add_argument('--items', nargs='*', default=[])
    args = parser.parse_args([])
    assert args.items == []

  def test_append_raises_when_env_set(self, monkeypatch):
    monkeypatch.setenv('TAG', 'x')
    parser = Parser()
    parser.add_argument('--tag', action='append')
    with pytest.raises(NotImplementedError):
      parser.parse_args(['--allow-env'])

  def test_count_raises_when_env_set(self, monkeypatch):
    monkeypatch.setenv('VV', '2')
    parser = Parser()
    parser.add_argument('--vv', action='count', default=0)
    with pytest.raises(NotImplementedError):
      parser.parse_args(['--allow-env'])


class TestPrintEnv:
  def test_print_env_exits(self):
    parser = Parser()
    parser.add_argument('--foo')
    with pytest.raises(SystemExit) as exception_info:
      parser.parse_args(['--print-env'])
    assert exception_info.value.code == 0

  def test_print_env_includes_verbose(self, capsys):
    parser = Parser()
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    env_names = {r['ENV_NAME'] for r in _parse_env_table(capsys.readouterr().out)}
    assert 'VERBOSE' in env_names
    assert 'ALLOW_ENV' not in env_names
    assert 'PRINT_ENV' not in env_names

  def test_print_env_src_default(self, capsys):
    parser = Parser()
    parser.add_argument('--foo', default='x')
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'FOO')
    assert row == {'SRC': 'D', 'ENV_NAME': 'FOO', 'CURRENT VALUE': 'x', 'ENV VALUE': '(not set)'}

  def test_print_env_src_argument(self, capsys):
    parser = Parser()
    parser.add_argument('--foo')
    with pytest.raises(SystemExit):
      parser.parse_args(['--foo', 'bar', '--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'FOO')
    assert row == {'SRC': 'A', 'ENV_NAME': 'FOO', 'CURRENT VALUE': 'bar', 'ENV VALUE': '(not set)'}

  def test_print_env_src_env(self, capsys, monkeypatch):
    monkeypatch.setenv('FOO', 'from_env')
    parser = Parser()
    parser.add_argument('--foo')
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env', '--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'FOO')
    assert row == {
      'SRC': 'E',
      'ENV_NAME': 'FOO',
      'CURRENT VALUE': 'from_env',
      'ENV VALUE': 'from_env',
    }

  def test_print_env_shows_lurking_env_when_allow_env_off(self, capsys, monkeypatch):
    monkeypatch.setenv('FOO', 'lurking')
    parser = Parser()
    parser.add_argument('--foo', default='default')
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'FOO')
    assert row == {
      'SRC': 'D',
      'ENV_NAME': 'FOO',
      'CURRENT VALUE': 'default',
      'ENV VALUE': 'lurking',
    }

  def test_print_env_masks_secret(self, capsys, monkeypatch):
    monkeypatch.setenv('TOKEN', 'super-secret')
    parser = Parser()
    parser.add_argument('--token', secret=True)
    with pytest.raises(SystemExit):
      parser.parse_args(['--allow-env', '--print-env'])
    out = capsys.readouterr().out
    assert 'super-secret' not in out
    row = _row_for(_parse_env_table(out), 'TOKEN')
    assert row == {'SRC': 'E', 'ENV_NAME': 'TOKEN', 'CURRENT VALUE': '***', 'ENV VALUE': '***'}

  def test_print_env_excludes_env_false(self, capsys):
    parser = Parser()
    parser.add_argument('--foo')
    parser.add_argument('--bar', env=False)
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    rows = _parse_env_table(capsys.readouterr().out)
    env_names = {r['ENV_NAME'] for r in rows}
    assert 'FOO' in env_names
    assert 'BAR' not in env_names

  def test_print_env_excludes_unsupported_action(self, capsys):
    parser = Parser()
    parser.add_argument('--foo')
    parser.add_argument('--items', nargs='*')
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    rows = _parse_env_table(capsys.readouterr().out)
    env_names = {r['ENV_NAME'] for r in rows}
    assert 'FOO' in env_names
    assert 'ITEMS' not in env_names

  def test_print_env_bool_formatting(self, capsys):
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    with pytest.raises(SystemExit):
      parser.parse_args(['--flag', '--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'FLAG')
    assert row == {'SRC': 'A', 'ENV_NAME': 'FLAG', 'CURRENT VALUE': '1', 'ENV VALUE': '(not set)'}

  def test_print_env_list_formatting(self, capsys):
    parser = Parser()
    parser.add_argument('--items', type=list_parser, default=['x', 'y'])
    with pytest.raises(SystemExit):
      parser.parse_args(['--print-env'])
    row = _row_for(_parse_env_table(capsys.readouterr().out), 'ITEMS')
    assert row == {
      'SRC': 'D',
      'ENV_NAME': 'ITEMS',
      'CURRENT VALUE': 'x,y',
      'ENV VALUE': '(not set)',
    }


class TestReconstruct:
  def test_store_true_flags(self):
    parser = Parser()
    parser.add_argument('-c', '--container', action='store_true')
    parser.add_argument('--drop', action='store_true')
    args = parser.parse(['cmd', '-c'])
    assert parser.reconstruct(args) == [parser.prog, '-c']

  def test_value_arg_included_when_set(self):
    parser = Parser()
    parser.add_argument('--name', default=None)
    args = parser.parse(['cmd', '--name', 'foo'])
    assert parser.reconstruct(args) == [parser.prog, '--name', 'foo']

  def test_value_arg_omitted_when_default(self):
    parser = Parser()
    parser.add_argument('--name', default='team')
    args = parser.parse(['cmd'])
    assert parser.reconstruct(args) == [parser.prog]

  def test_positional_and_remainder(self):
    parser = Parser()
    parser.add_argument('target')
    parser.add_argument('extra', nargs=REMAINDER)
    args = parser.parse(['cmd', 'mytarget', '--foo', 'bar'])
    assert parser.reconstruct(args) == [parser.prog, 'mytarget', '--foo', 'bar']

  def test_prog_override_string(self):
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    args = parser.parse(['cmd', '--flag'])
    assert parser.reconstruct(args, prog='mycli') == ['mycli', '--flag']

  def test_prog_override_list(self):
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    args = parser.parse(['cmd', '--flag'])
    assert parser.reconstruct(args, prog=['ride', 'ss']) == ['ride', 'ss', '--flag']

  def test_exclude(self):
    parser = Parser()
    parser.add_argument('-c', '--container', action='store_true')
    parser.add_argument('--auto', action='store_true')
    parser.add_argument('-p', '--prompt', default=None)
    args = parser.parse(['cmd', '-c', '--auto', '-p', 'hello'])
    result = parser.reconstruct(args, exclude=('prompt',))
    assert result == [parser.prog, '-c', '--auto']

  def test_global_flags_excluded(self):
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    args = parser.parse(['cmd', '--flag'])
    # global flags like --verbose are not in the output
    result = parser.reconstruct(args)
    assert '--verbose' not in result
    assert '--allow-env' not in result
    assert '--flag' in result

  def test_namespace_input(self):
    parser = Parser()
    parser.add_argument('--flag', action='store_true')
    namespace = parser.parse_args(['--flag'])
    result = parser.reconstruct(namespace)
    assert result == [parser.prog, '--flag']

  def test_empty_remainder(self):
    parser = Parser()
    parser.add_argument('name')
    parser.add_argument('rest', nargs=REMAINDER)
    args = parser.parse(['cmd', 'foo'])
    assert parser.reconstruct(args) == [parser.prog, 'foo']

  def test_append_action_repeats_flag(self):
    parser = Parser()
    parser.add_argument('--grant', action='append', default=None)
    args = parser.parse(['cmd', '--grant', 'a', '--grant', 'b'])
    assert parser.reconstruct(args) == [parser.prog, '--grant', 'a', '--grant', 'b']

  def test_append_action_omitted_when_none(self):
    parser = Parser()
    parser.add_argument('--grant', action='append', default=None)
    args = parser.parse(['cmd'])
    assert parser.reconstruct(args) == [parser.prog]

  def test_subparser_reconstruct(self):
    parser = Parser()
    subparsers = parser.add_subparsers(dest='cmd')
    subparser = subparsers.add_parser('ss')
    subparser.add_argument('-c', '--container', action='store_true')
    subparser.add_argument('--mcp', action='store_true')
    subparser.add_argument('name')
    subparser.add_argument('extra', nargs=REMAINDER)
    args = parser.parse(['cmd', 'ss', '-c', '--mcp', 'myname', '--foo'])
    result = subparser.reconstruct(args, prog=['ride', 'ss'])
    assert result == ['ride', 'ss', '-c', '--mcp', 'myname', '--foo']


class TestParseArgvBoundary:
  def test_parse_args_ignores_sys_argv(self, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['prog', '--foo', 'leaked'])
    parser = Parser()
    parser.add_argument('--foo')
    args = parser.parse_args([])
    assert args.foo is None

  def test_parse_strips_prog_name(self):
    parser = Parser()
    parser.add_argument('--foo')
    assert parser.parse(['prog', '--foo', 'bar']) == {'foo': 'bar'}


class TestDispatch:
  def _build(self) -> Parser:
    parser = Parser()
    subparsers = parser.add_subparsers(dest='cmd')
    create = subparsers.add_parser('create')
    create.add_argument('--title')
    create.set_handler(lambda title=None: ('create', title))
    subparsers.add_parser('list').set_handler(lambda: 'listed')
    return parser

  def test_routes_with_kwargs(self):
    assert self._build().dispatch(['prog', 'create', '--title', 'hi']) == ('create', 'hi')

  def test_routes_no_arg_subcommand(self):
    assert self._build().dispatch(['prog', 'list']) == 'listed'

  def test_no_subcommand_prints_help_returns_1(self, capsys):
    assert self._build().dispatch(['prog']) == 1
    assert 'usage' in capsys.readouterr().err.lower()

  def test_requires_subparsers(self):
    parser = Parser()
    with pytest.raises(RuntimeError):
      parser.dispatch(['prog'])

  def test_set_handler_returns_parser(self):
    parser = Parser()
    subparsers = parser.add_subparsers(dest='cmd')
    p = subparsers.add_parser('x')
    assert p.set_handler(lambda: None) is p


class TestStdlibOnlyImport:
  # cwd is the repo root (run_tests invokes pytest there), so `import
  # bro.base.args` resolves in this subprocess.
  def test_imports_and_parses_with_stdlib_only(self):
    # bro.base.args must import and parse in a stdlib-only environment (no venv)
    import subprocess

    code = (
      'import sys; preloaded = set(sys.modules); '
      'import bro.base.args; '
      "bro.base.args.Parser().parse(['prog']); "
      "loaded = {name.partition('.')[0] for name in set(sys.modules) - preloaded}; "
      "print(sorted(loaded - sys.stdlib_module_names - {'bro'}))"
    )
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '[]'


class TestLogFlag:
  def test_log_sets_level_and_exports(self):
    import logging as _logging
    import os

    from bro.base import log

    parser = Parser()
    parser.parse_args(['--log', 'warning'])
    assert _logging.getLogger('bro').level == _logging.WARNING
    assert os.environ[log.LEVEL_ENV] == 'WARNING'

  def test_verbose_is_log_verbose_shorthand(self):
    import logging as _logging
    import os

    from bro.base import log

    parser = Parser()
    parser.parse_args(['--verbose'])
    assert _logging.getLogger('bro').level == log.VERBOSE
    assert os.environ[log.LEVEL_ENV] == 'VERBOSE'

  def test_unknown_log_level_rejected(self, capsys):
    parser = Parser()
    with pytest.raises(SystemExit):
      parser.parse_args(['--log', 'chatty'])
    assert 'invalid choice' in capsys.readouterr().err

  def test_log_and_verbose_are_mutually_exclusive(self, capsys):
    parser = Parser()
    with pytest.raises(SystemExit):
      parser.parse_args(['--log', 'info', '--verbose'])
    assert 'mutually exclusive' in capsys.readouterr().err

  def test_log_joined_form_and_verbose_are_mutually_exclusive(self, capsys):
    parser = Parser()
    with pytest.raises(SystemExit):
      parser.parse_args(['--verbose', '--log=info'])
    assert 'mutually exclusive' in capsys.readouterr().err

  def test_explicit_log_wins_over_verbose_env(self, monkeypatch):
    import logging as _logging

    monkeypatch.setenv('VERBOSE', '1')
    parser = Parser()
    parser.parse_args(['--allow-env', '--log', 'info'])
    assert _logging.getLogger('bro').level == _logging.INFO


class TestCommandSignature:
  def test_repo_globals_are_not_the_commands_arguments(self):
    signature = command_signature(('bro', 'list'))
    assert signature.arguments == ()
    assert signature.description == 'list registered bros'

  def test_reading_a_signature_leaves_the_running_command_recorded(self):
    Parser().parse(['/opt/tools/rewind'])
    command_signature(('bro', 'list'))

    assert current_cli_name() == 'rewind'

  def test_positional_and_flag_are_described(self):
    positional = {a.name: a for a in command_signature(('bro', 'show')).arguments}['name']
    assert positional.required is True
    assert positional.kind == 'value'
    assert positional.option is None
    flag = {a.name: a for a in command_signature(('rewind', 'search')).arguments}['ignore_case']
    assert flag.kind == 'flag'
    assert flag.option == '--ignore-case'
    assert flag.required is False

  def test_choices_types_and_variadic_positionals_carry(self):
    arguments = {a.name: a for a in command_signature(('rewind', 'search')).arguments}
    assert arguments['color'].choices == ('auto', 'always', 'never')
    assert arguments['after_context'].value_type == 'integer'
    assert arguments['after_context'].option == '--after-context'  # the long form, not -A
    assert arguments['trails'].kind == 'list'
    # `nargs='*'`, whose argparse `required` flag reads differently per CPython patch release
    assert arguments['trails'].required is False

  def test_a_dispatching_command_names_its_subcommands(self):
    with pytest.raises(ValueError, match='dispatches subcommands'):
      command_signature(('rewind',))

  def test_a_subcommand_without_a_handler_is_refused(self):
    # `bro run` is routed by main before the parser sees it, so its real
    # arguments are declared in the launcher, not here
    with pytest.raises(ValueError, match='registers no handler'):
      command_signature(('bro', 'run'))

  def test_unknown_subcommand_lists_the_available_ones(self):
    with pytest.raises(ValueError, match='available: run, chat, list, show'):
      command_signature(('bro', 'nope'))

  def test_a_command_taking_no_subcommand_says_so(self):
    with pytest.raises(ValueError, match='takes no subcommand'):
      command_signature(('bro', 'list', 'extra'))

  def test_uninstalled_program_raises(self):
    with pytest.raises(ValueError, match='no installed command'):
      command_signature(('definitely-not-installed',))

  def test_capture_leaves_the_parser_untouched(self):
    command_signature(('bro', 'list'))
    assert Parser(description='d').parse(['prog']) == {}


@pytest.mark.parametrize('with_destination', [False, True])
def test_subcommand_exclusive_groups_are_checked(with_destination):
  parser = Parser()
  commands = parser.add_subparsers(dest='command') if with_destination else parser.add_subparsers()
  child = commands.add_parser('inspect')
  child.add_argument('--recipe')
  child.add_argument('--fast', action='store_true')
  child.add_exclusive_groups(['recipe'], ['fast'])
  assert parser.parse_args(['inspect', '--fast']).fast
  with pytest.raises(SystemExit):
    parser.parse_args(['inspect', '--recipe', 'named', '--fast'])
