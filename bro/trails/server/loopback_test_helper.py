"""Run a real HTTP server for synchronous store tests."""

import asyncio
import http.client
import json
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from aiohttp import web

from bro.trails.legacy.local import LocalStore as LegacyLocalStore
from bro.trails.network import NetworkStore
from bro.trails.server.auth import Permission, Token, TokenTable
from bro.trails.server.server import create_app
from bro.trails.store import TrailsStore

ALL_PERMISSIONS = 'all'
TOKENS = TokenTable(
  (
    Token(ALL_PERMISSIONS, ALL_PERMISSIONS, frozenset(Permission)),
    *(
      Token(permission.value, permission.value, frozenset({permission}))
      for permission in Permission
    ),
  )
)


@contextmanager
def http_connection(url: str) -> Iterator[http.client.HTTPConnection]:
  parsed = urlsplit(url)
  assert parsed.hostname is not None
  with closing(http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)) as connection:
    yield connection


def http_request(
  connection: http.client.HTTPConnection,
  method: str,
  path: str,
  *,
  token: str = ALL_PERMISSIONS,
  payload: object = None,
  headers: dict[str, str] | None = None,
) -> http.client.HTTPResponse:
  connection.request(
    method,
    path,
    None if payload is None else json.dumps(payload).encode(),
    {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', **(headers or {})},
  )
  return connection.getresponse()


@asynccontextmanager
async def _serving(app: web.Application) -> AsyncIterator[str]:
  runner = web.AppRunner(app, shutdown_timeout=10)
  await runner.setup()
  try:
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    (address,) = runner.addresses
    yield f'http://127.0.0.1:{address[1]}'
  finally:
    await runner.cleanup()


@contextmanager
def serve(app: web.Application, *, workers: int | None = None) -> Iterator[str]:
  ready: Future[str] = Future()
  stopped: Future[None] = Future()

  async def run() -> None:
    if workers is not None:
      asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(workers))
    async with _serving(app) as url:
      ready.set_result(url)
      await asyncio.wrap_future(stopped)

  with ThreadPoolExecutor(1) as executor:
    server = executor.submit(asyncio.run, run())

    def failed(completed: Future[None]) -> None:
      if not ready.done():
        error = completed.exception()
        assert error is not None
        ready.set_exception(error)

    server.add_done_callback(failed)
    try:
      yield ready.result(timeout=10)
    finally:
      stopped.set_result(None)
      server.result(timeout=10)


@contextmanager
def serve_store(store: TrailsStore, *, legacy: LegacyLocalStore | None = None) -> Iterator[str]:
  with TemporaryDirectory() as temporary:
    legacy = LegacyLocalStore(Path(temporary)) if legacy is None else legacy
    with serve(create_app(legacy, TOKENS, v2_store=store)) as url:
      yield url


@dataclass
class NetworkFactory:
  backing: Callable[[str], TrailsStore]
  after_refresh: Callable[[TrailsStore, Callable[[], None]], None]
  cleanup: ExitStack
  _stores: dict[TrailsStore, TrailsStore] = field(default_factory=dict, init=False)

  def __call__(self, name: str) -> TrailsStore:
    store = self.backing(name)
    url = self.cleanup.enter_context(serve_store(store))
    client = NetworkStore(url, ALL_PERMISSIONS)
    self._stores[client] = store
    return client

  def after_index_refresh(self, store: TrailsStore, callback: Callable[[], None]) -> None:
    self.after_refresh(self._stores[store], callback)
