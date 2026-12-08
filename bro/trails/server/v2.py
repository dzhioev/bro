"""HTTP routes for the trails store."""

from __future__ import annotations

import asyncio
import gzip
import json
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any, cast

from aiohttp import web

from bro.base import log
from bro.trails import importing, transition_file, wire
from bro.trails.model import (
  InvalidRequest,
  TransientUnavailable,
  json_bytes,
  validate_exported_header,
  validate_start,
)
from bro.trails.projectors import MessageType
from bro.trails.server import workers
from bro.trails.server.auth import Permission, requires
from bro.trails.server.transition import TransitionStore
from bro.trails.store import TrailsStore, message_types, require_trail_id

_HEARTBEAT_INTERVAL = 5.0
_COMPRESSION_CHUNK_BYTES = 64 * 1024
_STORE = web.AppKey('v2_store', TrailsStore)
TRANSITION_KEY = web.AppKey('v2_transition', TransitionStore)
_TRANSITION_WORKER = web.AppKey('transition_worker', ThreadPoolExecutor)


def mount(
  app: web.Application, store: TrailsStore, *, transition: TransitionStore | None = None
) -> None:
  app[_STORE] = store
  app.middlewares.append(_invalid_requests)
  app.router.add_post('/v2/trails', _start)
  app.router.add_post('/v2/list', _list)
  app.router.add_post('/v2/search', _search)
  app.router.add_get('/v2/index', _index_report)
  app.router.add_get('/v2/trails/{trail_id}', _header)
  app.router.add_post('/v2/trails/{trail_id}/rows', _append)
  app.router.add_get('/v2/trails/{trail_id}/rows', _rows)
  app.router.add_get('/v2/trails/{trail_id}/rows/{step}', _row)
  app.router.add_get('/v2/trails/{trail_id}/messages', _messages)
  app.router.add_post('/v2/trails/{trail_id}/end', _end)
  app.router.add_post('/v2/trails/{trail_id}/keepalive', _keepalive)
  app.router.add_get('/v2/tools/{digest}', _tool)
  app.router.add_post('/v2/admin/trails/{trail_id}/import', _begin_import)
  app.router.add_post('/v2/admin/trails/{trail_id}/import/rows', _import_rows)
  app.router.add_post('/v2/admin/trails/{trail_id}/import/seal', _seal_import)
  app.router.add_delete('/v2/admin/trails/{trail_id}', _delete)
  app.router.add_post('/v2/admin/trails/{trail_id}/rebuild', _reindex)
  app.router.add_post('/v2/admin/check', _check)

  if transition is not None:
    app[TRANSITION_KEY] = transition
    app[_TRANSITION_WORKER] = ThreadPoolExecutor(1, thread_name_prefix='trails-transition')
    app.on_cleanup.append(_close_transition_worker)
    app.router.add_get('/v2/admin/transition', _transition)
    app.router.add_post('/v2/admin/freeze', _freeze)
    app.router.add_post('/v2/admin/unfreeze', _unfreeze)
    app.router.add_post('/v2/admin/cutover', _cutover)
    app.router.add_post('/v2/admin/cutover/undo', _undo_cutover)
    app.router.add_post('/v2/admin/reset', _reset)
    app.router.add_post('/v2/admin/complete', _complete)


async def _close_transition_worker(app: web.Application) -> None:
  await asyncio.to_thread(app[_TRANSITION_WORKER].shutdown)


async def close_store(app: web.Application) -> None:
  await asyncio.to_thread(app[_STORE].close)


@web.middleware
async def _invalid_requests(request: web.Request, handler):
  if not request.path.startswith('/v2/'):
    return await handler(request)
  try:
    return await handler(request)
  except InvalidRequest as error:
    return await _json_response(request, {'error': str(error)}, status=400)
  except web.HTTPRequestEntityTooLarge as error:
    return await _json_response(request, {'error': error.text}, status=413)


def _trail_id(request: web.Request) -> str:
  trail_id = request.match_info['trail_id']
  require_trail_id(trail_id)
  return trail_id


def _integer(value: str | None, name: str) -> int | None:
  if value is None:
    return None
  try:
    return int(value)
  except ValueError as error:
    raise InvalidRequest(f'{name} must be an integer') from error


