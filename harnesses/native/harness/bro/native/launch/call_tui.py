"""Textual application shell embedding the trails conversation view."""

import asyncio
import contextlib
import threading
from contextlib import ExitStack
from datetime import datetime
from typing import ClassVar, Optional

from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Static, TextArea
from textual.worker import Worker, WorkerCancelled, WorkerFailed

from bro.base.offload import off_loop
from bro.bro import AnswerDelivered
from bro.native.launch.call import INTERRUPTED_NOTICE
from bro.native.runner import Runner
from bro.show import format_card
from bro.trails.display import (
  DisplayRecord,
  DisplaySession,
  Error,
  LiveDisplayObserver,
  Notice,
  Origin,
  PresetName,
  preset,
)
from bro.trails.display.textual import TextualRenderer, TrailView

_IDLE_PLACEHOLDER = 'message…'
_BUSY_PLACEHOLDER = 'esc to interrupt…'


class StatsScreen(ModalScreen):
  """Modal showing the bro's info card; dismiss with any key."""

  DEFAULT_CSS = """
  StatsScreen {
    align: center middle;
  }
  StatsScreen > Container {
    width: 80%;
    max-width: 100;
    height: auto;
    max-height: 80%;
    background: $panel;
    border: round $primary;
    padding: 1 2;
  }
  """

  def __init__(self, card: str):
    super().__init__()
    self._card = card

  def compose(self) -> ComposeResult:
    with Container():
      yield Static(self._card, markup=False)

  def on_key(self, event) -> None:
    self.dismiss()


class MessageInput(TextArea):
  """Multi-line field where Enter submits and Shift+Enter inserts a line break."""

  class Submitted(Message):
    def __init__(self, text: str):
      super().__init__()
      self.text = text

  async def _on_key(self, event: events.Key) -> None:
    if event.key == 'enter':
      event.stop()
      event.prevent_default()
      self.post_message(self.Submitted(self.text))
    elif event.key == 'shift+enter':
      event.stop()
      event.prevent_default()
      start, end = self.selection
      self.replace('\n', start, end, maintain_selection_offset=False)


