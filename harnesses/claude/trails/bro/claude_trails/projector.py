"""Projection of version 1 Claude Code transcript records."""

from collections.abc import Iterable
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
  if kind == 'attachment':
    return [_attachment_message(step, timestamp, line)]
  return raw_message(step, record, timestamp)


def _owner(header: Declared) -> str | None:
  workspace = header['run'].get('location', {}).get('workspace')
  return workspace if isinstance(workspace, str) else None


def _system_text(system: Any) -> str:
  if isinstance(system, str):
    return system
  if not isinstance(system, list) or not all(
    isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str)
    for block in system
  ):
    raise ValueError('request shape system must be text or text blocks')
  # the model reads the blocks back to back, with no separator between them
  return ''.join(block['text'] for block in system)


def _request_shape(records: Iterable[str]) -> dict | None:
  """The `api-request-shape` the latest `api-request` names, holding what that request
  sent; it omits a system prompt or tool list the request did not send."""
  shape_hash: str | None = None
  for record in records:
    line = parse_record(record) or {}
    kind = line.get('type')
    if shape_hash is None:
      if kind == 'api-request':
        shape_hash = line.get('shapeHash')
        if not isinstance(shape_hash, str) or not shape_hash:
          raise ValueError('api-request names no shape hash')
    elif kind == 'api-request-shape' and line.get('shapeHash') == shape_hash:
      shape = line.get('shape')
      if not isinstance(shape, dict):
        raise ValueError(f'request shape {shape_hash} is not an object')
      return shape
  if shape_hash is not None:
    raise ValueError(f'no earlier record holds request shape {shape_hash}')
  return None


def _system_prompt(records: Iterable[str]) -> str | None:
  shape = _request_shape(records)
  return None if shape is None else _system_text(shape.get('system', ''))


def _tools(records: Iterable[str]) -> list | None:
  shape = _request_shape(records)
  if shape is None:
    return None
  tools = shape.get('tools', [])
  if not isinstance(tools, list):
    raise ValueError('request shape tools must be a list')
  return tools


CLAUDE_PROJECTOR = Projector(
  format='claude',
  fold_revision=2,
  messages_revision=1,
  versions=frozenset({1}),
  fold=_fold,
  messages=_messages,
  message_types=frozenset(
    {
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
