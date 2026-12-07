import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from harbor.models.job.result import JobResult, JobStats
from harbor.models.trajectories import Trajectory
from harbor.utils.trajectory_validator import TrajectoryValidator

from bro.base.lulid import lulid
from bro.benchmark.trajectory import (
  convert_job_trajectories,
  convert_trial_trajectory,
  trajectory_from_store,
)
from bro.benchmark.trial_store_test_helper import keep_earlier_index, record_trial
from bro.llm import providers
from bro.trails.local import LocalStore
from bro.trails.store import local_root

IDENTITY = f'sha256:{"1" * 64}'
MODEL = 'gpt-5.6-terra'
PRICE_TABLES = {'openai': providers.price_table('openai')}
RECIPE = {'type': 'openai', 'model': MODEL}


def _llm_call(*output: dict, usage: dict | None = None, model: str = MODEL) -> dict:
  return {
    'kind': 'llm_call',
    'wire': 'responses',
    'body': {
      'request': {'model': model, 'input': []},
      'response': {
        'id': str(uuid4()),
        'model': model,
        'output': list(output),
        'usage': usage or {'input_tokens': 2, 'output_tokens': 1},
      },
    },
  }


def _tool_call(call_id: str, name: str = 'repo__read') -> dict:
  return {
    'type': 'function_call',
    'call_id': call_id,
    'name': name,
    'arguments': json.dumps({'path': 'README.md'}),
  }


def _assistant(text: str) -> dict:
  return {'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}


def _record_trial(store: LocalStore) -> tuple[str, str]:
  call_id = 'call-1'
  trail_id = record_trial(
    store,
    [
      {'kind': 'user_input', 'body': 'Read the project.'},
      _llm_call(
        _tool_call(call_id),
        usage={
          'input_tokens': 10,
          'input_tokens_details': {'cached_tokens': 3, 'cache_write_tokens': 2},
          'output_tokens': 4,
        },
      ),
      {
        'kind': 'tool_result',
        'body': {'title': 'Bro'},
        'tool_name': 'repo__read',
        'call_id': call_id,
        'is_error': False,
      },
      _llm_call(
        {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'I read it.'}]},
        _assistant('Done.'),
      ),
    ],
    recipe=RECIPE,
  )
  return trail_id, call_id


def _trial_store(agent_directory, monkeypatch) -> LocalStore:
  """the store a trial's bro records into, resolved the way a live run does:
  harbor hands the run the trial's `agent/` directory as its data home."""
  agent_directory.mkdir(parents=True, exist_ok=True)
  monkeypatch.setenv('XDG_DATA_HOME', str(agent_directory))
  return LocalStore(local_root())


def test_kept_claude_trial_bills_one_response_across_several_agent_steps(tmp_path, monkeypatch):
  agent_directory = tmp_path / 'agent'
  store = _trial_store(agent_directory, monkeypatch)
  trail_id = lulid()
  model = 'claude-haiku-4-5-20251001'
  store.start_trail(
    {
      'id': trail_id,
      'record': {'format': 'claude', 'version': 1, 'id': trail_id},
      'run': {
        'harness': 'claude',
        'bro': 'dev',
        'version': 'test',
        'hold': 'unattended',
        'recipe': {'type': 'anthropic', 'model': model},
        'interactive': False,
        'surface': 'ride',
      },
    }
  )
  counts = {'input_tokens': 10, 'output_tokens': 3, 'service_tier': 'standard'}
  store.append_records(
    trail_id,
    0,
    [
      json.dumps({'type': 'user', 'message': {'content': 'Explain.'}}),
      *[
        json.dumps(
          {
            'type': 'assistant',
            'message': {
              'id': 'shared-response',
              'model': model,
              'content': [block],
              'usage': counts,
            },
          }
        )
        for block in [
          {'type': 'thinking', 'thinking': 'Reason.'},
          {'type': 'text', 'text': 'Explanation.'},
        ]
      ],
    ],
  )
  store.end_trail(trail_id, 'ok')
  trail_directory = local_root() / 'trails' / trail_id
  keep_earlier_index(trail_directory)
  index_file = trail_directory / 'index.json'
  previous = index_file.read_bytes()
  rates = providers.price_table('anthropic')

  path = convert_trial_trajectory(
    agent_directory, agent_version=IDENTITY, price_tables={'anthropic': rates}
  )

  converted = Trajectory.model_validate_json(path.read_text())
  user, first, last = converted.steps
  assert user.source == 'user'
  assert first.source == last.source == 'agent'
  assert first.metrics is not None and first.metrics.completion_tokens == counts['output_tokens']
  assert first.llm_call_count == 1
  assert first.metrics.extra is not None and first.metrics.extra['pricing']['usage'] == counts
  assert last.message == 'Explanation.'
  assert last.metrics is None and last.llm_call_count is None
  price = providers.price('anthropic', model, counts, None, rates)
  assert price is not None and converted.final_metrics is not None
  assert converted.final_metrics.total_cost_usd == pytest.approx(float(price))
  assert index_file.read_bytes() == previous
  assert not (trail_directory / 'fold.json').exists()


