"""spawn port — the Spawner launches a peer's process and returns a `ChildHandle`
the Broker supervises.
"""

import asyncio
import contextlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from bro.broker.brotocol import Talk
from bro.broker.transport import Provisioned


class LaunchSpec:
  """opaque launch description — concrete fields live with the concrete Spawner adapter."""


class RingBuffer:
  """byte buffer retaining only the last `cap` bytes written — what backs a
  handle's `output_tail`."""

  def __init__(self, cap: int):
    if cap < 0:
      raise ValueError(f'ring buffer cap must be non-negative, got {cap}')
    self._cap = cap
    self._buffer = bytearray()

  def write(self, data: bytes) -> None:
    self._buffer += data
    overflow = len(self._buffer) - self._cap
    if overflow > 0:
      del self._buffer[:overflow]

  def tail(self) -> bytes:
    return bytes(self._buffer)


class ChildHandle(ABC):
  """the Broker's handle on one spawned peer's process."""

  @abstractmethod
  async def wait(self) -> int: ...  # await exit → code

  @abstractmethod
  async def stop(self, grace_period: float) -> None: ...

  # tail of the child's combined stdout+stderr for failure diagnosis ('' if the adapter
  # doesn't capture it). synchronous, unlike wait/stop: it reads an in-memory buffer,
  # with no I/O to await.
  @abstractmethod
  def output_tail(self) -> str: ...


class StoppableChild(ChildHandle):
  _stop_task: asyncio.Task[None] | None = None

  async def stop(self, grace_period: float) -> None:
    if self._stop_task is None:
      self._stop_task = asyncio.create_task(self._stop(grace_period))
    await asyncio.shield(self._stop_task)

  async def _stop(self, grace_period: float) -> None:
    async with self._stopping():
      await self._ask_to_end()
      try:
        async with asyncio.timeout(grace_period):
          await self._wait_for_graceful_exit()
      except TimeoutError:
        await self._force_end()
      await self._wait_for_exit()

  @contextlib.asynccontextmanager
  async def _stopping(self) -> AsyncIterator[None]:
    yield

  @abstractmethod
  async def _ask_to_end(self) -> None: ...

  async def _wait_for_graceful_exit(self) -> None:
    await self._wait_for_exit()

  @abstractmethod
  async def _wait_for_exit(self) -> int: ...

  @abstractmethod
  async def _force_end(self) -> None: ...


class Spawner(ABC):
  """launch a peer's process and return a handle the Broker supervises.

  `mission` is the id of the mission the peer is launched to answer;
  `talk` is the fixed set of chat moves that mission grants it.
  The adapter delivers both beside the channel endpoint."""

  @abstractmethod
  async def spawn(
    self, launch: LaunchSpec, channel: Provisioned, mission: str, talk: Talk
  ) -> ChildHandle: ...
