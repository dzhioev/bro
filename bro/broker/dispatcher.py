"""Journal-backed broker dispatch and the built-in read and cancel kinds."""

import asyncio
import base64
import binascii
import contextlib
import json
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from dataclasses import dataclass
from typing import Any, Optional, cast

from bro.base import log
from bro.base.lulid import lulid
from bro.broker import brotocol
from bro.broker.brotocol import (
  EMPTY_TALK,
  MAX_FRAME_BYTES,
  MAX_IDENTIFIER_BYTES,
  End,
  Message,
  Tag,
  Talk,
  encoded_text_bytes,
)
from bro.broker.job import CommandJob
from bro.broker.journal import (
  MAX_WAIT_SECONDS,
  Journal,
  Record,
  Subscriber,
  listing_position,
  oversized_message,
)
from bro.broker.runtime import Peer, Runtime
from bro.broker.spawn import LaunchSpec, Spawner
from bro.broker.supervisor import (
  DeathReport,
  ExpectedSupervisor,
  JobOutput,
  JobSupervisor,
  Scheduler,
  SpawnedSupervisor,
  Supervisor,
  call_later,
)
from bro.broker.transport import Provisioned, ServerTransport

PING = 'ping'
QUERY = 'query'
EVENTS = 'events'
CANCEL = 'cancel'
CHAT = 'chat'
DRAIN = 'drain'

RequestHandler = Callable[['Dispatcher', Peer, Message], None]
Lifetime = Callable[['Dispatcher'], contextlib.AbstractAsyncContextManager[None]]


@dataclass
class _Invocation:
  message: Message
  answer_owed: bool = True


class _SupervisorEvents:
  def __init__(self, dispatcher: 'Dispatcher'):
    self._dispatcher = dispatcher

  def on_bound(self, supervisor: Supervisor, worker: Peer) -> None:
    self._dispatcher._on_bound(supervisor, worker)

  def on_ready(self, supervisor: Supervisor) -> None:
    self._dispatcher._on_ready(supervisor)

  def on_message(self, supervisor: Supervisor, message: Message, *, from_supervisor: bool) -> None:
    self._dispatcher._on_supervisor_message(supervisor, message, from_supervisor=from_supervisor)

  def on_death(self, supervisor: Supervisor, report: DeathReport) -> None:
    self._dispatcher._on_death(supervisor, report)


class _RequestChannel:
  def __init__(self, dispatcher: 'Dispatcher'):
    self.dispatcher = dispatcher
    self.peer: Peer | None = None

  def on_connect(self) -> None:
    pass

  def on_disconnect(self) -> None:
    pass

  def on_message(self, message: Message) -> None:
    if self.peer is None:
      raise RuntimeError('request channel has not been provisioned')
    self.dispatcher.on_message(self.peer, message)


@dataclass(frozen=True)
class _Opening:
  parent: str
  owner: Peer
  message: Message
  type: str
  task: asyncio.Task[None]


