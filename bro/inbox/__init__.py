"""The inbox: the children a session summons while it is armed, and the items from
them waiting for the session's principal, kept by the `inbox` session watch
handler and read and settled through the `inbox::` tools."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from bro.watches import Store

HANDLER_NAME = 'inbox'


def armed(store: 'Store') -> bool:
  """Whether the inbox is on the session watch's handler stack in `store`."""
  return HANDLER_NAME in store.handler_stack()


def armed_in_session() -> bool:
  """Whether the inbox is armed in the managed session this process runs in."""
  from bro import watches
  from bro.monitor import session_dir

  return session_dir() is not None and armed(watches.Store.at(watches.watch_dir()))
