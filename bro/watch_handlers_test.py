from dataclasses import dataclass, field
from pathlib import Path

import pytest

from bro import watch_handlers, watches
from bro.watch_handlers import OfferedEvent, Verdict, WatchHandlerError, WatchLine

_EVENT = {'seq': 4, 'mission': 'S1', 'transition': 'message', 'role': 'notice'}
_DEFAULT = (WatchLine('mission S1 (bro to dev) sends notice ready', wakes=True),)


@dataclass
class _Recording:
  """a handler returning `verdict` for every event and keeping what it was offered."""

  verdict: Verdict
  state: Path
  offered: list[OfferedEvent] = field(default_factory=list)

  def handle(self, offered: OfferedEvent) -> Verdict:
    self.offered.append(offered)
    return self.verdict


class _Failing:
  def __init__(self, state: Path):
    self.state = state

  def handle(self, offered: OfferedEvent) -> Verdict:
    raise RuntimeError('state file\nis corrupt')


@dataclass(frozen=True)
class _EntryPoint:
  name: str
  factory: object

  def load(self) -> object:
    return self.factory


@pytest.fixture
def store(tmp_path):
  return watches.Store(tmp_path / 'watch', tmp_path / 'watch' / '.owner')


def _install(monkeypatch, **factories) -> None:
  entries = tuple(_EntryPoint(name, factory) for name, factory in factories.items())
  monkeypatch.setattr(watch_handlers, '_entry_points', lambda: entries)


def _recording(verdict: Verdict) -> tuple[list[_Recording], object]:
  built: list[_Recording] = []

  def factory(state: Path) -> _Recording:
    handler = _Recording(verdict, state)
    built.append(handler)
    return handler

  return built, factory


def test_outside_the_session_watch_producer_an_event_renders_by_default():
  stack = watch_handlers.Stack(None)
  assert stack.offer(_EVENT, own='ROOT', replayed=False, default=_DEFAULT) == list(_DEFAULT)


def test_an_event_no_handler_stops_follows_the_stacked_lines_with_its_default_rendering(
  monkeypatch, store
):
  note = WatchLine('noted S1', wakes=False)
  built, factory = _recording(Verdict((note,)))
  _install(monkeypatch, noting=factory)
  watch_handlers.add(store, 'noting')

  lines = watch_handlers.Stack(store).offer(_EVENT, own='ROOT', replayed=True, default=_DEFAULT)

  assert lines == [note, *_DEFAULT]
  (handler,) = built
  assert handler.offered == [OfferedEvent(_EVENT, 'ROOT', True, _DEFAULT)]
  assert handler.state == watch_handlers.state_directory(store, 'noting')
  assert handler.state.is_dir()


def test_a_stopping_handler_hides_the_event_from_the_handlers_below_and_the_default(
  monkeypatch, store
):
  caught = WatchLine('caught S1', wakes=True)
  below, below_factory = _recording(Verdict())
  _, top_factory = _recording(Verdict((caught,), stop=True))
  _install(monkeypatch, below=below_factory, top=top_factory)
  watch_handlers.add(store, 'below')
  watch_handlers.add(store, 'top')

  lines = watch_handlers.Stack(store).offer(_EVENT, own='ROOT', replayed=False, default=_DEFAULT)

  assert lines == [caught]
  assert below == []


def test_a_handler_is_built_once_for_every_event_it_is_offered(monkeypatch, store):
  built, factory = _recording(Verdict())
  _install(monkeypatch, noting=factory)
  watch_handlers.add(store, 'noting')
  stack = watch_handlers.Stack(store)

  stack.offer(_EVENT, own='ROOT', replayed=False, default=_DEFAULT)
  stack.offer({**_EVENT, 'seq': 5}, own='ROOT', replayed=False, default=_DEFAULT)

  (handler,) = built
  assert [offered.event['seq'] for offered in handler.offered] == [4, 5]


@pytest.mark.parametrize(
  'factory',
  [_Failing, lambda state: _Recording(Verdict(('a bare string',)), state)],  # type: ignore[arg-type]
  ids=['raises', 'malformed-verdict'],
)
def test_a_failing_handler_leaves_the_stack_and_the_event_goes_on_down(monkeypatch, store, factory):
  _install(monkeypatch, broken=factory)
  watch_handlers.add(store, 'broken')

  (failure, *rest) = watch_handlers.Stack(store).offer(
    _EVENT, own='ROOT', replayed=False, default=_DEFAULT
  )

  assert failure.wakes
  assert failure.text.startswith('watch handler broken failed: ')
  assert failure.text.endswith('; removed')
  assert rest == list(_DEFAULT)
  assert watch_handlers.stack(store) == (watch_handlers.DEFAULT_HANDLER,)