class Dispatcher:
  """Route requests and worker messages over journal-owned mission records."""

  def __init__(
    self,
    *,
    job_output: Optional[JobOutput] = None,
    journal: Optional[Journal] = None,
    schedule: Scheduler = call_later,
  ):
    self._runtime: Optional[Runtime] = None
    self._job_output = job_output
    self._schedule = schedule
    self._supervisor_events = _SupervisorEvents(self)
    self.journal = journal if journal is not None else Journal()
    self.live: dict[str, Record] = {}
    self.workers: dict[Peer, str] = {}
    self._supervisors: set[Supervisor] = set()
    self._supervisor_reaped = asyncio.Event()
    self._draining: set[str] = set()
    self._handlers: dict[str, RequestHandler] = {}
    self._active: Optional[_Invocation] = None
    self._root: Optional[Peer] = None
    self._root_supervisor: Optional[Supervisor] = None
    self._root_exit: Optional[asyncio.Future[int]] = None
    self._request_tasks: set[asyncio.Task[None]] = set()
    self._preparing: dict[str, _Opening] = {}
    self._retirement_tasks: set[asyncio.Task[None]] = set()

  def bind(self, runtime: Runtime) -> None:
    if self._runtime is not None:
      raise RuntimeError('dispatcher already bound')
    self._runtime = runtime

  @property
  def runtime(self) -> Runtime:
    if self._runtime is None:
      raise RuntimeError('dispatcher used before bind()')
    return self._runtime

  @property
  def job_output(self) -> JobOutput:
    if self._job_output is None:
      raise RuntimeError('this broker runs no jobs: it was built with no job output')
    return self._job_output

  @property
  def root(self) -> Optional[Peer]:
    return self._root

  def on(self, kind: str, handler: RequestHandler) -> None:
    if kind in self._handlers:
      raise ValueError(f'kind {kind!r} already has a handler')
    self._handlers[kind] = handler

  @contextlib.asynccontextmanager
  async def request_channel(self) -> AsyncGenerator[Provisioned]:
    events = _RequestChannel(self)
    provisioned = await self.runtime.provision(events)
    events.peer = provisioned.channel
    try:
      yield provisioned
    finally:
      await self.runtime.close(provisioned.channel)

  def deliver(self, peer: Peer, message: Message) -> None:
    delivered = brotocol.frame_safe_result(message) if message.type == Tag.RESULT else message
    if (
      message.type == Tag.RESULT
      and self._active is not None
      and self._active.message.request_id == message.request_id
    ):
      self._active.answer_owed = False
    self.runtime.send(peer, delivered)

  def reply(self, peer: Peer, payload: dict[str, Any]) -> None:
    self.deliver(
      peer, brotocol.Message(type=Tag.RESULT, payload=payload, request=self._request_id())
    )

  def defer(self, peer: Peer, answer: Awaitable[dict[str, Any]]) -> None:
    request_id = self._request_id()

    async def deliver() -> None:
      try:
        payload = await answer
      except Exception as error:
        log.exception('broker dispatcher: deferred request %s failed', request_id)
        payload = {
          'outcome': 'denied',
          'error': f'deferred request failed: {type(error).__name__}: {error}',
        }
      self.deliver(peer, brotocol.Message(type=Tag.RESULT, payload=payload, request=request_id))

    self._track_request(deliver())

  def continue_after[T](
    self,
    peer: Peer,
    prepare: Callable[[], Awaitable[T]],
    resume: Callable[[T], None],
    *,
    opening: str | None = None,
  ) -> None:
    message = self._active_message()
    request_id = message.request_id

    parent = self.workers[peer] if opening is not None else None

    async def finish() -> None:
      try:
        result = await prepare()
      except Exception as error:
        if opening is None or request_id in self._preparing:
          self._preparing.pop(request_id, None)
          self._handler_failed(peer, message, error)
        return
      if opening is None or self._preparing.pop(request_id, None) is not None:
        self._invoke(peer, message, lambda: resume(result))

    task = self._track_request(finish())
    if opening is not None and parent is not None:
      self._preparing[request_id] = _Opening(parent, peer, message, opening, task)

      def forget(finished: asyncio.Task[None]) -> None:
        retained = self._preparing.get(request_id)
        if retained is not None and retained.task is finished:
          self._preparing.pop(request_id)

      task.add_done_callback(forget)

  def _end_opening(self, mission: str, reason: str) -> None:
    opening = self._preparing.pop(mission)
    result = brotocol.result(mission, 'failed', detail={'reason': reason})
    self.journal.end_opening(
      opening.message, opening.parent, opening.owner, opening.type, result.payload
    )
    opening.task.cancel()
    if self.workers.get(opening.owner) == opening.parent:
      self.deliver(opening.owner, result)

  def _orphan_openings(self, parent: str) -> None:
    for mission, opening in tuple(self._preparing.items()):
      if opening.parent == parent:
        self._end_opening(mission, 'orphaned')

  def accepting(self, mission: str) -> bool:
    supervisor = self._supervisor_for(mission)
    return (
      mission in self.live
      and not self.draining(mission)
      and (supervisor is not None and not supervisor.ending)
    )

  def deny(self, peer: Peer, error: str, *, type: Optional[str] = None) -> None:
    """Refuse worker-backed work and record the denial through the journal."""
    message = self._active_message()
    parent = self.workers.get(peer)
    self.journal.deny(
      message.request_id, message.kind, parent, peer, message.args, error, type=type
    )
    log.warning('broker dispatcher: denied request %s: %s', message.request_id, error)
    self.deliver(peer, brotocol.result(message.request_id, 'denied', error=error))

  def spawn(
    self,
    launch: LaunchSpec,
    spawner: Spawner,
    owner: Peer,
    *,
    type: str,
    talk: Talk,
    timeout: Optional[float],
    grace_period: float,
  ) -> None:
    supervisor = SpawnedSupervisor(
      self.runtime,
      self._supervisor_events,
      self._request_id(),
      launch,
      spawner,
      talk=talk,
      timeout=timeout,
      grace_period=grace_period,
      schedule=self._schedule,
    )
    record = self._supervise(supervisor, owner, type=type, talk=talk)
    if record is not None:
      self._deliver_record(record, brotocol.mark(record.mission_id, 'accepted'))

  def job(
    self,
    command: CommandJob,
    owner: Peer,
    *,
    type: str,
    timeout: Optional[float],
    grace_period: float,
  ) -> None:
    supervisor = JobSupervisor(
      self.runtime,
      self._supervisor_events,
      self._request_id(),
      command,
      self.job_output,
      self,
      owner,
      timeout=timeout,
      grace_period=grace_period,
      schedule=self._schedule,
    )
    record = self._supervise(supervisor, owner, type=type, talk=EMPTY_TALK)
    if record is not None:
      self._deliver_record(record, brotocol.mark(record.mission_id, 'accepted'))

  def expect(
    self,
    owner: Peer,
    *,
    type: str,
    talk: Talk,
    ready: Callable[[Provisioned], None],
  ) -> None:
    supervisor = ExpectedSupervisor(
      self.runtime, self._supervisor_events, self._request_id(), ready
    )
    self._supervise(supervisor, owner, type=type, talk=talk)

  @contextlib.contextmanager
  def _as_active(self, message: Message) -> Generator[_Invocation]:
    previous = self._active
    invocation = _Invocation(message)
    self._active = invocation
    try:
      yield invocation
    finally:
      self._active = previous

  def invoke(self, peer: Peer, message: Message) -> None:
    self._invoke(peer, message, lambda: self._handlers[message.kind](self, peer, message))

  def _invoke(self, peer: Peer, message: Message, handler: Callable[[], None]) -> None:
    with self._as_active(message) as invocation:
      try:
        handler()
      except Exception as error:
        if invocation.answer_owed:
          self._handler_failed(peer, message, error)
        else:
          log.exception('broker dispatcher: handler failed after answering %s', message.request_id)

  def _handler_failed(self, peer: Peer, message: Message, error: Exception) -> None:
    log.exception(
      'broker dispatcher: the %r handler failed on request %s', message.kind, message.request_id
    )
    self._wire_deny(
      peer,
      message.request_id,
      f'internal error in the {message.kind!r} handler: {type(error).__name__}: {error}',
    )

  def on_message(self, peer: Peer, message: Message) -> None:
    if message.type == Tag.REQUEST:
      self._on_request(peer, message)
      return
    if message.type == Tag.MESSAGE:
      self._on_chat_message(peer, message)
      return
    mission_id = self.workers.get(peer)
    worker_mission = message.request_id
    if mission_id is None or worker_mission != mission_id:
      self._refuse(peer, message, 'no matching worker mission')
      return
    record = self.live.get(worker_mission)
    if record is None:
      self._refuse(peer, message, 'no live mission')
      return
    self._on_worker_answer(record, peer, message, from_supervisor=False)

  def _on_bound(self, supervisor: Supervisor, worker: Peer) -> None:
    record = self.live.get(supervisor.mission)
    if record is None:
      return
    self.journal.bind(record, worker)
    self.workers[worker] = supervisor.mission
    if supervisor is self._root_supervisor:
      self._root = worker

  def _on_ready(self, supervisor: Supervisor) -> None:
    record = self.live.get(supervisor.mission)
    if record is not None:
      self._deliver_record(record, brotocol.mark(record.mission_id, 'accepted'))

  def _on_supervisor_message(
    self, supervisor: Supervisor, message: Message, *, from_supervisor: bool
  ) -> None:
    peer = supervisor.peer
    if peer is None:
      raise RuntimeError(f'supervisor for mission {supervisor.mission} emitted before binding')
    if message.type == Tag.REQUEST and not from_supervisor:
      self._on_request(peer, message)
      return
    if message.type == Tag.MESSAGE and not from_supervisor:
      self._on_chat_message(peer, message)
      return
    record = self.live.get(supervisor.mission)
    if record is None:
      return
    self._on_worker_answer(record, peer, message, from_supervisor=from_supervisor)

  def _on_death(self, supervisor: Supervisor, report: DeathReport) -> None:
    record = self.live.get(supervisor.mission)
    if record is not None:
      detail: dict[str, Any] = {'reason': report.reason}
      if report.exit_code is not None:
        detail['exit_code'] = report.exit_code
      if report.output_tail is not None:
        detail['output_tail'] = report.output_tail
      message = brotocol.result(supervisor.mission, 'failed', error=report.error, detail=detail)
      self._end(record, message)
    retained = self.journal.records.get(supervisor.mission)
    if retained is not None and retained.terminal:
      self.journal.settle(retained)
    if supervisor.peer is not None:
      self.workers.pop(supervisor.peer, None)
      if supervisor is not self._root_supervisor:
        self._orphan(supervisor.peer)
    self._retire(supervisor)
    if (
      supervisor is self._root_supervisor
      and self._root_exit is not None
      and not self._root_exit.done()
    ):
      self._root_exit.set_result(report.exit_code if report.exit_code is not None else 1)

  async def run(
    self,
    root: LaunchSpec,
    spawner: Spawner,
    *,
    type: str,
    grace_period: float,
    end_on_sigterm: bool = False,
    lifetime: Lifetime | None = None,
    timeout: float | None = None,
  ) -> int:
    """supervise `root` until it exits and answer its exit code.

    `end_on_sigterm` is for the caller that owns the process: the run then holds
    SIGTERM until its teardown is over, ending on the signal the way it ends on
    the root's exit instead of dying to it, and leaves the default disposition
    behind. Only the main thread can take it.
    """
    loop = asyncio.get_running_loop()
    self._root_exit = loop.create_future()
    async with (
      _ended_by_signal(loop, self._root_exit, enabled=end_on_sigterm),
      self._runtime_lifetime(),
      lifetime(self) if lifetime is not None else contextlib.nullcontext(),
    ):
      mission_id = lulid()
      record = self.journal.open(mission_id, 'root', None, None, {}, type=type, talk=EMPTY_TALK)
      self.live[mission_id] = record
      root_supervisor = SpawnedSupervisor(
        self.runtime,
        self._supervisor_events,
        mission_id,
        root,
        spawner,
        talk=EMPTY_TALK,
        timeout=timeout,
        grace_period=grace_period,
        launch_timeout=None,
        schedule=self._schedule,
      )
      self._root_supervisor = root_supervisor
      self._start_supervisor(root_supervisor)
      return await self._root_exit

  @contextlib.asynccontextmanager
  async def _runtime_lifetime(self) -> AsyncGenerator[None]:
    serve_task = asyncio.create_task(self.runtime.serve())
    await asyncio.sleep(0)
    try:
      yield
    finally:
      await self._teardown()
      serve_task.cancel()
      await asyncio.gather(serve_task, return_exceptions=True)

  def stop(self) -> None:
    if self._root_exit is not None and not self._root_exit.done():
      self._root_exit.set_result(0)

  def _on_request(self, peer: Peer, message: Message) -> None:
    if message.request_id in self._preparing or self.journal.knows(message.request_id):
      self._wire_deny(peer, message.request_id, f'request id {message.request_id} already exists')
      return
    handler = self._handlers.get(message.kind)
    if handler is None:
      self._wire_deny(peer, message.request_id, f'unknown kind {message.kind!r}')
      return
    self.invoke(peer, message)

  def _on_chat_message(self, peer: Peer, message: Message) -> None:
    self._route_chat(peer, message)

  def _route_chat(self, peer: Peer, message: Message) -> tuple[Optional[int], Optional[str]]:
    """journal and deliver one chat message from either end of its live mission;
    the sequence it is journaled at, or the reason it is refused."""
    record = self.live.get(message.request_id)
    if record is None:
      reason = 'no live mission'
      self._refuse(peer, message, reason)
      return None, reason
    sender: Optional[End]
    if peer == record.owner:
      sender = 'owner'
    elif peer == record.worker:
      sender = 'worker'
    else:
      sender = None
    if sender is None:
      reason = 'peer is not an end of the mission'
      self._refuse(peer, message, reason)
      return None, reason
    refusal = oversized_message(message.payload)
    if refusal is None and not brotocol.message_allowed(record.talk, sender, message):
      refusal = f'{sender} lacks the talk right for this message'
    if refusal is not None:
      self._refuse(peer, message, refusal)
      self.journal.refused(record, sender, message, refusal)
      return None, refusal
    sequence = self.journal.message(record, sender, message)
    receiver = record.worker if sender == 'owner' else record.owner
    if receiver is None:
      log.warning(
        'broker dispatcher: dropping %r on mission %s with no receiver',
        message.type,
        record.mission_id,
      )
      return sequence, None
    self.deliver(receiver, message)
    return sequence, None

  def chat(self, peer: Peer, message: Message) -> None:
    """route the chat message a `chat` request carries, and answer with the
    sequence it is journaled at or the reason it is refused."""
    try:
      carried = _carried_chat(message.args)
    except brotocol.ProtocolError as error:
      self.reply(peer, {'outcome': 'denied', 'error': str(error)})
      return
    sequence, refusal = self._route_chat(peer, carried)
    if refusal is not None:
      self.reply(peer, {'outcome': 'denied', 'error': refusal})
      return
    self.reply(peer, {'outcome': 'ok', 'value': {'seq': sequence}})

  def _on_worker_answer(
    self, record: Record, peer: Peer, message: Message, *, from_supervisor: bool
  ) -> None:
    if message.type == Tag.MARK:
      transition = message.payload['transition']
      if transition == 'trail' and not from_supervisor:
        trail_id = message.payload.get('trail_id')
        if (
          not isinstance(trail_id, str)
          or len(trail_id) == 0
          or not self.journal.trail(record, trail_id)
        ):
          self._refuse(peer, message, 'invalid or duplicate trail mark')
          return
      elif transition == 'started' and from_supervisor:
        if not self.journal.started(record):
          self._refuse(peer, message, 'duplicate started mark')
          return
      elif transition == 'listening' and not from_supervisor:
        if not self.journal.listening(record):
          return
      else:
        self._refuse(peer, message, 'wrong mark origin')
        return
      self._deliver_record(record, message)
      return
    if message.type == Tag.RESULT:
      supervisor = self._supervisor_for(record.mission_id)
      if not from_supervisor and supervisor is not None and supervisor.ending:
        self._refuse(peer, message, 'the mission is ending; its reap owns the terminal')
        return
      self._end(record, message)
      return
    self._refuse(peer, message, 'unsupported worker message')

  def _end(self, record: Record, message: Message) -> None:
    supervisor = self._supervisor_for(record.mission_id)
    if supervisor is not None:
      supervisor.settle()
    self._deliver_record(record, message)
    self.journal.end(record, message.payload)
    self.live.pop(record.mission_id, None)
    self._orphan_openings(record.mission_id)

  def _deliver_record(self, record: Record, message: Message) -> None:
    if record.owner is not None and record.owner in self.workers:
      self.deliver(record.owner, message)

  def _supervise(
    self, supervisor: Supervisor, owner: Peer, *, type: str, talk: Talk
  ) -> Record | None:
    """open the request's record under `supervisor`, which answers it from here on."""
    invocation = self._active_invocation()
    message = invocation.message
    parent = self.workers.get(owner)
    if parent is None:
      raise RuntimeError(f'cannot open mission for unattributed peer {owner}')
    if self.draining(parent):
      self.deny(owner, 'the owner is shutting down', type=type)
      return None
    record = self.journal.open(
      message.request_id, message.kind, parent, owner, message.args, type=type, talk=talk
    )
    self.live[record.mission_id] = record
    try:
      self._start_supervisor(supervisor)
    except Exception as error:
      self._end(
        record,
        brotocol.result(record.mission_id, 'failed', error=str(error), detail={'reason': 'launch'}),
      )
      self.journal.settle(record)
      raise
    invocation.answer_owed = False
    return record

  def draining(self, mission_id: str) -> bool:
    return bool(self._draining) and (
      mission_id in self._draining
      or not self._draining.isdisjoint(self.journal.ancestry(mission_id))
    )

  def drain(self, peer: Peer, message: Message) -> None:
    """Freeze starts before the owner lists its live work, then reap that subtree."""
    mission_id = self.workers.get(peer)
    if mission_id is None:
      self.reply(peer, {'outcome': 'denied', 'error': 'drain requires a worker channel'})
    elif message.args == {'prepare': True} and message.args['prepare'] is True:
      active = mission_id in self.live
      if active:
        self._draining.add(mission_id)
      self.reply(peer, {'outcome': 'ok', 'value': {'active': active}})
    elif message.args:
      self.reply(peer, {'outcome': 'denied', 'error': 'drain accepts only prepare: true'})
    elif mission_id not in self._draining:
      self.reply(peer, {'outcome': 'denied', 'error': 'drain was not prepared'})
    else:
      self.defer(peer, self._drain_children(mission_id))

  async def _drain_children(self, mission_id: str) -> dict[str, Any]:
    stages: dict[int, list[Supervisor]] = {}
    for supervisor in self._supervisors:
      ancestors = self.journal.ancestry(supervisor.mission)
      if mission_id in ancestors:
        stages.setdefault(ancestors.index(mission_id), []).append(supervisor)
    # A descendant may be inside its parent's container and need it to flush its state.
    for depth in sorted(stages, reverse=True):
      supervisors = stages[depth]
      for supervisor in supervisors:
        supervisor.end('detached' if isinstance(supervisor, ExpectedSupervisor) else 'killed')
      while not self._supervisors.isdisjoint(supervisors):
        await self._supervisor_reaped.wait()
    return {'outcome': 'ok'}

  def _start_supervisor(self, supervisor: Supervisor) -> None:
    supervisor.begin()
    self._supervisors.add(supervisor)

  def _orphan(self, owner: Peer) -> None:
    for record in [entry for entry in self.live.values() if entry.owner == owner]:
      self._require_supervisor(record).end('orphaned')

  def _require_supervisor(self, record: Record) -> Supervisor:
    supervisor = self._supervisor_for(record.mission_id)
    if supervisor is None:
      raise RuntimeError(f'live mission {record.mission_id} has no supervisor')
    return supervisor

  def _retire(self, supervisor: Supervisor) -> None:
    self._supervisors.discard(supervisor)
    reaped, self._supervisor_reaped = self._supervisor_reaped, asyncio.Event()
    reaped.set()
    task = asyncio.create_task(supervisor.stop())
    self._retirement_tasks.add(task)
    task.add_done_callback(self._retirement_tasks.discard)
    task.add_done_callback(self._report_task)

  async def _teardown(self) -> None:
    for record in list(self.live.values()):
      supervisor = self._supervisor_for(record.mission_id)
      detached = isinstance(supervisor, ExpectedSupervisor)
      outcome = 'detached' if detached else 'killed'
      payload = {'outcome': 'failed', 'detail': {'reason': outcome}}
      self.journal.end(record, payload, outcome=outcome, reason=outcome)
      self.live.pop(record.mission_id, None)
      self._orphan_openings(record.mission_id)
    tasks = list(self._request_tasks)
    for task in tasks:
      task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    supervisors = list(self._supervisors)
    await asyncio.gather(*(supervisor.stop() for supervisor in supervisors), return_exceptions=True)
    self._supervisors.clear()
    retirements = list(self._retirement_tasks)
    await asyncio.gather(*retirements, return_exceptions=True)
    self._retirement_tasks.clear()
    self.workers.clear()
    await self.runtime.stop()

  def _supervisor_for(self, mission_id: str) -> Optional[Supervisor]:
    return next(
      (supervisor for supervisor in self._supervisors if supervisor.mission == mission_id), None
    )

  def _wire_deny(self, peer: Peer, mission_id: str, error: str) -> None:
    log.warning('broker dispatcher: denied request %s: %s', mission_id, error)
    self.deliver(peer, brotocol.result(mission_id, 'denied', error=error))

  @staticmethod
  def _refuse(peer: Peer, message: Message, reason: str) -> None:
    log.warning('broker dispatcher: refused %r from peer %s (%s)', message.type, peer, reason)

  def _request_id(self) -> str:
    return self._active_message().request_id

  def _active_message(self) -> Message:
    return self._active_invocation().message

  def _active_invocation(self) -> _Invocation:
    if self._active is None:
      raise RuntimeError('handler primitive called outside a request handler')
    return self._active

  def _track_request(self, coroutine) -> asyncio.Task[None]:
    self._active_invocation().answer_owed = False
    task = asyncio.create_task(coroutine)
    self._request_tasks.add(task)
    task.add_done_callback(self._request_tasks.discard)
    task.add_done_callback(self._report_task)
    return task

  @staticmethod
  def _report_task(task: asyncio.Task) -> None:
    if task.cancelled():
      return
    error = task.exception()
    if error is not None:
      log.warning('broker dispatcher background task failed: %r', error)

  def query(self, peer: Peer, message: Message) -> None:
    args = message.args
    error = _validate_query(args)
    if error is not None:
      self.reply(peer, {'outcome': 'denied', 'error': error})
      return
    mission_id = args.get('id')
    if mission_id is None:
      try:
        value = self._listing_value(peer, message.request_id, args.get('cursor'))
      except ValueError as error:
        self.reply(peer, {'outcome': 'denied', 'error': str(error)})
        return
      self.reply(peer, {'outcome': 'ok', 'value': value})
      return
    view = self._query_view(peer, mission_id)
    if view is None:
      self.reply(peer, {'outcome': 'denied', 'error': f'unknown mission id {mission_id!r}'})
      return
    wait = min(float(args.get('wait', 0)), MAX_WAIT_SECONDS)
    since = args.get('since')
    wait_for_settlement = args.get('settled', False)
    record = self.journal.records.get(mission_id)
    pending = record is not None and (
      not record.settled
      if wait_for_settlement
      else not record.terminal and (since is None or record.chat_seq <= since)
    )
    if wait > 0 and pending:
      self._track_request(
        self._wait_query(
          peer,
          message.request_id,
          mission_id,
          wait,
          since,
          wait_for_settlement,
        )
      )
      return
    self.deliver(peer, self._query_message(message.request_id, view))

  def _listing_value(self, peer: Peer, request_id: str, cursor: Optional[str]) -> dict[str, Any]:
    records = self.journal.visible_records(peer, self.workers)
    if cursor is not None:
      position = _decode_query_cursor(cursor)
      records = [record for record in records if listing_position(record) > position]
    return brotocol.frame_page(
      request_id,
      'missions',
      [record.view() for record in records],
      lambda count: _encode_query_cursor(records[count - 1]),
    )

  async def _wait_query(
    self,
    peer: Peer,
    request_id: str,
    target_mission: str,
    wait: float,
    since: Optional[int],
    wait_for_settlement: bool,
  ) -> None:
    deadline = asyncio.get_running_loop().time() + wait
    while True:
      record = self.journal.records.get(target_mission)
      complete = record is not None and (
        record.settled
        if wait_for_settlement
        else record.terminal or (since is not None and record.chat_seq > since)
      )
      if record is None or complete:
        break
      remaining = deadline - asyncio.get_running_loop().time()
      if remaining <= 0:
        break
      changed = self.journal.change_event()
      try:
        await asyncio.wait_for(changed.wait(), remaining)
      except TimeoutError:
        break
    view = self._query_view(peer, target_mission)
    if view is None:
      self.deliver(
        peer,
        brotocol.result(request_id, 'denied', error=f'unknown mission id {target_mission!r}'),
      )
      return
    self.deliver(peer, self._query_message(request_id, view))

  @staticmethod
  def _query_message(request_id: str, view: dict[str, Any]) -> Message:
    message = brotocol.result(request_id, 'ok', value={'mission': view})
    if len(message.to_bytes()) <= MAX_FRAME_BYTES:
      return message
    messages = view.get('messages')
    if not isinstance(messages, list):
      raise RuntimeError('an oversized by-id journal view carries no message tail')
    droppable = [index for index, entry in enumerate(messages) if entry.get('pending') is not True]

    def fit_tail(candidate: dict[str, Any]) -> Optional[Message]:
      message = brotocol.result(request_id, 'ok', value={'mission': candidate})
      if len(message.to_bytes()) <= MAX_FRAME_BYTES:
        return message
      bounded = {**candidate, 'messages_truncated': True}
      for count in range(1, len(droppable) + 1):
        dropped = set(droppable[:count])
        bounded['messages'] = [
          entry for index, entry in enumerate(messages) if index not in dropped
        ]
        message = brotocol.result(request_id, 'ok', value={'mission': bounded})
        if len(message.to_bytes()) <= MAX_FRAME_BYTES:
          return message
      return None

    message = fit_tail(view)
    if message is not None:
      return message
    if 'result' in view:
      result_evicted = {**view, 'result_evicted': True}
      result_evicted.pop('result')
      message = fit_tail(result_evicted)
      if message is not None:
        return message
    raise RuntimeError('one journal record exceeds the query response frame')

  def events(self, peer: Peer, message: Message) -> None:
    args = message.args
    error = _validate_events(args)
    if error is not None:
      self.reply(peer, {'outcome': 'denied', 'error': error})
      return
    if 'after' not in args and 'wait' not in args:
      heads = {
        'head': self.journal.head,
        'visible_head': self.journal.visible_head(peer, self.workers),
      }
      self.reply(peer, {'outcome': 'ok', 'value': {**heads, 'events': []}})
      return
    after = int(args.get('after', self.journal.head))
    try:
      head, events = self.journal.events_after(after, peer, self.workers)
    except ValueError as gap:
      self.reply(peer, {'outcome': 'denied', 'error': str(gap)})
      return
    wait = min(float(args.get('wait', 0)), MAX_WAIT_SECONDS)
    if len(events) == 0 and wait > 0:
      self._track_request(self._wait_events(peer, message.request_id, after, wait))
      return
    self.deliver(peer, self._events_message(message.request_id, head, events))

  async def _wait_events(self, peer: Peer, request_id: str, after: int, wait: float) -> None:
    deadline = asyncio.get_running_loop().time() + wait
    while True:
      try:
        head, events = self.journal.events_after(after, peer, self.workers)
      except ValueError as gap:
        self.deliver(peer, brotocol.result(request_id, 'denied', error=str(gap)))
        return
      if len(events) > 0:
        break
      remaining = deadline - asyncio.get_running_loop().time()
      if remaining <= 0:
        break
      changed = self.journal.change_event()
      try:
        await asyncio.wait_for(changed.wait(), remaining)
      except TimeoutError:
        break
    self.deliver(peer, self._events_message(request_id, head, events))

  @staticmethod
  def _events_message(request_id: str, head: int, events: list[dict[str, Any]]) -> Message:
    selected: list[dict[str, Any]] = []
    for event in events:
      message = brotocol.result(
        request_id,
        'ok',
        value={'head': head, 'events': [*selected, event]},
      )
      if len(message.to_bytes()) > MAX_FRAME_BYTES:
        break
      selected.append(event)
    if len(selected) == 0 and len(events) > 0:
      raise RuntimeError('one journal event exceeds the events response frame')
    return brotocol.result(request_id, 'ok', value={'head': head, 'events': selected})

  def cancel(self, peer: Peer, message: Message) -> None:
    args = message.args
    error = _validate_cancel(args)
    if error is not None:
      self.reply(peer, {'outcome': 'denied', 'error': error})
      return
    mission_id = args['id']
    preparing = self._preparing.get(mission_id)
    if preparing is not None and preparing.owner == peer:
      self._end_opening(mission_id, 'cancelled')
      self.reply(peer, {'outcome': 'ok'})
      return
    record = self.live.get(mission_id)
    if record is None or record.owner != peer:
      self.reply(
        peer,
        {'outcome': 'denied', 'error': f'no live mission {mission_id!r} owned by this peer'},
      )
      return
    self._require_supervisor(record).end('cancelled')
    self.reply(peer, {'outcome': 'ok'})

  def _query_view(self, peer: Peer, mission_id: str) -> Optional[dict[str, Any]]:
    record = self.journal.records.get(mission_id)
    if record is not None:
      if not self.journal.visible_by_id(peer, record, self.workers):
        return None
      return record.view(include_result=True, include_messages=True)
    view = self.journal.evicted_view(mission_id)
    if view is None:
      return None
    probe = Record(mission_id, view['kind'], None, view['parent'], None, {}, EMPTY_TALK)
    return view if self.journal.visible(peer, probe, self.workers) else None


