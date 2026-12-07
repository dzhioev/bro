#!/usr/bin/env python
"""aiohttp API for the universal trails registry."""

import asyncio
import contextlib
import functools
import json
import sys
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

import bro.base.args as base_args
from bro.base import credentials, log
from bro.trails.legacy.local import LocalStore as LegacyLocalStore
from bro.trails.legacy.model import (
  MESSAGE_TYPES,
  StartRequest,
  tool_not_found_body,
  trail_collision_body,
  trail_has_forks_body,
  trail_not_found_body,
  validate_end,
)
from bro.trails.legacy.store import (
  AppendConflict,
  ToolNotFound,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  TrailsStore,
  TransientUnavailable,
  build_store,
)
from bro.trails.model import (
  AppendConflict as AdaptedAppendConflict,
  InvalidRequest as AdaptedInvalidRequest,
  TrailCollision as AdaptedCollision,
  TrailNotFound as AdaptedNotFound,
  TransientUnavailable as TransitionUnavailable,
)
from bro.trails.server import v2, workers
from bro.trails.server.auth import (
  Permission,
  TokenTable,
  declared_permission,
  presented,
  requires,
  resolve_auth,
)
from bro.trails.server.dynamo import BodyTooLarge, DynamoStore
from bro.trails.server.entries import read_entries, resolve_entries
from bro.trails.server.postgres import PostgresStore
from bro.trails.server.transition import AdaptedWrite, LegacyGone, TransitionStore
from bro.trails.store import TrailsStore as TrailsStoreV2

__cli_name__ = 'trails-server'

DEFAULT_PORT = 8004
HEALTH_PATH = '/health'
SWEEP_INTERVAL_SECONDS = 600.0
CHECK_HEARTBEAT_INTERVAL_SECONDS = 5.0
MAX_REQUEST_BYTES = 64 * 1024 * 1024

STORE_KEY = web.AppKey('store', TrailsStore)
TOKENS_KEY = web.AppKey[Optional[TokenTable]]('tokens')
ADMIN_KEY = web.AppKey[Optional[DynamoStore]]('admin')


async def _legacy_write[Result](
  request: web.Request,
  operation: Callable[..., Result],
  *args: Any,
  adapt: AdaptedWrite[Result] | None = None,
  **kwargs: Any,
) -> Result:
  transition = request.app.get(v2.TRANSITION_KEY)
  if transition is None:
    return await workers.dispatch(request.app, operation, *args, **kwargs)
  return await workers.dispatch(
    request.app, transition.legacy_write, partial(operation, *args, **kwargs), adapt=adapt
  )


@web.middleware
async def _legacy_transition(request: web.Request, handler):
  if not request.path.startswith('/v1/') or request.match_info.http_exception is not None:
    return await handler(request)
  try:
    if request.method in {'GET', 'HEAD'}:
      await workers.dispatch(request.app, request.app[v2.TRANSITION_KEY].legacy_read)
    return await handler(request)
  except AdaptedInvalidRequest as error:
    return _error(str(error), 400)
  except AdaptedAppendConflict as error:
    return web.json_response(
      {'error': str(error), 'expected': error.expected, 'extent': error.extent}, status=409
    )
  except AdaptedCollision as error:
    return _collision(error)
  except AdaptedNotFound as error:
    return _trail_not_found(error.trail_id)
  except LegacyGone as error:
    return _error(str(error), 410)
  except (TransitionUnavailable, TransientUnavailable) as error:
    return _error(str(error), 503)


@web.middleware
async def _auth_middleware(request: web.Request, handler):
  if request.path == HEALTH_PATH:
    return await handler(request)
  name, granted = presented(request.app[TOKENS_KEY], request.headers.get('Authorization', ''))
  if len(granted) == 0:
    return _error('unauthorized', 401)
  if request.match_info.http_exception is not None:
    return await handler(request)
  required = declared_permission(handler)
  if required is None:
    return _error(f'{request.method} {request.path} declares no trails permission', 500)
  if required not in granted:
    return _error(f'trails token {name!r} may not {required.value}', 403)
  return await handler(request)


async def _read_json(request: web.Request) -> Any:
  try:
    return await request.json()
  except (json.JSONDecodeError, UnicodeDecodeError):
    return None