def test_a_handler_failing_to_load_leaves_the_stack(monkeypatch, store):
  _install(monkeypatch, unloadable='not a factory')
  store.change_handler_stack(lambda current: ('unloadable',))

  (failure, *rest) = watch_handlers.Stack(store).offer(
    _EVENT, own='ROOT', replayed=False, default=_DEFAULT
  )

  assert failure.wakes and 'unloadable' in failure.text
  assert rest == list(_DEFAULT)
  assert store.handler_stack() == ()


def test_add_puts_an_installed_handler_on_top_and_keeps_one_already_stacked_in_place(
  monkeypatch, store
):
  _install(monkeypatch, first=_Failing, second=_Failing)
  assert watch_handlers.add(store, 'first') == ('first', 'default')
  assert watch_handlers.add(store, 'second') == ('second', 'first', 'default')
  assert watch_handlers.add(store, 'first') == ('second', 'first', 'default')
  assert watch_handlers.remove(store, 'second') == ('first', 'default')


@pytest.mark.parametrize(
  'change,refusal',
  [
    (lambda store: watch_handlers.add(store, 'missing'), 'is not installed'),
    (lambda store: watch_handlers.add(store, 'default'), 'always at the bottom'),
    (lambda store: watch_handlers.remove(store, 'default'), 'cannot be removed'),
    (lambda store: watch_handlers.remove(store, 'installed'), 'is not on the stack'),
  ],
  ids=['add-uninstalled', 'add-default', 'remove-default', 'remove-unstacked'],
)
def test_a_stack_change_outside_the_rules_is_refused_and_changes_nothing(
  monkeypatch, store, change, refusal
):
  _install(monkeypatch, installed=_Failing)
  with pytest.raises(WatchHandlerError, match=refusal):
    change(store)
  assert store.handler_stack() == ()


def test_an_installed_handler_cannot_take_the_default_name(monkeypatch):
  _install(monkeypatch, default=_Failing)
  with pytest.raises(WatchHandlerError, match='cannot be named'):
    watch_handlers.installed_names()


def test_a_lifetime_starts_with_the_default_handler_alone(monkeypatch, store):
  _install(monkeypatch, kept=_Failing)
  watch_handlers.add(store, 'kept')
  (watch_handlers.state_directory(store, 'kept') / 'queue.json').write_text('{}')

  store.reset()

  assert watch_handlers.stack(store) == (watch_handlers.DEFAULT_HANDLER,)
  assert not store.handler_state_root().exists()


def test_a_malformed_stack_file_fails_its_read(store):
  store.change_handler_stack(lambda current: ('one',))
  (store.directory / '.handlers').write_text('one\n\n')
  with pytest.raises(watches.WatchError, match='malformed handler stack'):
    store.handler_stack()


@pytest.mark.parametrize('text', ['first\nsecond', 'trailing\n', 'carriage\rreturn'])
def test_a_watch_line_is_one_line(text):
  assert not watch_handlers.single_line(text)
  with pytest.raises(ValueError, match='single line'):
    WatchLine(text, wakes=True)


def test_the_stacked_handlers_statuses_skip_an_empty_or_missing_one(store):
  store.change_handler_stack(lambda current: ('queue', 'idle', 'unstarted'))
  for name, status in (('queue', '3 queued\n'), ('idle', '')):
    directory = store.handler_state_root() / name
    directory.mkdir(parents=True)
    (directory / watch_handlers.STATUS_FILENAME).write_text(status)

  assert watch_handlers.statuses(store) == {'queue': '3 queued'}


def test_a_status_of_more_than_one_line_fails_its_read(store):
  store.change_handler_stack(lambda current: ('queue',))
  directory = store.handler_state_root() / 'queue'
  directory.mkdir(parents=True)
  (directory / watch_handlers.STATUS_FILENAME).write_text('one\ntwo')
  with pytest.raises(WatchHandlerError, match='more than one line'):
    watch_handlers.statuses(store)


def test_a_managed_sessions_handler_state_lives_in_its_watch_store_and_clears_at_start(
  monkeypatch, tmp_path
):
  """pins the documented layout, `<session dir>/watch/handlers/<name>/`, that a
  handler's own tools reach its state at."""
  from bro.monitor import SESSION_DIR_ENV

  monkeypatch.setenv(SESSION_DIR_ENV, str(tmp_path))
  with watches.Owner.for_session() as owner:
    directory = watch_handlers.state_directory(owner.store, 'queue')
    assert directory == tmp_path / 'watch' / 'handlers' / 'queue'
    (directory / 'queue.json').write_text('{}')
  with watches.Owner.for_session():
    assert not directory.exists()