class Broker:
  def __init__(
    self,
    transport: ServerTransport,
    *,
    job_output: Optional[JobOutput] = None,
    journal: Journal | None = None,
  ):
    self._dispatcher = Dispatcher(job_output=job_output, journal=journal)
    self._dispatcher.bind(Runtime(transport))
    self._dispatcher.on(QUERY, query_handler)
    self._dispatcher.on(EVENTS, events_handler)
    self._dispatcher.on(CANCEL, cancel_handler)
    self._dispatcher.on(CHAT, chat_handler)
    self._dispatcher.on(DRAIN, drain_handler)

  @property
  def journal(self) -> Journal:
    return self._dispatcher.journal

  def subscribe(self, subscriber: Subscriber) -> None:
    self.journal.subscribe(subscriber)

  def on(self, kind: str, handler: RequestHandler) -> None:
    self._dispatcher.on(kind, handler)

  def run(
    self,
    root: LaunchSpec,
    spawner: Spawner,
    *,
    type: str,
    grace_period: float,
    end_on_sigterm: bool = False,
    lifetime: Lifetime | None = None,
    timeout: float | None = None,
  ) -> int:
    return asyncio.run(
      self._dispatcher.run(
        root,
        spawner,
        type=type,
        grace_period=grace_period,
        end_on_sigterm=end_on_sigterm,
        lifetime=lifetime,
        timeout=timeout,
      )
    )

  def stop(self) -> None:
    self._dispatcher.stop()


