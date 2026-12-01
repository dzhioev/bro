"""Translations between legacy recording requests and stored declarations."""

from typing import Any, NoReturn

from bro.base import log
from bro.trails.legacy.model import StartRequest as LegacyStart
from bro.trails.model import InvalidRequest, Run, StartRequest, validate_start

_RECORD_VERSIONS = {'bro': 2, 'claude': 1}
_UPDATE_REQUIRED = 'this recorder is no longer supported; update the installation'


def log_recorder(event: str, trail_id: object, location: object) -> None:
  location = location if isinstance(location, dict) else {}
  log.info(
    'trails /v1 recorder %s trail_id=%r host=%r workspace=%r',
    event,
    trail_id,
    location.get('host'),
    location.get('workspace'),
  )


def refuse_recorder(trail_id: object, location: object) -> NoReturn:
  log_recorder('update-required', trail_id, location)
  raise InvalidRequest(_UPDATE_REQUIRED)


def requires_update(payload: dict[str, Any]) -> bool:
  body = payload.get('body')
  return (
    payload.get('id') is None
    or 'lineage' in payload
    or (isinstance(body, dict) and isinstance(body.get('records'), list) and bool(body['records']))
  )


def named_start(payload: dict[str, Any]) -> tuple[LegacyStart, str]:
  hold = payload.get('hold')
  if hold is not None and not isinstance(hold, str):
    raise InvalidRequest('hold must be text')
  start = LegacyStart.from_wire(payload)
  if 'subject' in payload:
    raise InvalidRequest('subject is not a recorder start field')
  if start.body != {'records': []}:
    raise InvalidRequest('recorder start body must contain only an empty records list')
  if start.harness not in _RECORD_VERSIONS:
    raise InvalidRequest(f'unsupported recorder harness {start.harness!r}')
  allowed = {'llm', 'ride_command', 'harness_version'}
  if start.harness == 'claude':
    allowed.add('segment')
  if unknown := start.native.keys() - allowed:
    raise InvalidRequest(f'unknown recorder native fields: {sorted(unknown)}')
  digest = start.start_sha256
  assert digest is not None
  return start, digest


def declaration(start: LegacyStart) -> StartRequest:
  assert start.id is not None
  native = start.native
  run = Run(
    harness=start.harness,
    version=start.version,
    interactive=start.interactive,
    surface=start.surface,
  )
  if start.bro is not None:
    run['bro'] = start.bro
  if start.hold is not None:
    run['hold'] = start.hold
  if start.location is not None:
    run['location'] = start.location
  if start.git is not None:
    run['git'] = start.git
  if 'llm' in native:
    run['recipe'] = native['llm']
  if 'ride_command' in native:
    run['launch'] = native['ride_command']
  if 'harness_version' in native and native['harness_version'] != 'unknown':
    run['harness_version'] = native['harness_version']
  record_id = start.id if start.harness == 'bro' else native.get('segment')
  if not isinstance(record_id, str) or not record_id:
    raise InvalidRequest('claude recorder start requires a segment')
  request = StartRequest(
    id=start.id,
    record={
      'format': start.harness,
      'version': _RECORD_VERSIONS[start.harness],
      'id': record_id,
    },
    run=run,
  )
  if (edge := start.forked_from) is not None:
    if edge.keys() != {'trail_id', 'step_id', 'kind'}:
      raise InvalidRequest('forked_from must carry trail_id, step_id and kind')
    request['forked_from'] = {
      'trail_id': edge['trail_id'],
      'step': edge['step_id'],
      'kind': edge['kind'],
    }
  if start.summoned_by is not None:
    request['summoned_by'] = {'trail_id': start.summoned_by['trail_id']}
  return validate_start(request)


def unwrap(harness: str, records: list[Any]) -> list[str]:
  if harness == 'claude' and all(isinstance(record, str) for record in records):
    return records
  if harness == 'bro' and all(
    isinstance(record, dict)
    and record.keys() == {'run_log', 'body'}
    and type(record['run_log']) is int
    and record['run_log'] == 1
    and isinstance(record['body'], str)
    for record in records
  ):
    return [record['body'] for record in records]
  raise InvalidRequest(f'invalid /v1 record shape for {harness!r}')