def _error(message: str, status: int) -> web.Response:
  return web.json_response({'error': message}, status=status)


def _trail_not_found(trail_id: str) -> web.Response:
  return web.json_response(trail_not_found_body(trail_id), status=404)


async def _stream_json_with_heartbeats(
  request: web.Request, operation: Callable[[], dict]
) -> web.StreamResponse:
  loop = asyncio.get_running_loop()
  admitted = loop.create_future() if v2.TRANSITION_KEY in request.app else None

  def run() -> dict:
    if admitted is not None:
      loop.call_soon_threadsafe(admitted.set_result, None)
    return operation()

  with contextlib.ExitStack() as cleanup:
    task = asyncio.create_task(_legacy_write(request, run))
    cleanup.callback(task.cancel)
    if admitted is not None:
      await asyncio.wait({task, admitted}, return_when=asyncio.FIRST_COMPLETED)
      if task.done():
        return web.json_response(task.result())
    response = web.StreamResponse(status=200)
    response.content_type = 'application/json'
    await response.prepare(request)
    while True:
      done, _ = await asyncio.wait({task}, timeout=CHECK_HEARTBEAT_INTERVAL_SECONDS)
      if done:
        break
      await response.write(b'\n')
    await response.write_eof(json.dumps(task.result(), ensure_ascii=False).encode('utf-8'))
    return response


def _pointer(payload: dict, field: str, *, step_optional: bool) -> Optional[web.Response]:
  value = payload.get(field)
  if value is None:
    return None
  allowed = {'trail_id', 'step_id', 'index'}
  required = {'trail_id'} if step_optional else {'trail_id', 'step_id'}
  if (
    not isinstance(value, dict) or not required.issubset(value) or not set(value).issubset(allowed)
  ):
    suffix = '{trail_id, step_id?, index?}' if step_optional else '{trail_id, step_id, index?}'
    return _error(f'{field} must be {suffix}', 400)
  trail_id = value.get('trail_id')
  if not isinstance(trail_id, str) or len(trail_id) == 0:
    return _error(f'{field}.trail_id must be a non-empty string', 400)
  step_id = value.get('step_id')
  if step_id is not None and (
    not isinstance(step_id, int) or isinstance(step_id, bool) or step_id < 0
  ):
    return _error(f'{field}.step_id must be a non-negative int', 400)
  index = value.get('index')
  if index is not None and (not isinstance(index, int) or isinstance(index, bool) or index < 0):
    return _error(f'{field}.index must be a non-negative int', 400)
  return None


async def _handle_health(_: web.Request) -> web.Response:
  return web.json_response({'status': 'ok'})


@requires(Permission.WRITE)
async def _handle_start_trail(request: web.Request) -> web.Response:
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)

  def start():
    return request.app[STORE_KEY].start_trail(StartRequest.from_wire(payload))

  transition = request.app.get(v2.TRANSITION_KEY)
  try:
    if transition is None:
      result = await workers.dispatch(request.app, start)
    else:
      result = await workers.dispatch(request.app, transition.legacy_start, start, payload)
  except ValueError as exception:
    return _error(str(exception), 400)
  except TrailCollision as exception:
    return _collision(exception)
  except TransientUnavailable as exception:
    return _error(str(exception), 503)
  return web.json_response(result, status=201 if result['created'] else 200)


@requires(Permission.WRITE)
async def _handle_append_records(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)
  unknown = set(payload) - {'offset', 'records', 'tools'}
  if len(unknown) > 0:
    return _error(f'unknown fields: {sorted(unknown)}', 400)
  offset = payload.get('offset')
  if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
    return _error('offset must be a non-negative int', 400)
  records = payload.get('records')
  if not isinstance(records, list):
    return _error('records must be a list', 400)
  tools = payload.get('tools', {})
  if not isinstance(tools, dict):
    return _error('tools must be an object', 400)
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(
      request,
      store.append_records,
      trail_id,
      offset,
      records,
      tools=tools,
      adapt=partial(
        TransitionStore.adapter_append,
        trail_id=trail_id,
        offset=offset,
        records=records,
        tools=tools,
      ),
    )
  except BodyTooLarge as exception:
    return _error(str(exception), 413)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except AppendConflict as exception:
    return web.json_response(
      {'error': str(exception), 'expected': exception.expected, 'extent': exception.actual},
      status=409,
    )
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.WRITE)
async def _handle_set_subject(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)
  unknown = set(payload) - {'subject'}
  if len(unknown) > 0:
    return _error(f'immutable or unknown header fields: {sorted(unknown)}', 400)
  subject = payload.get('subject')
  if subject is not None and not isinstance(subject, str):
    return _error('subject must be a string or null', 400)
  store = request.app[STORE_KEY]
  try:
    updated = await _legacy_write(request, store.set_subject, trail_id, subject)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(updated)