def _window(request: web.Request) -> dict[str, int | None]:
  return {name: _integer(request.query.get(name), name) for name in ('after', 'limit')}


async def _payload(
  request: web.Request,
  *,
  required: frozenset[str] = frozenset(),
  optional: frozenset[str] = frozenset(),
  allow_empty: bool = False,
) -> dict[str, Any]:
  raw = await request.read()
  if allow_empty and not raw:
    return {}
  try:
    body = json.loads(raw)
  except (ValueError, UnicodeError) as error:
    raise InvalidRequest('invalid json') from error
  if not isinstance(body, dict):
    raise InvalidRequest('body must be an object')
  if missing := required - body.keys():
    raise InvalidRequest(f'missing fields: {sorted(missing)}')
  if unknown := body.keys() - required - optional:
    raise InvalidRequest(f'unknown fields: {sorted(unknown)}')
  return body


def _accepts_gzip(request: web.Request) -> bool:
  qualities: dict[str, float] = {}
  for header in request.headers.getall('Accept-Encoding', []):
    for coding in header.split(','):
      name, _, weight = coding.lower().partition(';')
      quality = 1.0
      if weight:
        key, _, value = weight.strip().partition('=')
        if key != 'q':
          continue
        try:
          quality = float(value)
        except ValueError:
          continue
      qualities[name.strip()] = quality
  return 0 < qualities.get('gzip', qualities.get('*', 0.0)) <= 1


def _compresses(request: web.Request, size: int) -> bool:
  return size > wire.GZIP_THRESHOLD and _accepts_gzip(request)


async def _json_response(
  request: web.Request, result: object, *, status: int = 200
) -> web.Response:
  body = await asyncio.to_thread(json_bytes, result)
  return await _encoded_response(request, body, status=status)


async def _encoded_response(
  request: web.Request, body: bytes, *, status: int = 200
) -> web.Response:
  headers = {'Vary': 'Accept-Encoding'}
  if _compresses(request, len(body)):
    body = await asyncio.to_thread(gzip.compress, body)
    headers['Content-Encoding'] = 'gzip'
  return web.Response(status=status, body=body, content_type='application/json', headers=headers)


async def _answer[Result](
  request: web.Request,
  operation: Callable[[], Result],
  *,
  status: Callable[[Result], int] | None = None,
  search: bool = False,
) -> web.Response:
  try:
    dispatch = workers.dispatch_search if search else workers.dispatch
    result = await dispatch(request.app, operation)
  except Exception as error:
    reply = wire.error_reply(error)
    if reply is None:
      raise
    return await _json_response(request, reply['body'], status=reply['status'])
  if result is None:
    return web.Response(status=204)
  return await _json_response(request, result, status=200 if status is None else status(result))


def _closing(operation: Callable[[], object]) -> bytes:
  try:
    return json_bytes({'result': operation()})
  except Exception as error:
    return _closing_error(error)


def _closing_error(error: Exception) -> bytes:
  reply = wire.error_reply(error)
  if reply is None:
    log.exception('trails operation failed')
    reply = {'status': 500, 'body': {'error': 'internal server error'}}
  return json_bytes({'error': reply})


async def _long_answer(
  request: web.Request,
  operation: Callable[[], object],
  *,
  executor: ThreadPoolExecutor | None = None,
) -> web.StreamResponse:
  async def close_operation() -> bytes:
    if executor is not None:
      return await asyncio.get_running_loop().run_in_executor(executor, _closing, operation)
    try:
      return await workers.dispatch(request.app, _closing, operation)
    except TransientUnavailable as error:
      return _closing_error(error)

  accepts_gzip = _accepts_gzip(request)
  headers = {'Vary': 'Accept-Encoding'}
  async with asyncio.TaskGroup() as tasks:
    closing = tasks.create_task(close_operation())
    ready = await _ready(closing)
    if ready and not (accepts_gzip and len(closing.result()) > wire.GZIP_THRESHOLD):
      return web.Response(body=closing.result(), content_type='application/json', headers=headers)

    response = web.StreamResponse(headers=headers)
    response.content_type = 'application/json'
    compressor = None
    heartbeat = b'\n'
    if accepts_gzip:
      # The first heartbeat decides the compression threshold before headers are sent.
      heartbeat *= wire.GZIP_THRESHOLD + 1
      compressor = zlib.compressobj(wbits=31)
      response.headers['Content-Encoding'] = 'gzip'
    try:
      await response.prepare(request)
      while not ready:
        await response.write(heartbeat if compressor is None else _deflate(compressor, heartbeat))
        ready = await _ready(closing)
        heartbeat = b'\n'
      body = closing.result()
      if compressor is None:
        await response.write_eof(body)
      else:
        await _write_compressed(response, compressor, body)
    except ConnectionError:
      # A disconnected caller cannot cancel a synchronous store operation.
      await closing
    return response


