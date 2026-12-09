"""Shared HTTP representations for the trails store."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, TypedDict
from urllib.parse import urlsplit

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
  canonical_json_bytes,
)

APPEND_MAX_RECORDS = 100
APPEND_MAX_BYTES = 8 * 1024 * 1024
GZIP_THRESHOLD = 1024
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})


@dataclass(frozen=True)
class ServiceAddress:
  scheme: str
  host: str
  port: int | None
  path: str


def parse_service_base_url(base_url: str) -> ServiceAddress:
  if not isinstance(base_url, str) or not base_url:
    raise InvalidRequest('trails service base_url must be non-empty text')
  try:
    parsed = urlsplit(base_url)
    port = parsed.port
  except ValueError:
    raise InvalidRequest('invalid trails service base_url') from None
  host = parsed.hostname
  if (
    host is None
    or parsed.username is not None
    or '?' in base_url
    or '#' in base_url
    or any(character.isspace() or ord(character) < 32 for character in base_url)
    or not (parsed.scheme == 'https' or parsed.scheme == 'http' and host in LOOPBACK_HOSTS)
  ):
    raise InvalidRequest(
      'trails service base_url requires https or loopback http without user info, query or fragment'
    )
  return ServiceAddress(parsed.scheme, host, port, parsed.path)


type ToolAttachment = tuple[str, list]


@dataclass
class AppendBatch:
  records: list[str] = field(default_factory=list)
  tools: dict[str, list] = field(default_factory=dict)


def append_batches(
  items: Iterable[tuple[str, ToolAttachment | None]], offset: int
) -> Iterator[AppendBatch]:
  """Fit append bodies to the wire budget, sending an oversized item on its own."""

  def envelope_size(offset: int) -> int:
    return len(canonical_json_bytes({'offset': offset, 'records': []}))

  batch = AppendBatch()
  size = envelope_size(offset)
  for record, tool in items:
    record_size = len(canonical_json_bytes(record))
    tool_size = 0 if tool is None else len(canonical_json_bytes(dict([tool]))) - 2
    extra = record_size + bool(batch.records)
    if tool is not None and tool[0] not in batch.tools:
      extra += tool_size + (1 if batch.tools else len(',"tools":{}'))
    if batch.records and (
      len(batch.records) >= APPEND_MAX_RECORDS or size + extra > APPEND_MAX_BYTES
    ):
      yield batch
      offset += len(batch.records)
      batch = AppendBatch()
      size = envelope_size(offset)
      extra = record_size + (tool_size + len(',"tools":{}') if tool is not None else 0)
    batch.records.append(record)
    if tool is not None:
      batch.tools[tool[0]] = tool[1]
    size += extra
  if batch.records:
    yield batch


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