def test_a_recorded_trail_round_trips_through_harbors_validator(tmp_path, monkeypatch):
  agent_directory = tmp_path / 'agent'
  store = _trial_store(agent_directory, monkeypatch)
  trail_id, call_id = _record_trial(store)

  destination = convert_trial_trajectory(
    agent_directory, agent_version=IDENTITY, price_tables=PRICE_TABLES
  )

  validator = TrajectoryValidator()
  assert validator.validate(destination), validator.get_errors()
  converted = Trajectory.model_validate_json(destination.read_text())
  assert converted.schema_version == 'ATIF-v1.7'
  assert converted.session_id == trail_id
  assert converted.agent.name == 'bro:dev'
  assert converted.agent.version == IDENTITY
  assert converted.agent.model_name == MODEL
  assert [step.source for step in converted.steps] == ['system', 'user', 'agent', 'agent']
  tool_step = converted.steps[2]
  assert tool_step.message == ''
  assert tool_step.tool_calls is not None
  assert tool_step.tool_calls[0].tool_call_id == call_id
  assert tool_step.observation is not None
  assert tool_step.observation.results[0].source_call_id == call_id
  assert tool_step.observation.results[0].content == '{"title": "Bro"}'
  assert tool_step.metrics is not None
  assert tool_step.metrics.prompt_tokens == 10
  assert tool_step.metrics.cached_tokens == 3
  assert tool_step.metrics.completion_tokens == 4
  assert tool_step.metrics.cost_usd == pytest.approx(0.0000636)
  assert tool_step.metrics.extra == {
    'usage': {'input': 5, 'cache_write': 2, 'cache_read': 3, 'output': 4},
    'pricing': {
      'provider': 'openai',
      'model': MODEL,
      'usage': {
        'input_tokens': 10,
        'input_tokens_details': {'cached_tokens': 3, 'cache_write_tokens': 2},
        'output_tokens': 4,
      },
      'service_tier': None,
    },
  }
  assert converted.steps[3].reasoning_content == 'I read it.'
  assert converted.steps[3].message == 'Done.'
  assert converted.final_metrics is not None
  assert converted.final_metrics.total_cost_usd == pytest.approx(0.0000796)


