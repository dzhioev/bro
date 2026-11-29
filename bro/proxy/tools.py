"""The `proxy::` tools over the queue the `proxy` handler keeps: tracking a child
quest, reading the open item, and answering, asking about, dismissing and
deferring items."""

from collections.abc import Callable
from typing import Any, Optional

import bro.llm.mcp as llm_mcp
from bro import watch_handlers, watches
from bro.base.offload import off_loop
from bro.proxy import HANDLER_NAME
from bro.proxy.state import ProxyError, QueueFile

NAMESPACE = 'proxy'

_TRACK_DESCRIPTION = (
  'track a child quest this session summoned and return its number, which every other proxy '
  'tool addresses it by. from then on the session watch holds the child’s questions, notices, '
  'replies and end as items in the proxy queue instead of delivering them, and wakes this session '
  'only when the open item, the first in the queue, changes or gains a reply. what the child sent '
  'before tracking joins the queue too, but for questions already answered. `label` is the short '
  'name the child is shown under, `url` an optional link for it.'
)
_STATUS_DESCRIPTION = (
  'return the open item, the first in the proxy queue, with its child’s number, label and link, '
  'its kind (question, notice, reply or end), the child’s full text, and the side questions asked '
  'about it with their replies, the one an answer goes to marked, plus the queue size. changes '
  'nothing.'
)
_ANSWER_DESCRIPTION = (
  'send the principal’s answer to the open item, or to child `child`’s first queued item, and '
  'return the new status. while a side question’s reply is a counter-question still unanswered, '
  'the answer replies to the latest-arrived such counter-question and the item stays; otherwise a '
  'question gets the answer as its reply, a notice or reply gets it as a notice, and the item '
  'leaves the queue. an answer the host refuses, as it does for a child that has ended, leaves '
  'the item where it is, and an end item is refused too: `dismiss` resolves it.'
)
_ASK_DESCRIPTION = (
  'ask the child behind the open item, or behind child `child`’s first queued item, a side '
  'question about it. the item stays in the queue, and the reply joins it while it is unresolved, '
  'waking this session when it is the open item; a reply to a resolved item queues as an item of '
  'its own. a question the host refuses leaves the item as it was.'
)
_DISMISS_DESCRIPTION = (
  'resolve the open item, or child `child`’s first queued item, without sending anything, and '
  'return the new status. refused for a question, and for an item with a counter-question still '
  'unanswered, which the child waits on: answer it or cancel the child.'
)
_DEFER_DESCRIPTION = (
  'move every queued item of child `child` behind all the other queued items and return the new '
  'status.'
)
_CHILDREN_DESCRIPTION = (
  'list every tracked child: its number, label and link, whether it runs or ended and how, how '
  'many of its items are queued, its latest memo, and its trail id. changes nothing.'
)


def _imported(entry: dict[str, Any]) -> bool:
  """whether `track` takes a retained chat entry into the queue: the child's
  messages, but for questions no longer waiting on an answer."""
  return (
    entry.get('transition') == 'message'
    and entry.get('from') == 'worker'
    and (entry.get('role') != 'question' or entry.get('pending') is True)
  )


