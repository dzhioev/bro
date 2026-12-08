"""Bounded admission to synchronous store workers."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from aiohttp import web

from bro.trails.model import TransientUnavailable


class StoreWorkers:
  def __init__(self, capacity: int, timeout: float) -> None:
    self._executor = ThreadPoolExecutor(capacity, thread_name_prefix='trails-store')
    self._slots = asyncio.BoundedSemaphore(capacity)
    self._search_slots = asyncio.BoundedSemaphore(max(1, capacity // 2))
    self._timeout = timeout

  async def run[Result](self, operation: Callable[[], Result], *, search: bool = False) -> Result:
    if search:
      if self._search_slots.locked():
        raise TransientUnavailable('all trails search workers are busy')
      await self._search_slots.acquire()
    try:
      try:
        async with asyncio.timeout(self._timeout):
          await self._slots.acquire()
      except TimeoutError as error:
        raise TransientUnavailable('could not acquire a trails store worker') from error
    except BaseException:
      if search:
        self._search_slots.release()
      raise
    try:
      running = asyncio.get_running_loop().run_in_executor(
        self._executor, copy_context().run, operation
      )
    except BaseException:
      self._release(search)
      raise
    running.add_done_callback(lambda completed: self._finished(completed, search))
    return await asyncio.shield(running)

  def _release(self, search: bool) -> None:
    self._slots.release()
    if search:
      self._search_slots.release()

  def _finished(self, running: asyncio.Future, search: bool) -> None:
    self._release(search)
    if not running.cancelled():
      running.exception()

  async def close(self) -> None:
    await asyncio.to_thread(self._executor.shutdown)


_WORKERS = web.AppKey('store_workers', StoreWorkers)


def mount(app: web.Application, capacity: int, timeout: float) -> None:
  pool = StoreWorkers(capacity, timeout)
  app[_WORKERS] = pool

  async def close(_: web.Application) -> None:
    await pool.close()

  app.on_cleanup.append(close)


async def dispatch[Result, **Parameters](
  app: web.Application,
  operation: Callable[Parameters, Result],
  /,
  *args: Parameters.args,
  **kwargs: Parameters.kwargs,
) -> Result:
  pool = app.get(_WORKERS)
  if pool is None:
    return await asyncio.to_thread(operation, *args, **kwargs)

  def call() -> Result:
    return operation(*args, **kwargs)

  return await pool.run(call)


async def dispatch_search[Result](app: web.Application, operation: Callable[[], Result]) -> Result:
  pool = app.get(_WORKERS)
  if pool is None:
    return await asyncio.to_thread(operation)
  return await pool.run(operation, search=True)