# the exit code of a run ended by SIGTERM: the shell's convention for a process
# the signal killed, since the run reports it in the signal's place
TERMINATED_EXIT_CODE = 128 + signal.SIGTERM


@contextlib.asynccontextmanager
async def _ended_by_signal(
  loop: asyncio.AbstractEventLoop, root_exit: 'asyncio.Future[int]', *, enabled: bool
) -> AsyncGenerator[None]:
  """end the run on SIGTERM rather than dying to it, so the teardown that
  follows the root's exit reaches every supervisor the run started.

  Entered outside the runtime lifetime, so the handler stays armed through the
  teardown: a repeated signal while supervisors are still ending workers is held
  rather than left to kill the process around them.
  """
  if not enabled:
    yield
    return

  def end() -> None:
    if root_exit.done():
      log.warning('broker root: SIGTERM again; still tearing down supervised workers')
      return
    log.warning('broker root: SIGTERM; ending the run and tearing down supervised workers')
    root_exit.set_result(TERMINATED_EXIT_CODE)

  loop.add_signal_handler(signal.SIGTERM, end)
  try:
    yield
  finally:
    loop.remove_signal_handler(signal.SIGTERM)


def ping_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.reply(peer, {'outcome': 'ok', 'value': message.args})


def query_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.query(peer, message)


