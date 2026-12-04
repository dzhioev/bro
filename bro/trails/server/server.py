#!/usr/bin/env python
"""Serve a trails store over HTTP."""

import sys
from contextlib import ExitStack
from pathlib import Path

from aiohttp import web

import bro.base.args as base_args
from bro.base import credentials, log
from bro.trails.server import v2, workers
from bro.trails.server.auth import TokenTable, declared_permission, presented, resolve_auth
from bro.trails.server.entries import read_entries, resolve_entries
from bro.trails.server.postgres import PostgresStore
from bro.trails.store import TrailsStore, build_store

__cli_name__ = 'trails-server'

DEFAULT_PORT = 8004
HEALTH_PATH = '/health'
MAX_REQUEST_BYTES = 64 * 1024 * 1024

_TOKENS = web.AppKey[TokenTable | None]('tokens')


async def _handle_health(_: web.Request) -> web.Response:
  return web.json_response({'status': 'ok'})


def _error(message: str, status: int) -> web.Response:
  return web.json_response({'error': message}, status=status)


@web.middleware
async def _auth_middleware(request: web.Request, handler):
  if request.path == HEALTH_PATH or request.match_info.http_exception is not None:
    return await handler(request)
  name, granted = presented(request.app[_TOKENS], request.headers.get('Authorization', ''))
  if len(granted) == 0:
    return _error('unauthorized', 401)
  required = declared_permission(handler)
  if required is None:
    return _error(f'{request.method} {request.path} declares no trails permission', 500)
  if required not in granted:
    return _error(f'trails token {name!r} may not {required.value}', 403)
  return await handler(request)


def create_app(store: TrailsStore, tokens: TokenTable | None) -> web.Application:
  app = web.Application(middlewares=[_auth_middleware], client_max_size=MAX_REQUEST_BYTES)
  app[_TOKENS] = tokens
  app.router.add_get(HEALTH_PATH, _handle_health)
  if isinstance(store, PostgresStore):
    workers.mount(app, store.workers, store.lock_timeout_seconds)
  v2.mount(app, store)
  return app


def main(argv: list[str]) -> None:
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
  with ExitStack() as cleanup:
    store = cleanup.enter_context(build_store(config))
    app = create_app(store, tokens)
    cleanup.pop_all()
  auth_description = 'NO AUTH' if tokens is None else f'tokens {", ".join(tokens.names())}'
  log.info(
    'starting trails server on %s:%s with %s (%s)',
    args['host'],
    args['port'],
    type(store).__name__,
    auth_description,
  )
  web.run_app(app, host=args['host'], port=args['port'])


if __name__ == '__main__':
  sys.exit(main(sys.argv))
