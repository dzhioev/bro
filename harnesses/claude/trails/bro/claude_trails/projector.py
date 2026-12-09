"""Projection of version 1 Claude Code transcript records."""

import re
from collections.abc import Callable, Iterable
from typing import Any

from bro.trails.model import Declared, Fold, RowEntry
from bro.trails.projectors import (
  Message,
  Projector,
  add_usage,
  call_from_response,
  count_kind,
  message,
  parse_record,
  raw_message,
  response_messages,
  serializable_messages,
)

_TASK_NOTIFICATION = 'task-notification'
# Claude Code writes `api-request` records from this release on; their shapes hold the prompt
# that release's `prompt_snapshot` attachments repeat.
_REQUEST_RECORDS_SINCE = (2, 1, 322)
_DYNAMIC_BOUNDARY = '__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__'
_RELEASE = re.compile(r'(\d+)\.(\d+)\.(\d+)')


def _parse(record: str) -> dict[str, Any] | None:
  line = parse_record(record)
  if line is None or not isinstance(line.get('type'), str):
    return None
  at = line.get('timestamp')
  if at is not None and not isinstance(at, str):
    return None
  kind = line['type']
  if kind in ('user', 'assistant'):
    if not isinstance(line.get('message'), dict):
      return None
  if kind == 'attachment':
    attachment = line.get('attachment')
    if not isinstance(attachment, dict) or not isinstance(attachment.get('type'), str):
      return None
  if kind == 'ai-title' and 'aiTitle' in line and not isinstance(line['aiTitle'], str):
    return None
  return line


def _tool_results_only(content: Any) -> bool:
  return isinstance(content, list) and all(
    isinstance(block, dict) and block.get('type') == 'tool_result' for block in content
  )


def _fold(index: Fold, step: int, record: str) -> tuple[Fold, RowEntry]:
  line = _parse(record)
  if line is None:
    return index, {'ts': None, 'kind': None}
  kind = line['type']
  entry: RowEntry = {'ts': line.get('timestamp'), 'kind': kind}
  turn = (
    kind == 'user'
    and line.get('isMeta') is not True
    and not _tool_results_only(line['message'].get('content'))
  )
  if kind == 'assistant' and line.get('isApiErrorMessage') is not True:
    response = line['message']
    usage = response.get('usage')
    model = response.get('model')
    message_id = response.get('id')
    if isinstance(usage, dict) and model != '<synthetic>':
      last_billed = index.get('state', {}).get('last_billed')
      if not isinstance(message_id, str) or message_id != last_billed:
        call = call_from_response(response)
        updated = add_usage(index, call['model'], call['usage'])
        if updated is None:
          return index, {'ts': None, 'kind': None}
        index = updated
        entry['call'] = call
        if isinstance(message_id, str):
          index = {**index, 'state': {'last_billed': message_id}}
  if kind == 'ai-title' and 'subject' not in index and line.get('aiTitle'):
    index = {**index, 'subject': line['aiTitle']}
  return count_kind(index, kind, turn=turn), entry


def _assistant_messages(step: int, timestamp: str | None, record: str, line: dict) -> list[Message]:
  response = line['message']
  if line.get('isApiErrorMessage') is True:
    return [message(step, timestamp, 'error', content=response.get('content'))]
  if not isinstance(response.get('usage'), dict) or response.get('model') == '<synthetic>':
    return raw_message(step, record, timestamp)
  return response_messages(step, record, timestamp, 'messages', response)


def _origin_kind(value: Any) -> str | None:
  kind = value.get('kind') if isinstance(value, dict) else None
  return kind if isinstance(kind, str) else None


def _user_messages(step: int, timestamp: str | None, line: dict) -> list[Message]:
  content = line['message'].get('content')
  if _tool_results_only(content):
    return [
      message(
        step,
        timestamp,
        'tool_result',
        index,
        call_id=block.get('tool_use_id'),
        content=block.get('content'),
        is_error=block.get('is_error', False),
      )
      for index, block in enumerate(content)
    ]
  if _origin_kind(line.get('origin')) == _TASK_NOTIFICATION:
    return [message(step, timestamp, 'notification', content=content, event=_TASK_NOTIFICATION)]
  return [
    message(
      step,
      timestamp,
      'user_input',
      content=content,
      isMeta=line.get('isMeta', False),
      isSidechain=line.get('isSidechain', False),
      interrupted='interruptedMessageId' in line,
    )
  ]


def _attachment_message(step: int, timestamp: str | None, line: dict) -> Message:
  attachment = line['attachment']
  kind = attachment['type']
  if kind != 'queued_command':
    payload = {key: value for key, value in attachment.items() if key != 'type'}
    return message(step, timestamp, 'notification', content=payload, event=kind)
  origin = _origin_kind(attachment.get('origin'))
  if origin == _TASK_NOTIFICATION or (
    origin is None and attachment.get('commandMode') == _TASK_NOTIFICATION
  ):
    return message(
      step, timestamp, 'notification', content=attachment.get('prompt'), event=_TASK_NOTIFICATION
    )
  return message(
    step,
    timestamp,
    'user_input',
    content=attachment.get('prompt'),
    isMeta=attachment.get('isMeta') is True,
    isSidechain=line.get('isSidechain', False),
    interrupted=False,
  )


def _release(line: dict) -> tuple[int, ...] | None:
  version = line.get('version')
  match = _RELEASE.fullmatch(version) if isinstance(version, str) else None
  return None if match is None else tuple(int(part) for part in match.groups())


