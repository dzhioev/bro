"""Convert benchmark trails into Harbor's ATIF trajectory model."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from harbor.models.job.result import JobResult
from harbor.models.trajectories import (
  Agent,
  FinalMetrics,
  Metrics,
  Observation,
  ObservationResult,
  Step,
  SubagentTrajectoryRef,
  ToolCall,
  Trajectory,
)

from bro.bench.trial import AGENT_STORE_DIRECTORY
from bro.benchmark.harbor_agent import reported_agent_name
from bro.benchmark.trial_store import (
  open_store,
  recorded_a_trail,
  trail_provider,
)
from bro.llm import providers
from bro.llm.usage import from_wire_counts
from bro.trails import reading
from bro.trails.model import CreditedCall, Header
from bro.trails.projectors import Message
from bro.trails.store import TrailsStore

TRAJECTORY_FILENAME = 'trajectory.json'


@dataclass
class _ConvertedSteps:
  steps: list[Step]
  observations_by_call: dict[tuple[int, str], ObservationResult | None]
  cost_usd: Decimal | None
  # the model most calls ran, which a step running another one names itself
  model: str | None


@dataclass
class _BuiltTrajectory:
  trajectory: Trajectory
  cost_usd: Decimal | None


def _required_string(value: Any, field: str) -> str:
  if not isinstance(value, str) or len(value) == 0:
    raise ValueError(f'{field} must be a non-empty string')
  return value


def _content(value: Any) -> str | None:
  if value is None or isinstance(value, str):
    return value
  return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _metrics(
  provider: str,
  call: CreditedCall,
  price_tables: Mapping[str, Any],
) -> tuple[Metrics, Decimal | None]:
  model, raw, service_tier = call['model'], call['usage'], call.get('service_tier')
  counts = from_wire_counts(providers.declaration(provider).Recipe.WIRE, raw)
  table = price_tables.get(provider)
  cost = None if table is None else providers.price(provider, model, raw, service_tier, table)
  return (
    Metrics(
      prompt_tokens=counts['input'] + counts['cache_write'] + counts['cache_read'],
      completion_tokens=counts['output'],
      cached_tokens=counts['cache_read'],
      cost_usd=None if cost is None else float(cost),
      extra={
        'usage': counts,
        'pricing': {
          'provider': provider,
          'model': model,
          'usage': raw,
          'service_tier': service_tier,
        },
      },
    ),
    cost,
  )


def _standalone_step(step_id: int, message: Message) -> Step:
  message_type = message.get('type')
  timestamp = message.get('ts')
  if timestamp is not None and not isinstance(timestamp, str):
    raise ValueError('projected message ts must be a string or null')
  if message_type == 'system_prompt':
    source = 'system'
    content = message.get('content')
  elif message_type == 'user_input':
    source = 'user'
    content = message.get('content')
  elif message_type == 'error':
    source = 'system'
    content = message.get('content')
  else:
    raise ValueError(f'unsupported standalone projected message type: {message_type!r}')
  rendered = _content(content)
  if rendered is None:
    raise ValueError(f'{message_type} content is required')
  return Step(step_id=step_id, timestamp=timestamp, source=source, message=rendered)


def _llm_call(messages: list[Message]) -> Message | None:
  llm_calls = [message for message in messages if message.get('type') == 'llm_call']
  if len(llm_calls) > 1:
    raise ValueError(
      f'an llm_call source group must hold exactly one llm_call, got {len(llm_calls)}'
    )
  return None if len(llm_calls) == 0 else llm_calls[0]


def _agent_step(
  step_id: int,
  provider: str,
  llm_call: Message,
  credited_call: CreditedCall | None,
  messages: list[Message],
  tool_results: Mapping[tuple[int, str], Message],
  price_tables: Mapping[str, Any],
  default_model: str | None,
) -> tuple[Step, dict[tuple[int, str], ObservationResult | None], Decimal | None]:
  assistant_messages = [message for message in messages if message.get('type') == 'assistant']
  reasoning_messages = [message for message in messages if message.get('type') == 'reasoning']
  tool_messages = [message for message in messages if message.get('type') == 'tool_call']
  supported = {'llm_call', 'assistant', 'reasoning', 'tool_call'}
  unsupported = {str(message.get('type')) for message in messages} - supported
  if len(unsupported) > 0:
    raise ValueError(f'unsupported llm_call projected message types: {sorted(unsupported)}')

  assistant_content = [
    _required_string(message.get('content'), 'assistant content') for message in assistant_messages
  ]
  reasoning_content = [
    _required_string(message.get('content'), 'reasoning content') for message in reasoning_messages
  ]
  calls: list[ToolCall] = []
  observations: list[ObservationResult] = []
  observations_by_call: dict[tuple[int, str], ObservationResult | None] = {}
  for message in tool_messages:
    call_id = _required_string(message.get('call_id'), 'tool_call call_id')
    key = (message['source']['step'], call_id)
    if key in observations_by_call:
      raise ValueError(f'multiple tool calls have id {call_id} at step {key[0]}')
    arguments = message.get('arguments')
    if not isinstance(arguments, dict):
      raise ValueError(f'tool_call {call_id} arguments must be an object')
    calls.append(
      ToolCall(
        tool_call_id=call_id,
        function_name=_required_string(message.get('tool_name'), 'tool_call tool_name'),
        arguments=arguments,
      )
    )
    result_message = tool_results.get(key)
    if result_message is None:
      observations_by_call[key] = None
      continue
    extra = {'is_error': True} if result_message.get('is_error') is True else None
    result = ObservationResult(
      source_call_id=call_id,
      content=_content(result_message.get('content')),
      extra=extra,
    )
    observations.append(result)
    observations_by_call[key] = result

  timestamp = llm_call.get('ts')
  if timestamp is not None and not isinstance(timestamp, str):
    raise ValueError('llm_call ts must be a string or null')
  model = _required_string(llm_call.get('model'), 'llm_call model')
  metrics, cost = (
    (None, Decimal(0)) if credited_call is None else _metrics(provider, credited_call, price_tables)
  )
  step = Step(
    step_id=step_id,
    timestamp=timestamp,
    source='agent',
    model_name=None if model == default_model else model,
    message='\n\n'.join(assistant_content),
    reasoning_content='\n\n'.join(reasoning_content) if len(reasoning_content) > 0 else None,
    tool_calls=calls or None,
    observation=Observation(results=observations) if len(observations) > 0 else None,
    metrics=metrics,
    llm_call_count=None if credited_call is None else 1,
  )
  return step, observations_by_call, cost


def _convert_steps(
  provider: str,
  messages: list[Message],
  calls: dict[int, CreditedCall],
  price_tables: Mapping[str, Any],
) -> _ConvertedSteps:
  groups: dict[int, list[Message]] = defaultdict(list)
  pending: dict[str, int] = {}
  tool_results: dict[tuple[int, str], Message] = {}
  for message in messages:
    source_step = message['source']['step']
    kind = message['type']
    if kind == 'tool_result':
      call_id = _required_string(message.get('call_id'), 'tool_result call_id')
      call_step = pending.pop(call_id, None)
      if call_step is None:
        raise ValueError(f'tool result at step {source_step} has no pending call {call_id}')
      tool_results[call_step, call_id] = message
    else:
      if kind == 'tool_call':
        call_id = _required_string(message.get('call_id'), 'tool_call call_id')
        if call_id in pending:
          raise ValueError(f'multiple pending tool calls have id {call_id} at step {source_step}')
        pending[call_id] = source_step
      groups[source_step].append(message)

  llm_calls = {raw_step_id: _llm_call(group) for raw_step_id, group in groups.items()}
  if unprojected := calls.keys() - {step for step, call in llm_calls.items() if call is not None}:
    raise ValueError(f'credited calls lack projected responses at steps {sorted(unprojected)}')
  models = Counter(call['model'] for _, call in sorted(calls.items()))
  default_model = models.most_common(1)[0][0] if len(models) > 0 else None
  steps: list[Step] = []
  observations_by_call: dict[tuple[int, str], ObservationResult | None] = {}
  total_cost: Decimal | None = Decimal(0)
  for raw_step_id in sorted(groups):
    group = groups[raw_step_id]
    llm_call = llm_calls[raw_step_id]
    if llm_call is not None:
      step, group_observations, cost = _agent_step(
        len(steps) + 1,
        provider,
        llm_call,
        calls.get(raw_step_id),
        group,
        tool_results,
        price_tables,
        default_model,
      )
      observations_by_call.update(group_observations)
      if cost is None:
        total_cost = None
      elif total_cost is not None:
        total_cost += cost
      steps.append(step)
      continue
    if len(group) != 1:
      raise ValueError(f'projected source step {raw_step_id} does not form one ATIF step')
    steps.append(_standalone_step(len(steps) + 1, group[0]))

  return _ConvertedSteps(steps, observations_by_call, total_cost, default_model)


def _build_trajectory(
  trail_id: str,
  headers: dict[str, Header],
  messages: dict[str, list[Message]],
  calls: dict[str, dict[int, CreditedCall]],
  children: dict[str, list[str]],
  agent_version: str,
  price_tables: Mapping[str, Any],
  visiting: set[str],
  visited: set[str],
) -> _BuiltTrajectory:
  if trail_id in visiting:
    raise ValueError(f'summoned trail cycle reaches {trail_id}')
  visiting.add(trail_id)
  header = headers[trail_id]
  converted = _convert_steps(
    trail_provider(header), messages[trail_id], calls[trail_id], price_tables
  )
  total_cost = converted.cost_usd
  subagents: list[Trajectory] = []
  for child_id in children.get(trail_id, []):
    pointer = headers[child_id].get('summoned_by')
    assert pointer is not None
    result: ObservationResult | None = None
    if 'call_id' in pointer:
      call_id = pointer['call_id']
      source = (pointer['step'], call_id)
      if source not in converted.observations_by_call:
        raise ValueError(
          f'summoned trail {child_id} points to missing tool call {trail_id}:{source[0]}:{call_id}'
        )
      result = converted.observations_by_call[source]
      if result is None:
        raise ValueError(f'summoned trail {child_id} has no tool result for call {call_id}')
    child = _build_trajectory(
      child_id,
      headers,
      messages,
      calls,
      children,
      agent_version,
      price_tables,
      visiting,
      visited,
    )
    if result is not None:
      result.subagent_trajectory_ref = [
        *(result.subagent_trajectory_ref or []),
        SubagentTrajectoryRef(trajectory_id=child_id, session_id=child_id),
      ]
    if child.cost_usd is None:
      total_cost = None
    elif total_cost is not None:
      total_cost += child.cost_usd
    subagents.append(child.trajectory)

  visiting.remove(trail_id)
  visited.add(trail_id)
  trajectory = Trajectory(
    schema_version='ATIF-v1.7',
    session_id=trail_id,
    trajectory_id=trail_id,
    agent=Agent(
      name=reported_agent_name(
        _required_string(header['run'].get('bro'), 'trail header run.bro'),
        header['run']['harness'],
      ),
      version=agent_version,
      model_name=converted.model,
    ),
    steps=converted.steps,
    final_metrics=(None if total_cost is None else FinalMetrics(total_cost_usd=float(total_cost))),
    subagent_trajectories=subagents or None,
  )
  return _BuiltTrajectory(trajectory, total_cost)


def trajectory_from_store(
  store: TrailsStore, *, agent_version: str, price_tables: Mapping[str, Any]
) -> Trajectory:
  headers: dict[str, Header] = {}
  calls: dict[str, dict[int, CreditedCall]] = {}
  for listed in store.iter_trails():
    trail_id = listed['id']
    with reading.credited_calls(store, trail_id) as (header, entries):
      headers[trail_id] = header
      calls[trail_id] = dict(entries)
  if not headers:
    raise ValueError('trails store holds no trails')
  roots = [trail_id for trail_id, header in headers.items() if 'summoned_by' not in header]
  if len(roots) != 1:
    raise ValueError(f'trails store must hold exactly one root trail, found {len(roots)}')

  children: dict[str, list[str]] = defaultdict(list)
  for trail_id, header in headers.items():
    pointer = header.get('summoned_by')
    if pointer is None:
      continue
    parent_id = pointer['trail_id']
    if parent_id not in headers:
      raise ValueError(f'summoned trail {trail_id} names missing parent {parent_id}')
    children[parent_id].append(trail_id)
  for child_ids in children.values():
    child_ids.sort()

  projected = {
    trail_id: reading.messages(store, header, extent=header['extent'])
    for trail_id, header in headers.items()
  }
  visited: set[str] = set()
  built_trajectory = _build_trajectory(
    roots[0],
    headers,
    projected,
    calls,
    children,
    agent_version,
    price_tables,
    set(),
    visited,
  )
  disconnected = set(headers) - visited
  if len(disconnected) > 0:
    raise ValueError(f'trails are disconnected from the root: {sorted(disconnected)}')
  return Trajectory.model_validate(
    built_trajectory.trajectory.model_dump(mode='json', exclude_none=True)
  )


def convert_trial_trajectory(
  agent_directory: Path, *, agent_version: str, price_tables: Mapping[str, Any]
) -> Path:
  store = open_store(agent_directory / AGENT_STORE_DIRECTORY)
  if store is None:
    raise ValueError(f'trial agent directory holds no trails store: {agent_directory}')
  with store:
    trajectory = trajectory_from_store(
      store, agent_version=agent_version, price_tables=price_tables
    )
  destination = agent_directory / TRAJECTORY_FILENAME
  destination.write_text(trajectory.model_dump_json(indent=2, exclude_none=True) + '\n')
  return destination


def convert_job_trajectories(
  job_directory: Path, *, agent_version: str, price_tables: Mapping[str, Any]
) -> list[Path]:
  result_path = job_directory / 'result.json'
  if not result_path.is_file():
    raise ValueError(f'job directory holds no result.json: {job_directory}')
  result = JobResult.model_validate_json(result_path.read_text())
  if result.finished_at is None:
    raise ValueError(f'job has not finished: {job_directory}')

  destinations: list[Path] = []
  for trial_directory in sorted(job_directory.iterdir()):
    if not trial_directory.is_dir() or not (trial_directory / 'result.json').is_file():
      continue
    agent_directory = trial_directory / 'agent'
    if not recorded_a_trail(agent_directory / AGENT_STORE_DIRECTORY):
      continue
    destinations.append(
      convert_trial_trajectory(
        agent_directory, agent_version=agent_version, price_tables=price_tables
      )
    )
  return destinations
