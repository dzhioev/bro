"""Projection of version 2 native run log records."""

from collections.abc import Iterable
from typing import Any, cast

from bro.trails.model import Declared, Fold, RowEntry, is_sha256
from bro.trails.projectors import (
  MESSAGE_TYPES,
  Message,
  MessageType,
  Projector,
  StoredTools,
  add_usage,
  call_from_response,
  count_kind,
  message,
  parse_record,
  raw_message,
  response_messages,
  serializable_messages,
)

_TEXT_KINDS = frozenset({'system_prompt', 'user_input', 'notification'})
_STEP_KINDS = _TEXT_KINDS | {'llm_call', 'tool_result', 'error'}


def _parse(record: str) -> dict[str, Any] | None:
  line = parse_record(record)
  if line is None:
    return None
  kind = line.get('kind')
  if (
    not isinstance(kind, str)
    or kind not in _STEP_KINDS
    or not isinstance(line.get('at'), str)
    or 'body' not in line
  ):
    return None
  body = line['body']
  if kind in _TEXT_KINDS and not isinstance(body, str):
    return None
  if kind == 'llm_call':
    wire = line.get('wire')
    if (
      not isinstance(wire, str)
      or not wire
      or not isinstance(body, dict)
      or not isinstance(body.get('response'), dict)
    ):
      return None
  return line


def _fold(index: Fold, step: int, record: str) -> tuple[Fold, RowEntry]:
  line = _parse(record)
  if line is None:
    return index, {'ts': None, 'kind': None}
  kind = line['kind']
  entry: RowEntry = {'ts': line['at'], 'kind': kind}
  if kind == 'llm_call':
    response = line['body']['response']
    call = call_from_response(response)
    if isinstance(response.get('usage'), dict):
      updated = add_usage(index, call['model'], call['usage'])
      if updated is None:
        return index, {'ts': None, 'kind': None}
      index = updated
    entry['call'] = call
  return count_kind(index, kind, turn=kind == 'user_input'), entry


@serializable_messages
def _messages(step: int, record: str) -> list[Message]:
  line = _parse(record)
  if line is None:
    return raw_message(step, record)
  kind, timestamp = line['kind'], line['at']
  if kind == 'llm_call':
    stopped = line.get('stopped')
    return response_messages(
      step,
      record,
      timestamp,
      line['wire'],
      line['body']['response'],
      stopped=stopped if isinstance(stopped, str) else None,
    )
  fields = {
    key: line[key] for key in ('tool_name', 'arguments', 'call_id', 'is_error') if key in line
  }
  return [message(step, timestamp, cast(MessageType, kind), content=line['body'], **fields)]


def _owner(header: Declared) -> str | None:
  return header['run'].get('bro')


def _latest(records: Iterable[str], kind: str) -> dict[str, Any] | None:
  for record in records:
    line = parse_record(record)
    if line is not None and line.get('kind') == kind:
      return line
  return None


def _system_prompt(records: Iterable[str]) -> str | None:
  line = _latest(records, 'system_prompt')
  if line is None:
    return None
  body = line.get('body')
  if not isinstance(body, str):
    raise ValueError('system_prompt body must be text')
  return body


def _tools(records: Iterable[str]) -> StoredTools | None:
  line = _latest(records, 'llm_call')
  if line is None:
    return None
  digest = line.get('tools_sha256')
  if not is_sha256(digest):
    raise ValueError('llm_call names no tool list digest')
  return StoredTools(digest)


BRO_PROJECTOR = Projector(
  format='bro',
  fold_revision=3,
  messages_revision=1,
  versions=frozenset({2}),
  fold=_fold,
  messages=_messages,
  message_types=MESSAGE_TYPES,
  owner=_owner,
  system_prompt=_system_prompt,
  tools=_tools,
)