def _prompt_snapshot(line: dict) -> dict | None:
  attachment = line.get('attachment') if line.get('type') == 'attachment' else None
  if not isinstance(attachment, dict) or attachment.get('type') != 'prompt_snapshot':
    return None
  return attachment


def _repeated_by_requests(line: dict) -> bool | None:
  """Whether request records repeat this record's prompt, or None when it names no release."""
  release = _release(line)
  return None if release is None else release >= _REQUEST_RECORDS_SINCE


def _system_text(system: Any) -> str | None:
  if isinstance(system, str):
    return system
  if not isinstance(system, list) or not all(
    isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)
    for block in system
  ):
    return None
  # the model reads the blocks back to back, with no separator between them
  return ''.join(block['text'] for block in system)


def _snapshot_text(snapshot: dict) -> str | None:
  segments, prefix = snapshot.get('systemPrompt'), snapshot.get('cliPrefix', '')
  if (
    not isinstance(segments, list)
    or not all(isinstance(segment, str) for segment in segments)
    or not isinstance(prefix, str)
  ):
    return None
  # a request sends the prefix, the segments before the boundary and those after it as three
  # system blocks, each block's segments a blank line apart
  groups: list[list[str]] = [[]]
  for segment in segments:
    if segment == _DYNAMIC_BOUNDARY:
      groups.append([])
    else:
      groups[-1].append(segment)
  return prefix + ''.join('\n\n'.join(group) for group in groups)


def _system_prompt_message(
  step: int, timestamp: str | None, record: str, text: str | None
) -> list[Message]:
  if text is None:
    return raw_message(step, record, timestamp)
  return [message(step, timestamp, 'system_prompt', content=text)]


@serializable_messages
def _messages(step: int, record: str) -> list[Message]:
  line = _parse(record)
  if line is None:
    return raw_message(step, record)
  kind, timestamp = line['type'], line.get('timestamp')
  if kind == 'assistant':
    return _assistant_messages(step, timestamp, record, line)
  if kind == 'user':
    return _user_messages(step, timestamp, line)
  if kind == 'api-request-shape':
    shape = line.get('shape')
    text = _system_text(shape.get('system', '')) if isinstance(shape, dict) else None
    return _system_prompt_message(step, timestamp, record, text)
  if kind == 'attachment' and line['attachment']['type'] == 'prompt_snapshot':
    sole = _repeated_by_requests(line) is False
    text = _snapshot_text(line['attachment']) if sole else None
    return _system_prompt_message(step, timestamp, record, text)
  if kind == 'attachment':
    return [_attachment_message(step, timestamp, line)]
  return raw_message(step, record, timestamp)


def _owner(header: Declared) -> str | None:
  workspace = header['run'].get('location', {}).get('workspace')
  return workspace if isinstance(workspace, str) else None


def _required[Value](value: Value | None, error: str) -> Value:
  if value is None:
    raise ValueError(error)
  return value


def _in_force[Value](
  records: Iterable[str],
  from_shape: Callable[[dict], Value],
  from_snapshot: Callable[[dict], Value | None],
) -> Value | None:
  """Read a value from the latest record that sets it: the `api-request-shape` the latest
  `api-request` names, or a prompt snapshot no request record repeats. A shape omits a
  system prompt or tool list its request did not send."""
  shape_hash: str | None = None
  for record in records:
    line = parse_record(record) or {}
    kind = line.get('type')
    if shape_hash is None:
      if kind == 'api-request':
        shape_hash = line.get('shapeHash')
        if not isinstance(shape_hash, str) or not shape_hash:
          raise ValueError('api-request names no shape hash')
        continue
      snapshot = _prompt_snapshot(line)
      if snapshot is None:
        continue
      repeated = _repeated_by_requests(line)
      if repeated is None:
        raise ValueError('prompt snapshot names no release')
      value = None if repeated else from_snapshot(snapshot)
      if value is not None:
        return value
    elif kind == 'api-request-shape' and line.get('shapeHash') == shape_hash:
      shape = line.get('shape')
      if not isinstance(shape, dict):
        raise ValueError(f'request shape {shape_hash} is not an object')
      return from_shape(shape)
  if shape_hash is not None:
    raise ValueError(f'no earlier record holds request shape {shape_hash}')
  return None


def _system_prompt(records: Iterable[str]) -> str | None:
  return _in_force(
    records,
    lambda shape: _required(
      _system_text(shape.get('system', '')), 'request shape system must be text or text blocks'
    ),
    lambda snapshot: _required(_snapshot_text(snapshot), 'prompt snapshot must hold text segments'),
  )


def _tool_list(tools: Any, source: str) -> list:
  if not isinstance(tools, list):
    raise ValueError(f'{source} tools must be a list')
  return tools


def _tools(records: Iterable[str]) -> list | None:
  return _in_force(
    records,
    lambda shape: _tool_list(shape.get('tools', []), 'request shape'),
    lambda snapshot: (
      None if 'tools' not in snapshot else _tool_list(snapshot['tools'], 'prompt snapshot')
    ),
  )


CLAUDE_PROJECTOR = Projector(
  format='claude',
  fold_revision=2,
  messages_revision=2,
  versions=frozenset({1}),
  fold=_fold,
  messages=_messages,
  message_types=frozenset(
    {
      'system_prompt',
      'user_input',
      'notification',
      'llm_call',
      'reasoning',
      'assistant',
      'tool_call',
      'tool_result',
      'error',
      'harness_event',
    }
  ),
  owner=_owner,
  system_prompt=_system_prompt,
  tools=_tools,
)