def test_summoned_trails_link_to_the_named_call(tmp_path, monkeypatch):
  agent_directory = tmp_path / 'agent'
  store = _trial_store(agent_directory, monkeypatch)
  call_id = 'summon-call'
  other_call = 'other-call'
  parent = record_trial(
    store,
    [
      {'kind': 'user_input', 'body': 'Delegate.'},
      _llm_call(
        {
          'type': 'reasoning',
          'summary': [
            {'type': 'summary_text', 'text': 'First.'},
            {'type': 'summary_text', 'text': 'Second.'},
          ],
        },
        _tool_call(other_call),
        _tool_call(call_id, 'bro__summon'),
      ),
      {'kind': 'tool_result', 'body': 'read answer', 'call_id': other_call},
      {'kind': 'tool_result', 'body': 'child answer', 'call_id': call_id},
    ],
    recipe=RECIPE,
  )
  child = record_trial(
    store,
    [{'kind': 'user_input', 'body': 'Do it.'}, _llm_call(_assistant('Done.'))],
    recipe=RECIPE,
    summoned_by={'trail_id': parent, 'step': 2, 'call_id': call_id},
  )

  destination = convert_trial_trajectory(
    agent_directory, agent_version=IDENTITY, price_tables=PRICE_TABLES
  )

  validator = TrajectoryValidator()
  assert validator.validate(destination), validator.get_errors()
  converted = Trajectory.model_validate_json(destination.read_text())
  assert converted.subagent_trajectories is not None
  assert [item.trajectory_id for item in converted.subagent_trajectories] == [child]
  step = converted.steps[2]
  assert step.reasoning_content == 'First.\n\nSecond.'
  assert step.observation is not None
  other, summon = step.observation.results
  assert other.source_call_id == other_call
  assert other.subagent_trajectory_ref is None
  assert summon.source_call_id == call_id
  assert summon.subagent_trajectory_ref is not None
  assert [ref.trajectory_id for ref in summon.subagent_trajectory_ref] == [child]
  assert converted.final_metrics is not None
  assert converted.final_metrics.total_cost_usd == pytest.approx(0.000032)
  assert converted.subagent_trajectories[0].final_metrics is not None
  assert converted.subagent_trajectories[0].final_metrics.total_cost_usd == pytest.approx(0.000016)


def test_a_reused_call_id_links_only_to_the_named_occurrence(tmp_path):
  store = LocalStore(tmp_path / 'store')
  call_id = 'wire-call-0'
  parent = record_trial(
    store,
    [
      _llm_call(_tool_call(call_id)),
      {'kind': 'tool_result', 'body': 'read answer', 'call_id': call_id},
      _llm_call(_tool_call(call_id, 'bro__summon')),
      {'kind': 'tool_result', 'body': 'accepted summon', 'call_id': call_id},
    ],
    recipe=RECIPE,
  )
  child = record_trial(
    store,
    [],
    recipe=RECIPE,
    summoned_by={'trail_id': parent, 'step': 3, 'call_id': call_id},
  )

  converted = trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)

  _, first, second = converted.steps
  assert first.observation is not None
  assert second.observation is not None
  [first_result] = first.observation.results
  [second_result] = second.observation.results
  assert first_result.content == 'read answer'
  assert first_result.subagent_trajectory_ref is None
  assert second_result.content == 'accepted summon'
  assert second_result.subagent_trajectory_ref is not None
  assert [ref.trajectory_id for ref in second_result.subagent_trajectory_ref] == [child]


def test_a_tool_result_with_two_outstanding_occurrences_is_ambiguous(tmp_path):
  store = LocalStore(tmp_path / 'store')
  call_id = 'wire-call-0'
  record_trial(
    store,
    [
      _llm_call(_tool_call(call_id)),
      _llm_call(_tool_call(call_id, 'bro__summon')),
      {'kind': 'tool_result', 'body': 'ambiguous answer', 'call_id': call_id},
    ],
    recipe=RECIPE,
  )

  with pytest.raises(ValueError, match=f'multiple pending tool calls have id {call_id}'):
    trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)


def test_a_summons_call_id_must_appear_at_its_recorded_step(tmp_path):
  store = LocalStore(tmp_path / 'store')
  call_id = 'summon-call'
  parent = record_trial(
    store,
    [
      _llm_call(_tool_call(call_id, 'bro__summon')),
      {'kind': 'tool_result', 'body': 'child answer', 'call_id': call_id},
    ],
    recipe=RECIPE,
  )
  record_trial(
    store,
    [],
    recipe=RECIPE,
    summoned_by={'trail_id': parent, 'step': 0, 'call_id': call_id},
  )

  with pytest.raises(ValueError, match=f'missing tool call {parent}:0:{call_id}'):
    trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)