async def _ready(task: asyncio.Task[bytes]) -> bool:
  done, _ = await asyncio.wait({task}, timeout=_HEARTBEAT_INTERVAL)
  return bool(done)


def _deflate(compressor: zlib._Compress, body: bytes | memoryview) -> bytes:
  return compressor.compress(body) + compressor.flush(zlib.Z_SYNC_FLUSH)


async def _write_compressed(
  response: web.StreamResponse, compressor: zlib._Compress, body: bytes
) -> None:
  # Keep bytes flowing without queuing behind store calls in the executor.
  view = memoryview(body)
  for start in range(0, len(view), _COMPRESSION_CHUNK_BYTES):
    await response.write(_deflate(compressor, view[start : start + _COMPRESSION_CHUNK_BYTES]))
    await asyncio.sleep(0)
  await response.write_eof(compressor.flush())


@requires(Permission.WRITE)
async def _start(request: web.Request) -> web.Response:
  try:
    payload = validate_start(await request.json())
  except (ValueError, UnicodeError) as error:
    raise InvalidRequest(str(error)) from error
  return await _answer(
    request,
    partial(request.app[_STORE].start_trail, payload),
    status=lambda result: 201 if result['created'] else 200,
  )


@requires(Permission.READ)
async def _list(request: web.Request) -> web.Response:
  body = await _payload(
    request,
    optional=frozenset(
      {'harness', 'bro', 'provider', 'model', 'forked_from', 'start', 'end', 'cursor', 'limit'}
    ),
  )
  for name, value in body.items():
    if name != 'limit' and value is not None and not isinstance(value, str):
      raise InvalidRequest(f'{name} must be a string')
  return await _answer(request, partial(request.app[_STORE].list_trails, **body))


@requires(Permission.READ)
async def _search(request: web.Request) -> web.Response:
  body = await _payload(
    request, required=frozenset({'query'}), optional=frozenset({'cursor', 'limit'})
  )
  return await _answer(request, partial(request.app[_STORE].search, **body), search=True)


@requires(Permission.READ)
async def _index_report(request: web.Request) -> web.Response:
  return await _answer(request, request.app[_STORE].index_report)


@requires(Permission.READ)
async def _header(request: web.Request) -> web.Response:
  return await _answer(request, partial(request.app[_STORE].get_trail, _trail_id(request)))


async def _append_answer(request: web.Request, append: Callable[..., object]) -> web.Response:
  payload = await _payload(
    request, required=frozenset({'offset', 'records'}), optional=frozenset({'tools'})
  )
  if 'tools' in payload and not isinstance(payload['tools'], dict):
    raise InvalidRequest('tools must be an object')
  return await _answer(request, partial(append, _trail_id(request), **payload))


@requires(Permission.WRITE)
async def _append(request: web.Request) -> web.Response:
  return await _append_answer(request, request.app[_STORE].append_records)


@requires(Permission.READ)
async def _rows(request: web.Request) -> web.Response:
  return await _answer(
    request, partial(request.app[_STORE].get_rows, _trail_id(request), **_window(request))
  )


@requires(Permission.READ)
async def _row(request: web.Request) -> web.Response:
  step = _integer(request.match_info['step'], 'step')
  assert step is not None
  return await _answer(request, partial(request.app[_STORE].get_row, _trail_id(request), step))


