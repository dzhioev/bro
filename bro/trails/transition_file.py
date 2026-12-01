"""The transition document shared by conversion and cutover."""

import json
from typing import Literal, TypedDict, cast

from bro.trails.model import InvalidRequest, canonical_json_bytes, is_sha256, is_trail_id


class PendingPointer(TypedDict):
  step: int
  index: int


class TransitionFile(TypedDict):
  starts: dict[str, str]
  pointers: dict[str, PendingPointer]


class TransitionState(TypedDict):
  frozen: bool
  serving: Literal['legacy', 'postgres']
  final: bool


class Completion(TransitionState):
  pointers_resolved: int
  pointers_dropped: int
  pointers_pending: int
  versions_declared: int
  versions_pending: int


def _validate(document: object) -> TransitionFile:
  if not isinstance(document, dict) or document.keys() != {'starts', 'pointers'}:
    raise InvalidRequest('transition file must contain starts and pointers')
  starts, pointers = document['starts'], document['pointers']
  if not isinstance(starts, dict) or any(
    not is_trail_id(trail_id) or not is_sha256(digest) for trail_id, digest in starts.items()
  ):
    raise InvalidRequest('transition starts must map trail ids to lowercase sha256 digests')
  if not isinstance(pointers, dict) or any(
    not is_trail_id(trail_id)
    or not isinstance(pointer, dict)
    or pointer.keys() != {'step', 'index'}
    or any(type(value) is not int or not 0 <= value < 2**63 for value in pointer.values())
    for trail_id, pointer in pointers.items()
  ):
    raise InvalidRequest(
      'transition pointers must map trail ids to non-negative step and index integers'
    )
  return cast(TransitionFile, document)


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
  result = dict(pairs)
  if len(result) != len(pairs):
    raise InvalidRequest('duplicate key in transition file')
  return result


def decode(raw: bytes) -> TransitionFile:
  try:
    document = json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
  except InvalidRequest:
    raise
  except (ValueError, RecursionError) as error:
    raise InvalidRequest('invalid transition file json') from error
  return _validate(document)


def encode(document: TransitionFile) -> bytes:
  return canonical_json_bytes(_validate(document))
