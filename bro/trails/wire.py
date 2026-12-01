"""Shared HTTP representations for the trails store."""

from typing import Any, TypedDict

from bro.trails.model import (
  AppendConflict,
  InvalidRequest,
  NoProjector,
  PermissionDenied,
  ToolNotFound,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  TransientUnavailable,
)

GZIP_THRESHOLD = 1024
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})


class ErrorReply(TypedDict):
  status: int
  body: dict[str, Any]


def error_reply(error: Exception) -> ErrorReply | None:
  body: dict[str, Any] = {'error': str(error)}
  match error:
    case InvalidRequest():
      status = 400
    case PermissionDenied():
      status = 403
    case TrailNotFound(trail_id=trail_id):
      status = 404
      body['missing_trail'] = trail_id
    case ToolNotFound(digest=digest):
      status = 404
      body['missing_tool'] = digest
    case AppendConflict(expected=expected, extent=extent):
      status = 409
      body.update(expected=expected, extent=extent)
    case TrailCollision(trail_id=trail_id):
      status = 409
      body['collision'] = trail_id
    case TrailHasForks(trail_id=trail_id, forks=forks):
      status = 409
      body.update(trail_id=trail_id, forks=forks)
    case NoProjector(format=record_format, version=version):
      status = 501
      body.update(format=record_format, version=version)
    case TransientUnavailable():
      status = 503
    case _:
      return None
  return {'status': status, 'body': body}


def response_error(status: int, body: object, description: str) -> Exception | None:
  match status, body:
    case 404, {'missing_trail': str(trail_id)}:
      return TrailNotFound(trail_id)
    case 404, {'missing_tool': str(digest)}:
      return ToolNotFound(digest)
    case 409, {'expected': int(expected), 'extent': int(extent)}:
      return AppendConflict(expected, extent)
    case 409, {'collision': str(trail_id)}:
      return TrailCollision(trail_id)
    case 409, {'trail_id': str(trail_id), 'forks': list(forks)}:
      if all(isinstance(fork, str) for fork in forks):
        return TrailHasForks(trail_id, forks)
    case 501, {'format': str(record_format), 'version': int(version)}:
      return NoProjector(record_format, version)
  if status == 400:
    return InvalidRequest(description)
  if status in (401, 403):
    return PermissionDenied(description)
  if status >= 500 and status != 501:
    return TransientUnavailable(description)
  return None