class ChatApp(App):
  CSS = """
  Screen {
    layers: base;
  }
  #history {
    height: 1fr;
    padding: 1 0;
  }
  #input-bar {
    dock: bottom;
    height: auto;
    max-height: 9;
    border: round $primary;
  }
  """

  BINDINGS: ClassVar = [
    Binding('ctrl+d', 'quit', show=False, priority=True),
    Binding('grave_accent', 'show_stats', show=False, priority=True),
    Binding('escape', 'interrupt', show=False, priority=True),
    Binding('ctrl+c', 'interrupt', show=False, priority=True),
  ]

  def __init__(
    self,
    runner: Runner,
    initial: Optional[str],
    history: Optional[list[DisplayRecord]] = None,
    hold: str = 'guided',
    preset_name: PresetName = PresetName.CALL,
  ):
    super().__init__()
    self._runner = runner
    self._initial = initial
    self._hold = hold
    self._history = history if history is not None else []
    self._preset_name = preset_name
    self._turn: Worker | None = None
    self._wake_queue_task: asyncio.Task | None = None
    self._idle = asyncio.Event()
    self._idle.set()
    self._wake_queue_wait: threading.Event | None = None
    self._display_lifetime = ExitStack()
    self._display_session: DisplaySession | None = None
    self._observer: LiveDisplayObserver | None = None
    self._surface_sequence = 0
    # the answer a summoned conversation delivered before exiting; the chat
    # surface relays it to the summoner once the app has ended
    self.delivered: Optional[AnswerDelivered] = None

  def compose(self) -> ComposeResult:
    yield TrailView(id='history')
    yield MessageInput(placeholder=_IDLE_PLACEHOLDER, highlight_cursor_line=False, id='input-bar')

  async def on_mount(self) -> None:
    self.query_one('#input-bar', MessageInput).focus()
    renderer = TextualRenderer(self.query_one('#history', TrailView))
    configuration = preset(self._preset_name, context_label=self._runner.bro.name)
    self._display_session = self._display_lifetime.enter_context(
      DisplaySession(configuration, renderer)
    )
    self._observer = LiveDisplayObserver(
      self._display_session,
      activity_id='turn',
    )
    self._display_session.consume(self._history)
    self._display_session.consume(self._banner_notice())
    self._wake_queue_task = asyncio.create_task(self._watch_wake_queue())
    if self._initial is not None and len(self._initial) > 0:
      self._submit(self._initial)

  async def on_unmount(self) -> None:
    if self._wake_queue_task is not None:
      self._wake_queue_task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await self._wake_queue_task
    self._display_lifetime.close()

  def on_text_selected(self) -> None:
    selected = self.screen.get_selected_text()
    if selected is not None:
      self.copy_to_clipboard(selected)

  def _banner_notice(self) -> Notice:
    from bro.workspace.banner import render_banner

    return Notice(
      key=self._surface_key('banner'),
      origin=Origin.SURFACE,
      timestamp=datetime.now().astimezone().isoformat(),
      content=render_banner(
        plain=False, bro=self._runner.bro.name, resolved_recipe=self._runner.resolved_recipe
      ),
      trusted_visual=True,
    )

  def _surface_key(self, kind: str) -> str:
    sequence = self._surface_sequence
    self._surface_sequence += 1
    return f'surface:{kind}:{sequence}'

  def _submit(self, text: str) -> None:
    self._begin_turn()
    self._turn = self._send_to_bro(text)

  async def on_message_input_submitted(self, event: MessageInput.Submitted) -> None:
    if len(event.text.strip()) == 0 or self._turn is not None:
      return
    self.query_one('#input-bar', MessageInput).clear()
    self._submit(event.text)

  def _begin_turn(self) -> None:
    self._idle.clear()
    if self._wake_queue_wait is not None:
      self._runner.stand_down_watchdog(self._wake_queue_wait)
    field = self.query_one('#input-bar', MessageInput)
    field.placeholder = _BUSY_PLACEHOLDER
    field.disabled = True

  def _end_turn(self) -> None:
    self._turn = None
    field = self.query_one('#input-bar', MessageInput)
    field.disabled = False
    field.placeholder = _IDLE_PLACEHOLDER
    field.focus()
    self._idle.set()
    # the wake queue waiter's deadline predates whatever this turn started
    self._runner.wake_queue.notify()

  async def _watch_wake_queue(self) -> None:
    while True:
      await self._idle.wait()
      with self._runner.wake_queue.waiter() as cancelled:
        self._wake_queue_wait = cancelled
        await off_loop(self._runner.wait_for_news, cancelled)
      self._wake_queue_wait = None
      if not self._idle.is_set() or not self._runner.wake_queue.has_news():
        continue
      self._begin_turn()
      self._turn = self._wake_from_news()

  @work(exclusive=True, group='turn')
  async def _wake_from_news(self) -> None:
    observer = self._observer
    session = self._display_session
    if observer is None or session is None:
      raise RuntimeError('chat display is not mounted')
    try:
      await self._runner.wake()
    except AnswerDelivered as delivered:
      self.delivered = delivered
      self.exit()
      return
    except asyncio.CancelledError:
      if self.is_running:
        observer.close_activity()
        session.consume(
          Notice(
            key=self._surface_key('interruption'),
            origin=Origin.SURFACE,
            timestamp=datetime.now().astimezone().isoformat(),
            content=INTERRUPTED_NOTICE,
            level='interruption',
          )
        )
        self._end_turn()
      raise
    except Exception as error:
      observer.close_activity()
      if not observer.turn_finished:
        session.consume(
          Error(
            key=self._surface_key('error'),
            origin=Origin.SURFACE,
            timestamp=datetime.now().astimezone().isoformat(),
            content=f'{type(error).__name__}: {error}',
          )
        )
      self._end_turn()
      return
    self._end_turn()

  @work(exclusive=True, group='turn')
  async def _send_to_bro(self, text: str) -> None:
    observer = self._observer
    session = self._display_session
    if observer is None or session is None:
      raise RuntimeError('chat display is not mounted')
    try:
      await self._runner.send(text, observer=observer, surface='call', hold=self._hold)
    except AnswerDelivered as delivered:
      # a summoned conversation's clean end: remember the answer for the chat
      # surface to relay and leave the app
      self.delivered = delivered
      self.exit()
      return
    except asyncio.CancelledError:
      if self.is_running:
        observer.close_activity()
        session.consume(
          Notice(
            key=self._surface_key('interruption'),
            origin=Origin.SURFACE,
            timestamp=datetime.now().astimezone().isoformat(),
            content=INTERRUPTED_NOTICE,
            level='interruption',
          )
        )
        self._end_turn()
      raise
    except Exception as error:
      observer.close_activity()
      if not observer.turn_finished:
        session.consume(
          Error(
            key=self._surface_key('error'),
            origin=Origin.SURFACE,
            timestamp=datetime.now().astimezone().isoformat(),
            content=f'{type(error).__name__}: {error}',
          )
        )
      self._end_turn()
      return
    self._end_turn()

  async def action_interrupt(self) -> None:
    await self._interrupt_turn()

  async def action_quit(self) -> None:
    await self._interrupt_turn()
    self._display_lifetime.close()
    await super().action_quit()

  async def _interrupt_turn(self) -> bool:
    worker = self._turn
    if worker is None:
      return False
    worker.cancel()
    with contextlib.suppress(WorkerCancelled, WorkerFailed):
      await worker.wait()
    return True

  async def action_show_stats(self) -> None:
    card = await format_card(self._runner.bro)
    await self.push_screen(StatsScreen(card))
