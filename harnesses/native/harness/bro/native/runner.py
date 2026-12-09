"""the bro-native engine: runs a bro declaration as an in-process LLM loop."""

import os
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import TracebackType
from typing import Optional, Self

from bro import brash_policy, results, summon, turn_end, watch_delivery, watches
from bro.base import log
from bro.base.offload import off_loop
from bro.bro import AnswerDelivered, BaseBro, BroRaised
from bro.llm.llm import Recipe
from bro.llm.observer import (
  InterimAssistantTextEvent,
  NullObserver,
  Observer,
  TurnCompletedEvent,
  TurnFailedEvent,
  TurnRefusedEvent,
  TurnStartedEvent,
)
from bro.llm.resolved import IN_PROCESS_SOURCE, ResolvedRecipe
from bro.llm.tracker import EndReason, NullTracker, ToolStepSource, Tracker
from bro.llm.wire import SystemPrompt, Text, UserMessage
from bro.monitor import session_dir
from bro.native import loop
from bro.native.harness import BRO
from bro.native.jobs import Registry
from bro.native.llm import LLM
from bro.native.run_log import RunLog
from bro.native.wake_queue import WakeQueue
from bro.run_lifecycle import RunLifecycle

_WATCH_POLL_SECONDS = 0.1


def _observer_scope(observer: Observer) -> AbstractContextManager[Observer]:
  if isinstance(observer, AbstractContextManager):
    return observer
  return nullcontext(observer)


class ForkStartError(ValueError):
  """A deferred fork could not open its continuation."""


