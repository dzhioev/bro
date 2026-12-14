"""Worker lifecycle port and its in-process implementation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from bro.broker.brotocol import Talk
from bro.broker.spawn import ChildHandle, LaunchSpec, Spawner
from bro.broker.transport import Provisioned


@dataclass(frozen=True)
class ChannelStart:
  channel: Provisioned
  mission: str
  talk: Talk


@dataclass(frozen=True)
class WorkerEnded:
  exit_code: int  # negative for a signal, as in subprocess
  output_tail: str
  continuable: bool


class WorkerExecution[Input, Started](Protocol):
  async def start(self, request: Input) -> Started: ...

  async def stop(self) -> None: ...

  async def ended(self) -> WorkerEnded: ...


class LocalExecution[Input, Started]:
  def __init__(
    self,
    start: Callable[[Input], Awaitable[tuple[Started, ChildHandle]]],
    grace_period: float,
    *,
    continuable: Callable[[int], Awaitable[bool]] | None = None,
  ):
    self._start = start
    self._grace_period = grace_period
    self._continuable = continuable
    self._child: ChildHandle | None = None

  async def start(self, request: Input) -> Started:
    started, self._child = await self._start(request)
    return started

  async def stop(self) -> None:
    if self._child is not None:
      await self._child.stop(self._grace_period)

  async def ended(self) -> WorkerEnded:
    if self._child is None:
      raise RuntimeError('cannot await worker end before start')
    code = await self._child.wait()
    continuable = self._continuable is not None and await self._continuable(code)
    return WorkerEnded(code, self._child.output_tail(), continuable)


def spawned_execution(
  launch: LaunchSpec, spawner: Spawner, grace_period: float
) -> WorkerExecution[ChannelStart, None]:
  async def start(request: ChannelStart) -> tuple[None, ChildHandle]:
    return None, await spawner.spawn(launch, request.channel, request.mission, request.talk)

  return LocalExecution(start, grace_period)
