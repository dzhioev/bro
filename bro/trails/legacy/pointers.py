"""Resolve positions carried by legacy summon pointers."""

from typing import Any

from bro.trails.model import InvalidRequest
from bro.trails.projectors import Projector, empty_fold
from bro.trails.transition_file import PendingPointer


def pending_pointer(pointer: dict[str, Any]) -> PendingPointer | None:
  fields = pointer.keys() - {'trail_id'}
  if fields == {'index'}:
    raise InvalidRequest('summoned_by requires a step_id for its index')
  if any(type(pointer[field]) is not int or not 0 <= pointer[field] < 2**63 for field in fields):
    raise InvalidRequest(
      'summoned_by step_id and index must be non-negative signed 64-bit integers'
    )
  if 'index' not in fields:
    return None
  return {'step': pointer['step_id'], 'index': pointer['index']}


def summon_call(projector: Projector, record: str, pointer: PendingPointer) -> str | None:
  step = pointer['step']
  _, entry = projector.fold(empty_fold(), step, record)
  for message in projector.messages(step, record, entry):
    if message['type'] == 'tool_call' and message['source']['index'] == pointer['index']:
      return message.get('call_id') or None
  return None