class Runner:
  """one bro-native conversation: the LLM it is sent through, the run log it
  writes, and the observer and broker channel it reports through.

  `run()` is the one-shot path and owns its own lifetime; an interactive owner
  keeps the runner's lifetime around the whole conversation and calls `send()`
  per turn. Satisfies `bro.bro.LiveRun`, so the service tools the assembled
  toolset mounts report against this run.
  """

  def __init__(
    self,
    bro: BaseBro,
    recipe: Recipe | ResolvedRecipe,
    *,
    activity_file: Optional[Path] = None,
    run_log: Optional[Path] = None,
  ):
    self.bro = bro
    self.resolved_recipe = (
      recipe if isinstance(recipe, ResolvedRecipe) else ResolvedRecipe(recipe, IN_PROCESS_SOURCE)
    )
    self.activity_file = activity_file
    self.wake_queue = WakeQueue()
    self.registry = Registry(self.wake_queue)
    self._watch_owner: Optional[watches.Owner] = None
    self._result_store: Optional[results.Store] = None
    self._brash_policy: Optional[Path] = None
    self._lifetime_resources: Optional[ExitStack] = None
    self._watch_pump_cancelled = threading.Event()
    self._watch_delivery_lock = threading.Lock()
    self._watch_pump_error: Optional[BaseException] = None
    self._turn_ended = False
    self._silence_clock = turn_end.SilenceClock()
    self._watchdog_gate = threading.Lock()
    self._llm: Optional[LLM] = None
    self._pending_one_shot_fork: Callable[[Runner], LLM] | None = None
    self._conversation: Optional[LLM] = None
    # a bro renders only through an observer its caller passes: an embedding
    # application must not get terminal output, or a display session, it never
    # asked for.
    self._observer: Observer = NullObserver()
    self._tracker: Tracker = NullTracker()
    self._run_log_path = run_log
    self.run_log: Optional[Path] = None
    self._lifetime_active = False
    self._last_end_reason: Optional[EndReason] = None
    self._last_end_detail: Optional[str] = None

  @property
  def recipe(self) -> Recipe:
    return self.resolved_recipe.recipe

  @property
  def current_tool_step_id(self) -> Optional[ToolStepSource]:
    return self._tracker.current_tool_step_id

  @property
  def watch_store(self) -> watches.Store:
    if self._watch_owner is not None:
      return self._watch_owner.store
    return watches.session_store()

  @property
  def result_store(self) -> results.Store:
    if self._result_store is not None:
      return self._result_store
    return results.session_store()

  @property
  def brash_policy(self) -> Optional[Path]:
    """the brash policy this run's job and watch lines start under, written
    when its lifetime starts; None where they run in bash."""
    if not self._lifetime_active:
      raise RuntimeError('a run has a brash policy only while its lifetime is active')
    return self._brash_policy

  @contextmanager
  def _watch_pump(self) -> Generator[None, None, None]:
    self._watch_pump_cancelled.clear()
    self._watch_pump_error = None
    thread = threading.Thread(target=self._pump_watch_lines, daemon=True)
    thread.start()
    try:
      yield
    finally:
      self._watch_pump_cancelled.set()
      self.wake_queue.notify()
      thread.join()

  def _pump_watch_lines(self) -> None:
    beat_deadline = None
    try:
      while not self._watch_pump_cancelled.is_set():
        store = self.watch_store
        with self._watch_delivery_lock:
          batch = store.take()
          if batch is not None:
            self.deliver(watch_delivery.deliver(batch, self.result_store).text)
        # a beat moves when a watch's stall falls due, which an idle wait's deadline must follow
        current = store.next_beat_deadline()
        if current != beat_deadline:
          beat_deadline = current
          self.wake_queue.notify()
        if batch is None:
          self._watch_pump_cancelled.wait(_WATCH_POLL_SECONDS)
    except BaseException as error:
      self._watch_pump_error = error
      self.wake_queue.post('[notification: native watch delivery failed]')

  def deliver(self, batch: str) -> None:
    self.wake_queue.post(batch)

  @property
  def silence_clock(self) -> turn_end.SilenceClock:
    return self._silence_clock

  def background_work(self) -> tuple[turn_end.BackgroundWork, ...]:
    result = []
    for job in self.registry.values():
      status = job.status()
      if status.state == 'running':
        command = status.command.replace('`', '\\`')
        result.append(
          turn_end.BackgroundWork(
            job.id, f'{status.id} {status.mode} `{command}`', job.last_active()
          )
        )
    return tuple(result)

  def tool_calls_made(self) -> int:
    if self._conversation is None:
      raise RuntimeError('no conversation has started')
    return self._conversation.tool_call_count

  def notify(self, text: str) -> None:
    self.wake_queue.post(text)

  def end(self) -> None:
    self._turn_ended = True

  def _raise_watch_pump_error(self) -> None:
    if self._watch_pump_error is not None:
      raise RuntimeError('native watch delivery failed') from self._watch_pump_error

  def _settle_turn_end(self) -> bool:
    with self._watch_delivery_lock:
      self._raise_watch_pump_error()
      self._turn_ended = False
      if self.wake_queue.has_news():
        return False
      turn_end.settle(self)
      return self._turn_ended

  def _start_refusal(self) -> Optional[str]:
    # the run-start credential gate: the refusal listing every missing secret,
    # or None to start. checked before any machinery (tracker, LLM, live
    # servers) so a missing secret surfaces at start, not mid-run at first use;
    # each surface delivers it per its mode — run() raises and send() returns it.
    missing = self.bro.missing_secrets(BRO, self.recipe)
    if len(missing) == 0:
      return None
    return f'{self.bro.name} cannot start: missing credentials: {", ".join(missing)}'

  def _start(
    self,
    input: str,
    *,
    interactive: bool,
    hold: str,
    observer: Observer,
    tracker: Optional[Tracker],
    surface: str,
  ) -> tuple[LLM, list[SystemPrompt | UserMessage]]:
    if self.registry.closed:
      self.wake_queue = WakeQueue()
      self.registry = Registry(self.wake_queue)
    self._observer = observer
    self.run_log = None
    self._tracker = tracker if tracker is not None else self._make_tracker()
    llm = self._create_llm(hold=hold)
    self._conversation = llm
    system_prompt, session_at = self.bro.system_prompt_parts_for(
      hold=hold, harness=BRO, interactive=interactive
    )
    self._tracker.start(
      bro=self.bro.name,
      recipe=self.recipe.dump(),
      system_prompt=system_prompt,
      session_at=session_at,
      forked_from=None,
      interactive=interactive,
      surface=surface,
      hold=hold,
    )
    self.run_log = self._tracker.path if isinstance(self._tracker, RunLog) else None
    messages = [
      SystemPrompt(system_prompt),
      UserMessage((Text(input),)),
    ]
    return llm, messages

  def __enter__(self) -> Self:
    if self._lifetime_active:
      raise RuntimeError('run lifetime is already active')
    with ExitStack() as resources:
      resources.callback(self.registry.close)
      if session_dir() is None or os.environ.get(watches.OWNER_ENV) is None:
        self._watch_owner = resources.enter_context(
          watches.Owner.temporary(publish_environment=False)
        )
      if session_dir() is None:
        self._result_store = resources.enter_context(results.temporary_store())
      policy_directory = resources.enter_context(tempfile.TemporaryDirectory(prefix='bro-brash-'))
      self._brash_policy = brash_policy.write(Path(policy_directory), self.bro.reach())
      resources.enter_context(self._watch_pump())
      self._lifetime_resources = resources.pop_all()
    self._lifetime_active = True
    self._last_end_reason = None
    self._last_end_detail = None
    return self

  def __exit__(
    self,
    exception_type: Optional[type[BaseException]],
    exception: Optional[BaseException],
    exception_traceback: Optional[TracebackType],
  ) -> bool:
    del exception_type, exception_traceback
    if self._lifetime_active is not True:
      raise RuntimeError('run lifetime is not active')

    reason: EndReason = 'ok'
    detail: Optional[str] = None
    if isinstance(exception, BroRaised):
      reason = 'raised'
      detail = exception.reason
    elif isinstance(exception, AnswerDelivered):
      pass  # a summoned run's clean end: the surface delivers the answer
    elif isinstance(exception, Exception):
      reason = 'error'
      detail = f'{type(exception).__name__}: {exception}'
      self._record_error_step(exception)

    resources = self._lifetime_resources
    if resources is None:
      raise RuntimeError('run lifetime has no resources')
    self._lifetime_resources = None
    self._watch_owner = None
    self._result_store = None
    self._brash_policy = None
    resources.close()
    self.bro.close()
    self._lifetime_active = False
    self._last_end_reason = reason
    self._last_end_detail = detail
    log.verbose('run lifetime ended: %s', reason)
    self._tracker.end(reason, detail=detail)
    return False

  async def run(
    self,
    input: str,
    observer: Optional[Observer] = None,
    tracker: Optional[Tracker] = None,
    request_timeout: Optional[float] = None,
    *,
    surface: str,
    hold: str = 'unattended',
  ) -> str:
    effective_observer = observer if observer is not None else NullObserver()
    with _observer_scope(effective_observer):
      effective_observer.on_event(TurnStartedEvent(input))
      refusal = self._start_refusal()
      if refusal is not None:
        effective_observer.on_event(TurnFailedEvent(refusal))
        raise BroRaised(refusal)
      try:
        if self._pending_one_shot_fork is None:
          llm, messages = self._start(
            input,
            interactive=False,
            hold=hold,
            observer=effective_observer,
            tracker=tracker,
            surface=surface,
          )
        else:
          if tracker is not None:
            raise ValueError('a continued run already has a tracker')
          try:
            llm = self._pending_one_shot_fork(self)
          except (ValueError, OSError) as error:
            raise ForkStartError(str(error)) from error
          self._pending_one_shot_fork = None
          self._conversation = llm
          messages = self._continued_input(llm, input, effective_observer)
      except Exception as error:
        effective_observer.on_event(TurnFailedEvent(str(error)))
        raise
      log.info('run started%s', f' (run log {self.run_log})' if self.run_log is not None else '')
      channel = self._make_channel()
      result: Optional[str] = None
      answered = False
      try:
        with self:
          try:
            result = await self._turns_until_settled(llm, messages, request_timeout=request_timeout)
          except AnswerDelivered as delivered:
            # the `answer` service tool's explicit end: the answer is the result
            result = delivered.answer
            answered = True
          except Exception as error:
            effective_observer.on_event(TurnFailedEvent(str(error)))
            raise
          effective_observer.on_event(TurnCompletedEvent(result))
          return result
      finally:
        if channel is not None:
          if self._last_end_reason is None:
            raise RuntimeError('run lifetime ended without an outcome')
          if self._last_end_reason == 'ok' and summon.summoned() and not answered:
            channel.unanswered()
          else:
            channel_result = result if self._last_end_reason == 'ok' else self._last_end_detail
            channel.completed(channel_result, self._last_end_reason)
          channel.close()

  async def send(
    self,
    message: str,
    observer: Optional[Observer] = None,
    tracker: Optional[Tracker] = None,
    request_timeout: Optional[float] = None,
    *,
    surface: str,
    hold: str = 'guided',
  ) -> str:
    if self._llm is None:
      effective_observer = observer if observer is not None else NullObserver()
      effective_observer.on_event(TurnStartedEvent(message))
      refusal = self._start_refusal()
      if refusal is not None:
        # in-reply report; the LLM stays unbuilt, so a later send re-checks
        effective_observer.on_event(TurnRefusedEvent(refusal))
        return refusal
      try:
        self._llm, messages = self._start(
          message,
          interactive=True,
          hold=hold,
          observer=effective_observer,
          tracker=tracker,
          surface=surface,
        )
      except Exception as error:
        effective_observer.on_event(TurnFailedEvent(str(error)))
        raise
    else:
      messages = self._continued_input(self._llm, message, observer)
      effective_observer = self._observer
      effective_observer.on_event(TurnStartedEvent(message))
    try:
      result = await self._llm.send(messages, request_timeout=request_timeout)
    except AnswerDelivered:
      raise  # a summoned conversation's clean end — the surface delivers it
    except Exception as error:
      effective_observer.on_event(TurnFailedEvent(str(error)))
      raise
    effective_observer.on_event(TurnCompletedEvent(result))
    return result

  def _continued_input(
    self, llm: LLM, message: str, observer: Optional[Observer]
  ) -> list[SystemPrompt | UserMessage]:
    if observer is not None:
      self._observer = llm.observer = observer
    return [UserMessage((Text(message),))]

  async def _turns_until_settled(
    self, llm: LLM, messages: list[SystemPrompt | UserMessage], *, request_timeout: Optional[float]
  ) -> str:
    reply = await llm.send(messages, request_timeout=request_timeout)
    while not await off_loop(self._settle_turn_end):
      self._observer.on_event(InterimAssistantTextEvent(reply))
      await self._idle_until_news()
      reply = await llm.wake(request_timeout=request_timeout)
    return reply

  def wait_for_news(self, cancelled: threading.Event) -> bool:
    """Block for wake queue news or cancellation; background work that falls silent
    and a beating watch that stops post their notices meanwhile, which count as
    news. The deadline is read again whenever the wake queue is notified, as a job
    start does. A notice is published only while `cancelled` is clear, under
    the gate `stand_down_watchdog` waits on."""
    while True:
      seen = self.wake_queue.notifications
      deadline = self._idle_deadline()
      news = self.wake_queue.wait_for_change(deadline, cancelled, seen)
      with self._watchdog_gate:
        if cancelled.is_set() or news:
          return news
        if deadline is None or time.monotonic() < deadline:
          continue
        notices = [turn_end.silence_notice(self, time.monotonic())]
        if self._lifetime_active:
          notices.append(turn_end.failure_notice(self))
        for notice in notices:
          if notice is not None:
            self.wake_queue.post(notice)
        if any(notice is not None for notice in notices):
          return True

  def stand_down_watchdog(self, cancelled: threading.Event) -> None:
    """Cancel a `wait_for_news` and return once it can publish no more: an
    evaluation already past its cancellation check has finished by then."""
    self.wake_queue.cancel(cancelled)
    with self._watchdog_gate:
      pass

  def _idle_deadline(self) -> Optional[float]:
    deadlines = [turn_end.next_silence_expiry(self)]
    if self._lifetime_active:
      deadlines.append(turn_end.next_liveness_expiry(self))
    live = [deadline for deadline in deadlines if deadline is not None]
    return min(live) if len(live) > 0 else None

  async def _idle_until_news(self) -> None:
    with self.wake_queue.waiter() as cancelled:
      await off_loop(self.wait_for_news, cancelled)
    self._raise_watch_pump_error()

  async def wake(self, request_timeout: Optional[float] = None) -> str:
    """Run one interactive turn from pending wake queue news."""
    if self._llm is None:
      raise RuntimeError('cannot wake a conversation before its first turn')
    self._raise_watch_pump_error()
    observer = self._observer
    try:
      result = await self._llm.wake(request_timeout=request_timeout)
    except AnswerDelivered:
      raise
    except Exception as error:
      observer.on_event(TurnFailedEvent(str(error)))
      raise
    observer.on_event(TurnCompletedEvent(result))
    return result

  def _record_error_step(self, error: BaseException) -> None:
    # best-effort: recording the failure must never mask it — the tracker may
    # well be down for the same reason the run is failing.
    try:
      self._tracker.step(
        'error', {'message': str(error), 'traceback': ''.join(traceback.format_exception(error))}
      )
    except Exception as step_error:
      log.warning('failed to record the error step: %s', step_error)

  def _make_tracker(self) -> Tracker:
    return RunLog(self._run_log_path)

  def _make_channel(self) -> Optional[RunLifecycle]:
    return RunLifecycle.from_env()

  def _create_llm(self, *, hold: str) -> LLM:
    return loop.create(
      self.recipe,
      self.wake_queue,
      mcp_servers=self.bro.assemble(harness=BRO, hold=hold, live_run=self),
      observer=self._observer,
      tracker=self._tracker,
      # the LLM publishes cumulative usage under the bro's surface identity (the
      # usage file must be self-describing — an in-process run's RIDE_BRO is the
      # launcher's, not this bro's).
      agent=self.bro.agent,
      activity_file=self.activity_file,
    )