@requires(Permission.WRITE)
async def _handle_end_trail(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)
  unknown_fields = set(payload) - {'reason', 'detail'}
  if len(unknown_fields) > 0:
    return _error(f'unknown fields: {sorted(unknown_fields)}', 400)
  store = request.app[STORE_KEY]
  try:
    reason, detail = validate_end(payload.get('reason'), payload.get('detail'))
    await _legacy_write(
      request,
      store.end_trail,
      trail_id,
      reason,
      detail,
      adapt=partial(TransitionStore.adapter_end, trail_id=trail_id, reason=reason, detail=detail),
    )
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.Response(status=204)


@requires(Permission.WRITE)
async def _handle_keepalive(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  store = request.app[STORE_KEY]
  try:
    await _legacy_write(
      request,
      store.keepalive,
      trail_id,
      adapt=partial(TransitionStore.adapter_keepalive, trail_id=trail_id),
    )
  except TrailNotFound:
    return _trail_not_found(trail_id)
  return web.Response(status=204)


@requires(Permission.READ)
async def _handle_get_trail(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  store = request.app[STORE_KEY]
  try:
    trail = await workers.dispatch(request.app, store.get_trail, trail_id)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(trail)


@requires(Permission.READ)
async def _handle_get_step(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  step_id = _parse_ordinal(request.match_info['step_id'], name='step_id')
  store = request.app[STORE_KEY]
  try:
    step = await workers.dispatch(request.app, store.get_step, trail_id, step_id)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(step)


@requires(Permission.READ)
async def _handle_get_steps(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  after = _parse_optional_ordinal(request.query.get('after'), name='after')
  limit = _parse_limit(request.query.get('limit'), default=100, ceiling=500)
  store = request.app[STORE_KEY]
  try:
    result = await workers.dispatch(
      request.app, store.get_steps, trail_id, after=after, limit=limit
    )
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.READ)
async def _handle_get_messages(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  after = _parse_optional_ordinal(request.query.get('after'), name='after')
  limit = _parse_limit(request.query.get('limit'), default=100, ceiling=500)
  requested_types = set(request.query.getall('type', []))
  unknown = requested_types - MESSAGE_TYPES
  if len(unknown) > 0:
    return _error(f'unknown message types: {sorted(unknown)}', 400)
  store = request.app[STORE_KEY]
  try:
    result = await workers.dispatch(
      request.app,
      store.get_messages,
      trail_id,
      after=after,
      limit=limit,
      types=requested_types if len(requested_types) > 0 else None,
    )
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.READ)
async def _handle_get_tool(request: web.Request) -> web.Response:
  sha256 = request.match_info['sha256']
  store = request.app[STORE_KEY]
  try:
    tool = await workers.dispatch(request.app, store.get_tool, sha256)
  except ToolNotFound:
    return web.json_response(tool_not_found_body(sha256), status=404)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response({'tool': tool})


def _collision(exception: TrailCollision | AdaptedCollision) -> web.Response:
  return web.json_response(trail_collision_body(str(exception), exception.trail_id), status=409)


@requires(Permission.ADMIN)
async def _handle_begin_import(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)
  unknown = set(payload) - {'header'}
  if len(unknown) > 0:
    return _error(f'unknown fields: {sorted(unknown)}', 400)
  header = payload.get('header')
  if not isinstance(header, dict):
    return _error('header must be an object', 400)
  if header.get('id') != trail_id:
    return _error('header id must name the trail of the path', 400)
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(request, store.begin_import, header)
  except TrailCollision as exception:
    return _collision(exception)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result, status=201 if result['created'] else 200)


@requires(Permission.ADMIN)
async def _handle_import_rows(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict):
    return _error('invalid json', 400)
  unknown = set(payload) - {'offset', 'rows', 'tools'}
  if len(unknown) > 0:
    return _error(f'unknown fields: {sorted(unknown)}', 400)
  offset = payload.get('offset')
  if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
    return _error('offset must be a non-negative int', 400)
  rows = payload.get('rows')
  if not isinstance(rows, list):
    return _error('rows must be a list', 400)
  tools = payload.get('tools', {})
  if not isinstance(tools, dict):
    return _error('tools must be an object', 400)
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(request, store.import_rows, trail_id, offset, rows, tools=tools)
  except BodyTooLarge as exception:
    return _error(str(exception), 413)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except AppendConflict as exception:
    return web.json_response(
      {'error': str(exception), 'expected': exception.expected, 'extent': exception.actual},
      status=409,
    )
  except TrailCollision as exception:
    return _collision(exception)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.ADMIN)
async def _handle_seal_import(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if payload is not None and payload != {}:
    return _error('body must be empty', 400)
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(request, store.seal_import, trail_id)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.ADMIN)
async def _handle_migrate_trail(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(request, store.migrate_trail, trail_id)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


@requires(Permission.ADMIN)
async def _handle_delete_trail(request: web.Request) -> web.Response:
  trail_id = request.match_info['trail_id']
  store = request.app[STORE_KEY]
  try:
    result = await _legacy_write(request, store.delete_trail, trail_id)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except TrailHasForks as exception:
    return web.json_response(trail_has_forks_body(str(exception), exception.forks), status=409)
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


def _administered(
  handler: Callable[[web.Request, DynamoStore], Awaitable[web.StreamResponse]],
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
  """Answer 501 rather than routing to an administration surface the hosted
  store does not have."""

  @functools.wraps(handler)
  async def guarded(request: web.Request) -> web.StreamResponse:
    admin = request.app[ADMIN_KEY]
    if admin is None:
      return await _legacy_write(
        request, lambda: _error('this trails backend has no administration surface', 501)
      )
    return await handler(request, admin)

  return guarded


@requires(Permission.ADMIN)
@_administered
async def _handle_recompute(request: web.Request, admin: DynamoStore) -> web.Response:
  trail_id = request.match_info['trail_id']
  try:
    return web.json_response(await _legacy_write(request, admin.recompute, trail_id))
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)


@requires(Permission.ADMIN)
@_administered
async def _handle_check(request: web.Request, admin: DynamoStore) -> web.StreamResponse:
  payload = await _read_json(request)
  if payload is None:
    payload = {}
  if not isinstance(payload, dict) or set(payload) - {'trail_id'}:
    return _error('body must contain only optional trail_id', 400)
  trail_id = payload.get('trail_id')
  if trail_id is not None and (not isinstance(trail_id, str) or len(trail_id) == 0):
    return _error('trail_id must be a non-empty string', 400)
  if trail_id is None:
    return await _stream_json_with_heartbeats(request, admin.check)
  try:
    return web.json_response(await _legacy_write(request, admin.check, trail_id))
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)


@requires(Permission.ADMIN)
@_administered
async def _handle_relink(request: web.Request, admin: DynamoStore) -> web.Response:
  trail_id = request.match_info['trail_id']
  payload = await _read_json(request)
  if not isinstance(payload, dict) or set(payload) != {'forked_from', 'delete_count'}:
    return _error('body must contain forked_from and delete_count', 400)
  pointer_payload = {'forked_from': payload['forked_from']}
  invalid = _pointer(pointer_payload, 'forked_from', step_optional=False)
  if invalid is not None:
    return invalid
  delete_count = payload['delete_count']
  if not isinstance(delete_count, int) or isinstance(delete_count, bool) or delete_count < 0:
    return _error('delete_count must be a non-negative int', 400)
  try:
    result = await _legacy_write(
      request, admin.relink, trail_id, payload['forked_from'], delete_count
    )
    return web.json_response(result)
  except TrailNotFound:
    return _trail_not_found(trail_id)
  except ValueError as exception:
    return _error(str(exception), 400)


@requires(Permission.READ)
async def _handle_inventory(request: web.Request) -> web.Response:
  store = request.app[STORE_KEY]
  if not isinstance(store, DynamoStore):
    return _error('this trails backend has no inventory surface', 501)
  try:
    page = await workers.dispatch(
      request.app,
      store.inventory,
      cursor=request.query.get('cursor'),
      limit=_parse_limit(request.query.get('limit'), default=100, ceiling=100),
    )
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(page)


@requires(Permission.READ)
async def _handle_list_trails(request: web.Request) -> web.Response:
  store = request.app[STORE_KEY]
  try:
    result = await workers.dispatch(
      request.app,
      store.list_trails,
      harness=request.query.get('harness'),
      bro=request.query.get('bro'),
      forked_from=request.query.get('forked_from'),
      since=request.query.get('since'),
      until=request.query.get('until'),
      cursor=request.query.get('cursor'),
      limit=_parse_limit(request.query.get('limit'), default=20, ceiling=100),
    )
  except ValueError as exception:
    return _error(str(exception), 400)
  return web.json_response(result)


def _parse_ordinal(raw: str, *, name: str) -> int:
  try:
    return int(raw)
  except ValueError as exception:
    raise web.HTTPBadRequest(reason=f'{name} must be an ordinal') from exception


def _parse_optional_ordinal(raw: Optional[str], *, name: str) -> Optional[int]:
  if raw is None:
    return None
  return _parse_ordinal(raw, name=name)


def _parse_limit(raw: Optional[str], *, default: int, ceiling: int) -> int:
  if raw is None:
    return default
  try:
    value = int(raw)
  except ValueError as exception:
    raise web.HTTPBadRequest(reason='limit must be an integer') from exception
  if value < 1 or value > ceiling:
    raise web.HTTPBadRequest(reason=f'limit must be between 1 and {ceiling}')
  return value


async def _sweep_loop(
  app: web.Application, sweep: Callable[[], list[str]], interval_seconds: float, stop: asyncio.Event
) -> None:
  while not stop.is_set():
    try:
      await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
      return
    except TimeoutError:
      pass
    try:
      swept = await workers.dispatch(app, sweep)
      if len(swept) > 0:
        log.info('sweep inferred %d trails as unreported: %s', len(swept), ', '.join(swept))
    except Exception as exception:
      log.warning('unreported-trail sweep failed: %s', exception)


def create_app(
  store: TrailsStore | None,
  tokens: Optional[TokenTable],
  *,
  admin: Optional[DynamoStore] = None,
  v2_store: TrailsStoreV2 | None = None,
  sweep_interval_seconds: Optional[float] = None,
  background_reindex: bool = True,
) -> web.Application:
  if admin is not None and admin is not store:
    raise ValueError('the trails admin surface must be the hosted store')
  if sweep_interval_seconds is not None and admin is None:
    raise ValueError('a trails sweep requires a DynamoStore admin surface')
  app = web.Application(middlewares=[_auth_middleware], client_max_size=MAX_REQUEST_BYTES)
  transition = v2_store if isinstance(v2_store, TransitionStore) else None
  app[TOKENS_KEY] = tokens
  app.router.add_get(HEALTH_PATH, _handle_health)
  if transition is not None:
    if not isinstance(store, (DynamoStore, LegacyLocalStore)):
      raise ValueError('the transition requires a dynamo or local legacy trails store')
    app.middlewares.append(_legacy_transition)
  if isinstance(v2_store, PostgresStore):
    workers.mount(app, v2_store.workers, v2_store.lock_timeout_seconds)

    if background_reindex:

      async def start_reindexer(_: web.Application) -> None:
        v2_store.start_reindexer()

      app.on_startup.append(start_reindexer)
  if store is not None:
    _mount_legacy(app, store, admin, sweep_interval_seconds, transition)
  if v2_store is not None:
    v2.mount(app, v2_store, transition=transition)
    app.on_cleanup.append(v2.close_store)
  return app


def _mount_legacy(
  app: web.Application,
  store: TrailsStore,
  admin: DynamoStore | None,
  sweep_interval_seconds: float | None,
  transition: TransitionStore | None,
) -> None:
  app[STORE_KEY] = store
  app.router.add_post('/v1/trails', _handle_start_trail)
  app.router.add_get('/v1/trails', _handle_list_trails)
  app.router.add_get('/v1/inventory', _handle_inventory)
  app.router.add_get('/v1/trails/{trail_id}', _handle_get_trail)
  app.router.add_patch('/v1/trails/{trail_id}', _handle_set_subject)
  app.router.add_post('/v1/trails/{trail_id}/records', _handle_append_records)
  app.router.add_get('/v1/trails/{trail_id}/steps', _handle_get_steps)
  app.router.add_get('/v1/trails/{trail_id}/steps/{step_id}', _handle_get_step)
  app.router.add_get('/v1/trails/{trail_id}/messages', _handle_get_messages)
  app.router.add_post('/v1/trails/{trail_id}/end', _handle_end_trail)
  app.router.add_post('/v1/trails/{trail_id}/keepalive', _handle_keepalive)
  app.router.add_get('/v1/tools/{sha256}', _handle_get_tool)
  app[ADMIN_KEY] = admin
  app.router.add_post('/v1/admin/trails/{trail_id}/import', _handle_begin_import)
  app.router.add_post('/v1/admin/trails/{trail_id}/import/rows', _handle_import_rows)
  app.router.add_post('/v1/admin/trails/{trail_id}/import/seal', _handle_seal_import)
  app.router.add_post('/v1/admin/trails/{trail_id}/migrate', _handle_migrate_trail)
  app.router.add_delete('/v1/admin/trails/{trail_id}', _handle_delete_trail)
  app.router.add_post('/v1/admin/trails/check', _handle_check)
  app.router.add_post('/v1/admin/trails/{trail_id}/recompute', _handle_recompute)
  app.router.add_post('/v1/admin/trails/{trail_id}/relink', _handle_relink)
  if sweep_interval_seconds is not None:
    assert admin is not None

    sweep = admin.sweep_unreported
    if transition is not None:
      sweep = partial(transition.sweep_legacy, sweep)

    async def _sweep_context(_: web.Application):
      stop = asyncio.Event()
      task = asyncio.create_task(_sweep_loop(app, sweep, sweep_interval_seconds, stop))
      yield
      stop.set()
      await task

    app.cleanup_ctx.append(_sweep_context)

  async def _close_store(_: web.Application) -> None:
    await asyncio.to_thread(store.close)

  app.on_cleanup.append(_close_store)


def main(argv: list[str]) -> Optional[int]:
  parser = base_args.Parser(description='trails recording server')
  parser.add_argument('--host', default='0.0.0.0')
  parser.add_argument('--port', type=int, default=DEFAULT_PORT)
  parser.add_argument('--trails-allow-no-auth', action='store_true')
  parser.add_argument('--entries', type=Path, help='JSON declaration of required server entries')
  args = parser.parse(argv)
  if args['entries'] is not None:
    resolve_entries(read_entries(args['entries']))
  secrets = credentials.default_store()
  tokens = resolve_auth(secrets, allow_no_auth=args['trails_allow_no_auth'], host=args['host'])
  config = secrets.get_json('trails')
  if not isinstance(config, dict):
    raise ValueError('the trails credential must be an object')
  with contextlib.ExitStack() as cleanup:
    legacy = None
    current = None
    if config.get('backend') != 'postgres':
      legacy = cleanup.enter_context(build_store(config))
    elif 'legacy' in config:
      legacy_config = config['legacy']
      if not isinstance(legacy_config, dict):
        raise ValueError('legacy trails config must be an object')
      current = cleanup.enter_context(
        TransitionStore.from_config(
          {name: value for name, value in config.items() if name != 'legacy'}
        )
      )
      legacy = cleanup.enter_context(build_store(legacy_config))
    else:
      current = cleanup.enter_context(PostgresStore.from_config(config))
    admin = legacy if isinstance(legacy, DynamoStore) else None
    app = create_app(
      legacy,
      tokens,
      admin=admin,
      v2_store=current,
      sweep_interval_seconds=SWEEP_INTERVAL_SECONDS if admin is not None else None,
    )
    cleanup.pop_all()
  auth_description = 'NO AUTH' if tokens is None else f'tokens {", ".join(tokens.names())}'
  backends = ', '.join(type(store).__name__ for store in (legacy, current) if store is not None)
  log.info(
    'starting trails server on %s:%s with %s (%s)',
    args['host'],
    args['port'],
    backends,
    auth_description,
  )
  web.run_app(app, host=args['host'], port=args['port'])


if __name__ == '__main__':
  sys.exit(main(sys.argv))
