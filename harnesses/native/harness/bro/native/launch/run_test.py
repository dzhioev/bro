import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from bro.llm.resolved import ResolvedRecipe
from bro.native.echo_declaration import Recipe as EchoRecipe
from bro.native.launch.run import run_main


@pytest.fixture
def in_process_run(monkeypatch):
  bro = MagicMock(name='bro')
  bro.name = 'dev'
  runner = MagicMock(name='runner')
  runner.run = AsyncMock(return_value='done')
  recipe = ResolvedRecipe(EchoRecipe(model='echo'), 'test')
  monkeypatch.setattr('bro.native.launch.run.launch_recipe', lambda name, args: recipe)
  monkeypatch.setattr('bro.registry.create_bro', lambda name: bro)
  monkeypatch.setattr(
    'bro.native.launch.run.Runner', lambda declared, recipe, activity_file, run_log: runner
  )
  monkeypatch.setattr('bro.native.launch.run._ask_observer', lambda name: MagicMock())
  monkeypatch.setattr('bro.launch.broxy.session_broxy', contextlib.nullcontext)
  return runner


def test_runs_in_the_calling_process(in_process_run):
  assert run_main(['bro', 'dev', 'hello'], program=['bro', 'run']) is None
  in_process_run.run.assert_awaited_once()
  assert in_process_run.run.call_args.args == ('hello',)
  assert in_process_run.run.call_args.kwargs['surface'] == 'ask'
  assert in_process_run.run.call_args.kwargs['hold'] == 'unattended'


def test_a_malformed_resolved_recipe_is_refused(monkeypatch, caplog):
  monkeypatch.setattr(
    'bro.native.launch.run.Runner', lambda *args, **kwargs: pytest.fail('started')
  )
  argv = ['bro', 'dev', 'hello', '--resolved-recipe', '{"type":']
  assert run_main(argv, program=['bro', 'run']) == 1
  assert 'invalid --resolved-recipe recipe' in caplog.text


@pytest.mark.parametrize(
  'flag',
  ['--summon', '--grant', '--revoke', '--into', '--no-trails', '--timeout', '--detach'],
)
def test_runtime_flags_are_not_accepted(flag):
  with pytest.raises(SystemExit):
    run_main(['bro', 'dev', 'hello', flag], program=['bro', 'run'])


@pytest.mark.parametrize('surface', ['run', 'chat'])
@pytest.mark.parametrize('recipe', [None, ':echo', '::high', '+fast'])
def test_native_surfaces_refuse_an_absent_or_incomplete_recipe(
  surface, recipe, register_test_bros, monkeypatch, caplog
):
  from bro.base import host_config
  from bro.bro import BaseBro
  from bro.native.launch.call import chat_main

  class RecipeLess(BaseBro):
    name = 'recipe-less'

  register_test_bros(RecipeLess)
  monkeypatch.setattr(
    'bro.native.launch.run.Runner', lambda *args, **kwargs: pytest.fail('started runner')
  )
  monkeypatch.setattr(
    'bro.native.launch.call.Runner', lambda *args, **kwargs: pytest.fail('started runner')
  )
  arguments = ['bro', 'recipe-less', 'hello'] + ([] if recipe is None else ['--llm', recipe])
  main = run_main if surface == 'run' else chat_main
  assert main(arguments, program=['bro', surface]) == 1
  if recipe is None:
    assert 'recipe-less has no recipe for harness bro' in caplog.text
    assert str(host_config.HOST_CONFIG_FILE) in caplog.text
  else:
    assert 'recipe' in caplog.text


def test_resolved_and_explicit_recipes_are_exclusive(capsys):
  with pytest.raises(SystemExit):
    run_main(
      ['bro', 'dev', 'read', '--resolved-recipe', '{}', '--llm', 'openai:gpt-6.1-sol'],
      program=['bro', 'run'],
    )

  assert 'arguments --resolved-recipe and --llm are mutually exclusive' in capsys.readouterr().err


def test_bro_run_uses_the_live_installation_stack(monkeypatch, tmp_path, home_settings_file):
  import json

  from bro.base import host_config
  from bro.llm.providers import bind_recipe
  from bro.native.launch.run import launch_recipe

  home_settings_file.write_text('[llm]\nbro = "openai:gpt-5.6-terra"\n')
  text = 'openai:gpt-6.1-sol,reasoning_effort=high,compact_threshold=12345'
  path = tmp_path / 'host.json'
  path.write_text(json.dumps({'homes': {'test-home': {'bros': {'dev': {'llm': {'bro': text}}}}}}))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', path)
  recipe = launch_recipe('dev', {'llm': None, 'resolved_recipe': None})
  assert recipe.recipe == bind_recipe(text)
  assert launch_recipe('eyebro', {'llm': None, 'resolved_recipe': None}).recipe == bind_recipe(
    'openai:gpt-5.6-terra'
  )


@pytest.mark.parametrize('flag', ['--at', '--resume-notice'])
def test_one_shot_fork_options_require_fork(in_process_run, caplog, flag):
  assert run_main(['bro', 'dev', 'hello', flag, '1'], program=['bro', 'run']) == 1
  assert 'requires --fork' in caplog.text
  in_process_run.run.assert_not_awaited()


@pytest.mark.credential_gate
def test_fork_checks_credentials_before_opening_the_new_log(tmp_path, monkeypatch, capsys):
  from bro.base import credentials
  from bro.native.run_log_test_helper import conversation_log
  from bro.openai.declaration import Recipe as OpenAIRecipe

  monkeypatch.setattr(credentials, 'available', lambda name: False)
  origin = conversation_log(tmp_path / 'origin.jsonl', recipe=OpenAIRecipe(model='gpt-6.1-sol'))
  origin.step('user_input', 'earlier')
  destination = tmp_path / 'destination.jsonl'
  argv = ['bro', 'bro', 'next', '--fork', str(origin.path), '--run-log', str(destination)]
  assert run_main(argv, program=['bro', 'run']) == 1
  assert 'bro cannot start: missing credentials: openai' in capsys.readouterr().err
  assert not destination.exists()


def test_fork_reports_a_destination_it_cannot_open_without_replacing_it(tmp_path, capsys):
  from bro.native.run_log_test_helper import conversation_log

  origin = conversation_log(tmp_path / 'origin.jsonl')
  origin.step('user_input', 'earlier')
  destination = tmp_path / 'destination.jsonl'
  destination.write_text('keep this file')

  argv = ['bro', 'bro', 'next', '--fork', str(origin.path), '--run-log', str(destination)]
  assert run_main(argv, program=['bro', 'run']) == 1
  assert capsys.readouterr().err.count(str(destination)) == 1
  assert destination.read_text() == 'keep this file'


def test_fork_does_not_handle_an_exchange_error_as_a_setup_refusal(tmp_path, monkeypatch):
  from bro.native.run_log_test_helper import conversation_log

  def fail_exchange(self, request):
    raise ValueError('exchange failed')

  origin = conversation_log(tmp_path / 'origin.jsonl')
  origin.step('user_input', 'earlier')
  monkeypatch.setattr('bro.native.echo.Echo._respond', fail_exchange)
  with pytest.raises(ValueError, match='exchange failed'):
    run_main(['bro', 'bro', 'next', '--fork', str(origin.path)], program=['bro', 'run'])