def events_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.events(peer, message)


def cancel_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.cancel(peer, message)


def drain_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.drain(peer, message)


def chat_handler(context: Dispatcher, peer: Peer, message: Message) -> None:
  context.chat(peer, message)


def _carried_chat(args: dict[str, Any]) -> Message:
  """the chat envelope a `chat` request's args describe: its `mission`, `role`
  and `payload`, and the `id` and `reply_to` its role carries."""
  mission_id = args.get('mission')
  role = args.get('role')
  payload = args.get('payload')
  if not isinstance(mission_id, str) or not isinstance(role, str) or not isinstance(payload, dict):
    raise brotocol.ProtocolError('a chat request names its mission, role and payload')
  if set(args) - {'mission', 'role', 'payload', 'id', 'reply_to'}:
    raise brotocol.ProtocolError(f'a chat request carries unknown fields: {sorted(args)}')
  return brotocol.message(
    mission_id,
    cast(brotocol.Role, role),
    payload,
    id=args.get('id'),
    reply_to=args.get('reply_to'),
  )


def spawn_test_handler(
  launch: LaunchSpec, spawner: Spawner, *, timeout: Optional[float], grace_period: float
) -> RequestHandler:
  def handler(context: Dispatcher, peer: Peer, _message: Message) -> None:
    context.spawn(
      launch,
      spawner,
      peer,
      type='test',
      talk=EMPTY_TALK,
      timeout=timeout,
      grace_period=grace_period,
    )

  return handler


