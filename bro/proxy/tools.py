"""The `proxy::` tools over the queue the `proxy` handler keeps: tracking a child
quest, reading the open item, and answering, asking about, dismissing and
deferring items."""

from collections.abc import Callable
from typing import Any, Optional

import bro.llm.mcp as llm_mcp
from bro import watch_handlers, watches
from bro.base.offload import off_loop
from bro.proxy import HANDLER_NAME
from bro.proxy.state import Item, ProxyError, Queue, QueueFile, SideQuestion

NAMESPACE = 'proxy'

_TRACK_DESCRIPTION = (
  'track a child quest this session summoned and return its child number. from then on the '
  'session watch holds the child’s questions, notices, replies and end in the proxy queue '
  'and wakes this session only when the open item changes or gains a reply. what the child '
  'sent before tracking joins the queue too, but for questions already answered. `label` is '
  'the short name the child is shown under, `url` an optional link for it.'
)
_STATUS_DESCRIPTION = (
  'return the open item (the first ready item) and the queue size, including parked items. '
  'each item has an `item_id`, child, kind, full text, side questions with their replies, and '
  '`answer_question_id` when its current answer target is a question. pass `item_id` to '
  'also read that item even when parked, as `item` (null if no longer unresolved). when an '
  'end report replaced that item, `replaced_item` holds its last view. changes nothing.'
)
_TARGET_DESCRIPTION = (
  'use `item_id` and the displayed `answer_question_id` as `question_id` to select the exact '
  'question shown (omit `question_id` for an item that was not a question). without `item_id`, '
  'act on the open item or `child`’s first queued item and use its current answer target.'
)
_RESOLVED_DESCRIPTION = 'if a removed item had side questions, `resolved_item` holds its last view.'
_ANSWER_DESCRIPTION = (
  'send the principal’s answer. ' + _TARGET_DESCRIPTION + ' reply to a question or '
  'counter-question, or send a notice about a notice or reply. the item leaves the queue '
  'unless an original question or counter-question still needs an answer. a refused answer '
  'leaves the queue unchanged. dismiss an end item instead of answering it. return the new '
  'status; ' + _RESOLVED_DESCRIPTION
)
_ASK_DESCRIPTION = (
  'ask a side question. ' + _TARGET_DESCRIPTION + ' asking about a question refers to it '
  'without answering it. on a confirmed send, park the item and return its `item_id`, the '
  'side question id (`asked`), and the new status. a reply or counter-question brings the '
  'item to the front and wakes the session. if the item has left the queue, the reply becomes '
  'a separate item instead. a refused or unconfirmed send leaves the queue unchanged.'
)
_DISMISS_DESCRIPTION = (
  'resolve the open item without sending anything, or select the first queued item for '
  '`child` or a specific `item_id`. return the new status. refused for a question, and for '
  'an item with a counter-question still unanswered: answer it or cancel the child. '
  + _RESOLVED_DESCRIPTION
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

  def status(item_id: Optional[int] = None) -> dict[str, Any]:
    queue = queue_file().read()
    view = queue.status_view()
    if item_id is not None:
      item = queue.item_by_id(item_id)
      view['item'] = None if item is None else queue.item_view(item)
      if item is None and (replaced := queue.replaced_item_by_id(item_id)) is not None:
        view['replaced_item'] = queue.item_view(replaced)
    return view

  def target(
    queue: Queue, child: Optional[int], item_id: Optional[int], question_id: Optional[str]
  ) -> tuple[Item, Optional[SideQuestion]]:
    if question_id is not None and item_id is None:
      raise ProxyError('question_id requires item_id')
    item = queue.item_for(child, item_id=item_id)
    return item, item.counter_for(question_id, bound=item_id is not None)

  def resolve_item(queue: Queue, item: Item) -> dict[str, Any]:
    queue.resolve(item.id)
    view = queue.status_view()
    if item.side_questions:
      view['resolved_item'] = queue.item_view(item)
    return view

  def _answer(
    text: str, child: Optional[int], item_id: Optional[int], question_id: Optional[str]
  ) -> dict[str, Any]:
    with queue_file().changing() as queue:
      item, counter = target(queue, child, item_id, question_id)
      quest_id = queue.child(item.child).quest_id
      if item.kind == 'end':
        raise ProxyError(f'child ({item.child}) has ended: dismiss its report')
      if counter is not None:
        counter_id = counter.counter_question_id
        assert counter_id is not None
        delivered(item.child, lambda: quest.reply(quest_id, counter_id, text))
        counter.counter_answered = True
      elif item.kind == 'question':
        original_id = item.question_id
        assert original_id is not None
        delivered(item.child, lambda: quest.reply(quest_id, original_id, text))
        item.original_answered = True
      else:
        delivered(item.child, lambda: quest.say(quest_id, 'notice', text))
        item.original_answered = True
      if item.original_answered and item.open_counter_question() is None:
        return resolve_item(queue, item)
      return queue.status_view()

  async def answer(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
  ) -> dict[str, Any]:
    return await off_loop(_answer, text, child, item_id, question_id)

  def _ask(
    text: str, child: Optional[int], item_id: Optional[int], question_id: Optional[str]
  ) -> dict[str, Any]:
    # the lock spans the send, so the reply cannot reach the handler before the
    # side question it answers is recorded
    with queue_file().changing() as queue:
      item, counter = target(queue, child, item_id, question_id)
      quest_id = queue.child(item.child).quest_id
      about = item.question_id if counter is None else counter.counter_question_id
      asked: list[str] = []
      delivered(
        item.child, lambda: asked.append(quest.ask(quest_id, text, about=about).question_id)
      )
      queue.record_side_question(item.id, asked[0], text)
      return {'asked': asked[0], 'item_id': item.id, **queue.status_view()}

  async def ask(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
  ) -> dict[str, Any]:
    return await off_loop(_ask, text, child, item_id, question_id)

  def dismiss(child: Optional[int] = None, item_id: Optional[int] = None) -> dict[str, Any]:
    with queue_file().changing() as queue:
      item = queue.item_for(child, item_id=item_id)
      if item.kind == 'question' or item.open_counter_question() is not None:
        raise ProxyError(
          f'child ({item.child}) waits on an answer here: answer it or cancel the child'
        )
      return resolve_item(queue, item)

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