def test_a_summon_without_a_step_attaches_at_the_trajectory_root(tmp_path):
  store = LocalStore(tmp_path / 'ride')
  parent = record_trial(
    store, [{'kind': 'user_input', 'body': 'Delegate outside a tool call.'}], recipe=RECIPE
  )
  child = record_trial(
    store,
    [{'kind': 'user_input', 'body': 'Do it.'}, _llm_call(_assistant('Done.'))],
    recipe=RECIPE,
    summoned_by={'trail_id': parent},
  )

  converted = trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)

  assert converted.subagent_trajectories is not None
  assert [item.trajectory_id for item in converted.subagent_trajectories] == [child]
  assert all(
    result.subagent_trajectory_ref is None
    for step in converted.steps
    if step.observation is not None
    for result in step.observation.results
  )


def test_an_unpriced_model_keeps_atif_costs_optional_but_fails_a_cost_report(tmp_path):
  store = LocalStore(tmp_path / 'ride')
  record_trial(
    store,
    [
      {'kind': 'user_input', 'body': 'Do it.'},
      _llm_call(_assistant('Done.'), model='unpriced-model'),
    ],
    recipe={**RECIPE, 'model': 'unpriced-model'},
  )

  converted = trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)

  assert converted.steps[2].metrics is not None
  assert converted.steps[2].metrics.cost_usd is None
  assert converted.final_metrics is None


def test_the_model_comes_from_the_trails_calls_not_the_launch_recipe(tmp_path):
  store = LocalStore(tmp_path / 'ride')
  record_trial(
    store,
    [
      {'kind': 'user_input', 'body': 'Do it.'},
      _llm_call(_assistant('Thinking.'), model='gpt-6.1-sol'),
      _llm_call(_assistant('Still.')),
      _llm_call(_assistant('Done.')),
    ],
    recipe={'type': 'openai'},
  )

  converted = trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)

  assert converted.agent.model_name == MODEL
  assert [step.model_name for step in converted.steps[2:]] == ['gpt-6.1-sol', None, None]


def test_multiple_root_trails_are_rejected(tmp_path):
  store = LocalStore(tmp_path / 'ride')
  record_trial(store, [], recipe=RECIPE)
  record_trial(store, [], recipe=RECIPE)

  with pytest.raises(ValueError, match='exactly one root trail, found 2'):
    trajectory_from_store(store, agent_version=IDENTITY, price_tables=PRICE_TABLES)


def test_the_job_walker_converts_every_trial_holding_a_trail(tmp_path, monkeypatch):
  job_directory = tmp_path / 'job'
  job_directory.mkdir()
  now = datetime.now(UTC)
  result = JobResult(
    id=uuid4(),
    started_at=now,
    finished_at=now,
    n_total_trials=2,
    stats=JobStats(n_completed_trials=2, n_errored_trials=1),
  )
  (job_directory / 'result.json').write_text(result.model_dump_json())
  recorded_trial = job_directory / 'errored-with-trail'
  recorded_trial.mkdir()
  (recorded_trial / 'result.json').write_text('{}')
  _record_trial(_trial_store(recorded_trial / 'agent', monkeypatch))
  no_trail = job_directory / 'failed-before-agent'
  no_trail.mkdir()
  (no_trail / 'result.json').write_text('{}')
  empty_store = job_directory / 'died-before-starting'
  empty_store.mkdir()
  (empty_store / 'result.json').write_text('{}')
  _trial_store(empty_store / 'agent', monkeypatch)

  destinations = convert_job_trajectories(
    job_directory, agent_version=IDENTITY, price_tables=PRICE_TABLES
  )

  assert destinations == [recorded_trial / 'agent' / 'trajectory.json']
  validator = TrajectoryValidator()
  assert validator.validate(destinations[0]), validator.get_errors()
  assert not (no_trail / 'agent' / 'trajectory.json').exists()
  assert not (empty_store / 'agent' / 'trajectory.json').exists()