def _encode_query_cursor(record: Record) -> str:
  payload = json.dumps(list(listing_position(record)), separators=(',', ':')).encode()
  return base64.urlsafe_b64encode(payload).decode().rstrip('=')


def _decode_query_cursor(cursor: str) -> tuple[bool, int, str]:
  try:
    padding = '=' * (-len(cursor) % 4)
    value = json.loads(base64.urlsafe_b64decode(cursor + padding))
  except (binascii.Error, ValueError) as error:
    raise ValueError('invalid query cursor') from error
  if (
    not isinstance(value, list)
    or len(value) != 3
    or not isinstance(value[0], bool)
    or not isinstance(value[1], int)
    or isinstance(value[1], bool)
    or not isinstance(value[2], str)
  ):
    raise ValueError('invalid query cursor')
  return value[0], value[1], value[2]


def _validate_query(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - {'id', 'wait', 'since', 'settled', 'cursor'})
  if len(unknown) > 0:
    return f'unknown query field(s): {", ".join(unknown)}'
  mission_id = args.get('id')
  if mission_id is not None:
    error = _identifier_error("query 'id'", mission_id)
    if error is not None:
      return error
  cursor = args.get('cursor')
  if cursor is not None and (not isinstance(cursor, str) or len(cursor) == 0):
    return "query 'cursor' must be a non-empty string"
  wait = args.get('wait')
  if wait is not None and (
    not isinstance(wait, (int, float)) or isinstance(wait, bool) or wait < 0
  ):
    return "query 'wait' must be a non-negative number of seconds"
  if wait is not None and mission_id is None:
    return "query 'wait' requires 'id'"
  since = args.get('since')
  if since is not None and (not isinstance(since, int) or isinstance(since, bool) or since < 0):
    return "query 'since' must be a non-negative integer"
  if since is not None and mission_id is None:
    return "query 'since' requires 'id'"
  settled = args.get('settled')
  if settled is not None and not isinstance(settled, bool):
    return "query 'settled' must be a boolean"
  if settled is not None and mission_id is None:
    return "query 'settled' requires 'id'"
  if cursor is not None and (
    mission_id is not None or wait is not None or since is not None or settled is not None
  ):
    return "query 'cursor' does not combine with 'id', 'wait', 'since', or 'settled'"
  return None


def _validate_cancel(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - {'id'})
  if len(unknown) > 0:
    return f'unknown cancel field(s): {", ".join(unknown)}'
  return _identifier_error("cancel 'id'", args.get('id'))


def _identifier_error(field: str, value: Any) -> Optional[str]:
  if not isinstance(value, str) or len(value) == 0:
    return f'{field} must be a non-empty string'
  if encoded_text_bytes(value) > MAX_IDENTIFIER_BYTES:
    return f'{field} exceeds the protocol identifier bound'
  return None


def _validate_events(args: dict[str, Any]) -> Optional[str]:
  unknown = sorted(set(args) - {'after', 'wait'})
  if len(unknown) > 0:
    return f'unknown events field(s): {", ".join(unknown)}'
  after = args.get('after')
  if after is not None and (not isinstance(after, int) or isinstance(after, bool) or after < 0):
    return "events 'after' must be a non-negative integer"
  wait = args.get('wait')
  if wait is not None and (
    not isinstance(wait, (int, float)) or isinstance(wait, bool) or wait < 0
  ):
    return "events 'wait' must be a non-negative number of seconds"
  return None