def server(store: Callable[[], watches.Store]) -> llm_mcp.InProcessMCPServer:
  """the `proxy::` tools over the queue in the session's watch store `store` reads."""
  from bro import quest

  def queue_file() -> QueueFile:
    return QueueFile(watch_handlers.state_directory(store(), HANDLER_NAME))

  def delivered(child: int, send: Callable[[], object]) -> None:
    """send one message, which returns once the host has journaled it and raises
    with the host's refusal, or as unconfirmed when its receipt never came back."""
    from bro.mission import MessageUnconfirmed

    try:
      send()
    except MessageUnconfirmed as error:
      raise ProxyError(
        f'the host did not confirm that child ({child}) received it, so the item stays; '
        f'read the quest history before sending it again: {error}'
      ) from None
    except quest.QuestError as error:
      raise ProxyError(f'child ({child}) did not receive it, and the item stays: {error}') from None

  def _track(quest_id: str, label: str, url: Optional[str]) -> dict[str, Any]:
    # the handler waits on the queue's lock, so it applies no event of this
    # child before the history read below has been imported
    with queue_file().changing() as queue:
      watch_handlers.add(store(), HANDLER_NAME)
      history = quest.history(quest_id)
      if history.quest_id == quest.own_quest():
        raise ProxyError('a session cannot track the quest it answers')
      if history.ended:
        raise ProxyError(f'quest {history.quest_id} has ended')
      child = queue.track(history.quest_id, label, url)
      for entry in sorted(history.messages, key=lambda entry: entry['seq']):
        if _imported(entry):
          queue.apply({**entry, 'mission': history.quest_id}, import_only=True)
      child.tracked_through = history.chat_seq
      return {'child': child.number, **queue.status_view()}

  async def track(quest_id: str, label: str, url: Optional[str] = None) -> dict[str, Any]:
    return await off_loop(_track, quest_id, label, url)

  def status() -> dict[str, Any]:
    return queue_file().read().status_view()

  def _answer(text: str, child: Optional[int]) -> dict[str, Any]:
    with queue_file().changing() as queue:
      item = queue.item_for(child)
      quest_id = queue.child(item.child).quest_id
      if item.kind == 'end':
        raise ProxyError(f'child ({item.child}) has ended: dismiss its report')
      counter = item.open_counter_question()
      if counter is not None:
        counter_id = counter.counter_question_id
        assert counter_id is not None
        delivered(item.child, lambda: quest.reply(quest_id, counter_id, text))
        counter.counter_answered = True
      elif item.kind == 'question':
        question_id = item.question_id
        assert question_id is not None
        delivered(item.child, lambda: quest.reply(quest_id, question_id, text))
        queue.resolve(item.id)
      else:
        delivered(item.child, lambda: quest.say(quest_id, 'notice', text))
        queue.resolve(item.id)
      return queue.status_view()

  async def answer(text: str, child: Optional[int] = None) -> dict[str, Any]:
    return await off_loop(_answer, text, child)

  def _ask(text: str, child: Optional[int]) -> dict[str, Any]:
    # the lock spans the send, so the reply cannot reach the handler before the
    # side question it answers is recorded
    with queue_file().changing() as queue:
      item = queue.item_for(child)
      quest_id = queue.child(item.child).quest_id
      asked: list[str] = []
      delivered(item.child, lambda: asked.append(quest.ask(quest_id, text).question_id))
      queue.record_side_question(item.id, asked[0], text)
      return {'asked': asked[0], **queue.status_view()}

  async def ask(text: str, child: Optional[int] = None) -> dict[str, Any]:
    return await off_loop(_ask, text, child)

  def dismiss(child: Optional[int] = None) -> dict[str, Any]:
    with queue_file().changing() as queue:
      item = queue.item_for(child)
      if item.kind == 'question' or item.open_counter_question() is not None:
        raise ProxyError(
          f'child ({item.child}) waits on an answer here: answer it or cancel the child'
        )
      queue.resolve(item.id)
      return queue.status_view()

  def defer(child: int) -> dict[str, Any]:
    with queue_file().changing() as queue:
      queue.defer(child)
      return queue.status_view()

  def _children() -> dict[str, Any]:
    queue = queue_file().read()
    trails = {record['id']: record.get('trail_id') for record in quest.list_quests()['quests']}
    listed = []
    for child in queue.children:
      entry: dict[str, Any] = {
        'child': child.number,
        'label': child.label,
        'state': 'running' if child.outcome is None else f'ended {child.outcome}',
        'queued': sum(1 for item in queue.items if item.child == child.number),
      }
      if child.url is not None:
        entry['url'] = child.url
      if child.latest_memo is not None:
        entry['latest_memo'] = child.latest_memo
      if trails.get(child.quest_id) is not None:
        entry['trail_id'] = trails[child.quest_id]
      listed.append(entry)
    return {'children': listed}

  async def children() -> dict[str, Any]:
    return await off_loop(_children)

  tools = [
    llm_mcp.FunctionTool(track, name='track', description=_TRACK_DESCRIPTION),
    llm_mcp.FunctionTool(status, name='status', description=_STATUS_DESCRIPTION),
    llm_mcp.FunctionTool(answer, name='answer', description=_ANSWER_DESCRIPTION),
    llm_mcp.FunctionTool(ask, name='ask', description=_ASK_DESCRIPTION),
    llm_mcp.FunctionTool(dismiss, name='dismiss', description=_DISMISS_DESCRIPTION),
    llm_mcp.FunctionTool(defer, name='defer', description=_DEFER_DESCRIPTION),
    llm_mcp.FunctionTool(children, name='children', description=_CHILDREN_DESCRIPTION),
  ]
  proxy_server = llm_mcp.InProcessMCPServer(NAMESPACE, tools)
  proxy_server.tool_universe = tuple(tool.name for tool in tools)
  return proxy_server
