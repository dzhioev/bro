"""The session watch's handler stack: installed handlers offered each mission
event, top first, before the default rendering.

A handler returns the lines to emit, each waking or quiet, and whether the event
stops there; an event no handler stops reaches the default handler, the session
watch's own rendering. The stack lives in the session's watch store, so it
survives a producer restart and ends with the lifetime."""

import importlib.metadata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Protocol, cast

if TYPE_CHECKING:
  from bro.watches import Store

ENTRY_POINT_GROUP = 'bro.watch_handlers'
DEFAULT_HANDLER = 'default'
# the one-line status a handler may keep in its state directory
STATUS_FILENAME = 'status'


class WatchHandlerError(Exception):
  """A handler cannot be added, removed, or loaded."""


def single_line(text: str) -> bool:
  """Whether `text` fits in one watch line."""
  return '\n' not in text and '\r' not in text


@dataclass(frozen=True)
class WatchLine:
  """One line the session watch emits, and whether it wakes the session."""

  text: str
  wakes: bool

  def __post_init__(self) -> None:
    if not single_line(self.text):
      raise ValueError('a watch line is a single line')


@dataclass(frozen=True)
class OfferedEvent:
  """One mission event as a handler sees it.

  `own` is the mission this session undertakes, `replayed` marks retained chat
  read when the watch armed, and `default` is what the default handler renders
  for the event, empty for an event it shows no line for."""

  event: dict[str, Any]
  own: str
  replayed: bool
  default: tuple[WatchLine, ...]


@dataclass(frozen=True)
class Verdict:
  """A handler's decision on one event: the lines it emits, and whether the
  handlers below it see the event."""

  lines: tuple[WatchLine, ...] = ()
  stop: bool = False


class WatchHandler(Protocol):
  def handle(self, offered: OfferedEvent) -> Verdict: ...


# what a `bro.watch_handlers` entry loads: given the handler's state directory,
# the handler the session watch's producer offers events to
WatchHandlerFactory = Callable[[Path], WatchHandler]


def _entry_points() -> tuple[importlib.metadata.EntryPoint, ...]:
  return tuple(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))


def installed_names() -> tuple[str, ...]:
  """Installed handler names, read without importing their implementations."""
  names: set[str] = set()
  for entry in _entry_points():
    if entry.name == DEFAULT_HANDLER:
      raise WatchHandlerError(f'a watch handler cannot be named {DEFAULT_HANDLER!r}')
    if entry.name in names:
      raise WatchHandlerError(f'duplicate watch handler {entry.name!r}')
    names.add(entry.name)
  return tuple(sorted(names))


def _factory(name: str) -> WatchHandlerFactory:
  if name not in installed_names():
    installed = ', '.join(installed_names()) or '(none)'
    raise WatchHandlerError(
      f'watch handler {name!r} is not installed; installed handlers: {installed}'
    )
  (entry,) = (entry for entry in _entry_points() if entry.name == name)
  loaded = entry.load()
  if not callable(loaded):
    raise WatchHandlerError(f'watch handler entry point {name!r} must load a factory')
  return cast(WatchHandlerFactory, loaded)


def state_directory(store: 'Store', name: str) -> Path:
  """The directory a handler keeps its state in, for its own code to share."""
  directory = store.handler_state_root() / name
  directory.mkdir(parents=True, exist_ok=True)
  return directory


def stack(store: 'Store') -> tuple[str, ...]:
  """The handler stack in force, top first, ending with the default handler."""
  return (*store.handler_stack(), DEFAULT_HANDLER)


def statuses(store: 'Store') -> dict[str, str]:
  """The non-empty one-line statuses the stacked handlers keep, by handler name, top first."""
  found = {}
  for name in store.handler_stack():
    try:
      status = (store.handler_state_root() / name / STATUS_FILENAME).read_text().strip()
    except FileNotFoundError:
      continue
    if '\n' in status:
      raise WatchHandlerError(f'watch handler {name!r} keeps a status of more than one line')
    if len(status) > 0:
      found[name] = status
  return found


def add(store: 'Store', name: str) -> tuple[str, ...]:
  """Put an installed handler on top of the stack; one already on it stays where it is."""
  if name == DEFAULT_HANDLER:
    raise WatchHandlerError(f'the {DEFAULT_HANDLER} handler is always at the bottom of the stack')
  if name not in installed_names():
    installed = ', '.join(installed_names()) or '(none)'
    raise WatchHandlerError(
      f'watch handler {name!r} is not installed; installed handlers: {installed}'
    )
  store.change_handler_stack(lambda current: current if name in current else (name, *current))
  return stack(store)


def remove(store: 'Store', name: str) -> tuple[str, ...]:
  """Take a handler off the stack."""
  if name == DEFAULT_HANDLER:
    raise WatchHandlerError(f'the {DEFAULT_HANDLER} handler cannot be removed')

  def without(current: tuple[str, ...]) -> tuple[str, ...]:
    if name not in current:
      raise WatchHandlerError(f'watch handler {name!r} is not on the stack')
    return tuple(entry for entry in current if entry != name)

  store.change_handler_stack(without)
  return stack(store)


def _one_line(text: str) -> str:
  return ' '.join(text.split())


class Stack:
  """The producer side of the stack: offers each event to the handlers the store
  names, loading each once, and takes a handler that fails off the stack."""

  def __init__(self, store: Optional['Store']):
    self._store = store
    self._loaded: dict[str, WatchHandler] = {}

  def _handler(self, name: str) -> WatchHandler:
    assert self._store is not None
    handler = self._loaded.get(name)
    if handler is None:
      handler = _factory(name)(state_directory(self._store, name))
      self._loaded[name] = handler
    return handler

  def _failed(self, name: str, error: Exception) -> WatchLine:
    assert self._store is not None
    self._loaded.pop(name, None)
    self._store.change_handler_stack(
      lambda current: tuple(entry for entry in current if entry != name)
    )
    return WatchLine(_one_line(f'watch handler {name} failed: {error}; removed'), wakes=True)

  def offer(
    self,
    event: dict[str, Any],
    *,
    own: str,
    replayed: bool,
    default: tuple[WatchLine, ...],
  ) -> list[WatchLine]:
    """The lines one event emits: each stacked handler's in turn, down to the
    one that stops it, then the default rendering if none did."""
    if self._store is None:
      return list(default)
    offered = OfferedEvent(event, own, replayed, default)
    lines: list[WatchLine] = []
    for name in self._store.handler_stack():
      try:
        verdict = self._handler(name).handle(offered)
        if not isinstance(verdict, Verdict) or not all(
          isinstance(line, WatchLine) for line in verdict.lines
        ):
          raise TypeError(f'returned {verdict!r}, not a Verdict of WatchLines')
      except Exception as error:
        # a failing plug-in leaves the stack rather than take the session watch
        # down, or loop a restarted producer into the same failure
        lines.append(self._failed(name, error))
        continue
      lines.extend(verdict.lines)
      if verdict.stop:
        return lines
    lines.extend(default)
    return lines