@requires(Permission.READ)
async def _messages(request: web.Request) -> web.Response:
  types = message_types(cast(list[MessageType], request.query.getall('type', [])) or None)
  return await _answer(
    request,
    partial(request.app[_STORE].get_messages, _trail_id(request), types=types, **_window(request)),
  )


@requires(Permission.WRITE)
async def _end(request: web.Request) -> web.Response:
  payload = await _payload(request, required=frozenset({'reason'}), optional=frozenset({'detail'}))
  return await _answer(
    request, partial(request.app[_STORE].end_trail, _trail_id(request), **payload)
  )


@requires(Permission.WRITE)
async def _keepalive(request: web.Request) -> web.Response:
  await _payload(request, allow_empty=True)
  return await _answer(request, partial(request.app[_STORE].keepalive, _trail_id(request)))


@requires(Permission.READ)
async def _tool(request: web.Request) -> web.Response:
  return await _answer(request, partial(request.app[_STORE].get_tool, request.match_info['digest']))


@requires(Permission.ADMIN)
async def _begin_import(request: web.Request) -> web.StreamResponse:
  payload = await _payload(request, required=frozenset({'header'}), optional=frozenset({'replace'}))
  replace = payload.get('replace', False)
  if not isinstance(replace, bool):
    raise InvalidRequest('replace must be a boolean')
  header = validate_exported_header(payload['header'])
  if _trail_id(request) != header['id']:
    raise InvalidRequest('path trail id does not match import header')
  importing.import_parent(header)
  return await _long_answer(
    request, partial(request.app[_STORE].begin_import, header, replace=replace)
  )


@requires(Permission.ADMIN)
async def _import_rows(request: web.Request) -> web.Response:
  return await _append_answer(request, request.app[_STORE].import_rows)


@requires(Permission.ADMIN)
async def _seal_import(request: web.Request) -> web.StreamResponse:
  payload = await _payload(request, required=frozenset({'digest'}))
  importing.require_digest(payload['digest'])
  return await _long_answer(
    request, partial(request.app[_STORE].seal_import, _trail_id(request), payload['digest'])
  )


@requires(Permission.ADMIN)
async def _delete(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(request, partial(request.app[_STORE].delete_trail, _trail_id(request)))


@requires(Permission.ADMIN)
async def _reindex(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(request, partial(request.app[_STORE].reindex, _trail_id(request)))


@requires(Permission.ADMIN)
async def _check(request: web.Request) -> web.StreamResponse:
  payload = await _payload(request, optional=frozenset({'trail_id'}), allow_empty=True)
  if 'trail_id' in payload:
    require_trail_id(payload['trail_id'])
  return await _long_answer(request, partial(request.app[_STORE].check, **payload))


@requires(Permission.ADMIN)
async def _transition(request: web.Request) -> web.StreamResponse:
  return await _long_answer(request, request.app[TRANSITION_KEY].transition)


@requires(Permission.ADMIN)
async def _freeze(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(
    request, request.app[TRANSITION_KEY].freeze, executor=request.app[_TRANSITION_WORKER]
  )


@requires(Permission.ADMIN)
async def _unfreeze(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(
    request, request.app[TRANSITION_KEY].unfreeze, executor=request.app[_TRANSITION_WORKER]
  )


@requires(Permission.ADMIN)
async def _cutover(request: web.Request) -> web.StreamResponse:
  document = transition_file.decode(await request.read())
  return await _long_answer(
    request,
    partial(request.app[TRANSITION_KEY].cutover, document),
    executor=request.app[_TRANSITION_WORKER],
  )


@requires(Permission.ADMIN)
async def _undo_cutover(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(
    request, request.app[TRANSITION_KEY].undo_cutover, executor=request.app[_TRANSITION_WORKER]
  )


@requires(Permission.ADMIN)
async def _reset(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(
    request, request.app[TRANSITION_KEY].reset, executor=request.app[_TRANSITION_WORKER]
  )


@requires(Permission.ADMIN)
async def _complete(request: web.Request) -> web.StreamResponse:
  await _payload(request, allow_empty=True)
  return await _long_answer(request, request.app[TRANSITION_KEY].complete)
