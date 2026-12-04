"""The `proxy::` tools for tracking children and acting on their queued batches."""

from collections.abc import Callable
from typing import Any, Optional

import bro.llm.mcp as llm_mcp
from bro import watch_handlers, watches
from bro.base.offload import off_loop
from bro.proxy import HANDLER_NAME
from bro.proxy.state import Batch, Item, ProxyError, Queue, QueueFile, SideQuestion, item_view

NAMESPACE = 'proxy'

_TRACK_DESCRIPTION = (
  'track a child quest and return its child number. its questions, notices, replies and end '
  'join a batch in the proxy queue. the session wakes when a different batch opens or the '
  'open batch changes. retained child messages join too, except questions already answered. '
  '`label` is the child’s display name and `url` is an optional link.'
)
_STATUS_DESCRIPTION = (
  'read the open batch (the first ready child’s queued items) and the queue size in batches, '
  'including parked batches. items are in arrival order; `questions` lists numbered answer '
  'targets. each batch has a `batch_id` and `through` for acting on the view shown. '
  'pass `child` to also read its batch as `batch`, even if parked. pass `item_id` to read '
  'an unresolved `item` or its `replaced_item` snapshot if the child’s end replaced it.'
)
_BATCH_DESCRIPTION = 'select the open batch, a `child`’s batch, or the exact `batch_id` shown. '
_QUESTION_DESCRIPTION = (
  'select a question by the displayed `item_id` and `question_id`; '
  'without a target, use the sole pending question, if there is one. '
)
_SETTLE_DESCRIPTION = (
  'pass the displayed `through` with `batch_id` to leave newer items and side replies '
  'queued. return the new status and `resolved_items` if removed items had side exchanges.'
)
_ANSWER_DESCRIPTION = (
  'send an answer and clear reports shown with it. '
  'an answered question with no side exchanges leaves the queue. '
  + _BATCH_DESCRIPTION
  + _QUESTION_DESCRIPTION
  + 'for a displayed batch with no question, pass `batch_id` and '
  '`through` alone to send the words as a notice, not as an answer to a later question. '
  'dismiss an end report instead. a refused send leaves the batch unchanged. ' + _SETTLE_DESCRIPTION
)
_ASK_DESCRIPTION = (
  'ask a side question without answering the child’s question. '
  + _BATCH_DESCRIPTION
  + _QUESTION_DESCRIPTION
  + 'pass just `item_id` to ask about a specific report. '
  'on a confirmed send, park the batch and return `item_id`, the side question id (`asked`), '
  'and the new status. a reply or counter-question brings the batch to the front. '
  'if its item is gone, the reply queues separately.'
)
_DISMISS_DESCRIPTION = (
  'clear reports and ended work without sending anything; leave unanswered questions queued. '
  + _BATCH_DESCRIPTION
  + _SETTLE_DESCRIPTION
)
_DEFER_DESCRIPTION = (
  'move child `child`’s batch behind all other batches and return the new status.'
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
        f'the host did not confirm that child ({child}) received it, so the batch stays; '
        f'read the quest history before sending it again: {error}'
      ) from None
    except quest.QuestError as error:
      raise ProxyError(
        f'child ({child}) did not receive it, and the batch stays: {error}'
      ) from None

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

  def status(item_id: Optional[int] = None, child: Optional[int] = None) -> dict[str, Any]:
    queue = queue_file().read()
    view = queue.status_view()
    if child is not None:
      queue.child(child)
      batch = queue.batch_for_child(child)
      view['batch'] = None if batch is None else queue.batch_view(batch)
    if item_id is not None:
      found = queue.find_item(item_id)
      view['item'] = None if found is None else item_view(found[1])
      if found is None and (replaced := queue.find_item(item_id, replaced=True)) is not None:
        view['replaced_item'] = item_view(replaced[1])
    return view

  def select_batch(
    queue: Queue, child: Optional[int], batch_id: Optional[int], item_id: Optional[int]
  ) -> Batch:
    if item_id is None:
      return queue.batch_for(child, batch_id)
    if child is not None:
      raise ProxyError('select by child or item_id, not both')
    found = queue.find_item(item_id)
    if found is None or (batch_id is not None and found[0].id != batch_id):
      raise ProxyError(f'item {item_id} is no longer in the selected queue')
    return found[0]

  def target(
    batch: Batch, item_id: Optional[int], question_id: Optional[str], *, report_only: bool = False
  ) -> tuple[Item, Optional[str], Optional[SideQuestion]]:
    if question_id is not None:
      if item_id is None:
        raise ProxyError('question_id requires item_id')
      for item, pending, counter in batch.questions():
        if item.id == item_id and pending == question_id:
          return item, pending, counter
      raise ProxyError(f'item {item_id} has no unanswered question {question_id}')
    if item_id is None and not report_only:
      questions = batch.questions()
      if len(questions) > 1:
        raise ProxyError('the batch has multiple questions; select an item_id and question_id')
      if questions:
        return questions[0]
      return batch.items[-1], None, None
    if item_id is not None:
      item = next(item for item in batch.items if item.id == item_id)
      if item.pending_original() is not None:
        raise ProxyError('select the question by question_id')
      return item, None, None
    return batch.items[-1], None, None

  def settle(
    queue: Queue, batch: Batch, through: Optional[int], *, answered: Optional[Item] = None
  ) -> dict[str, Any]:
    removed = queue.settle(batch, through, answered=answered)
    view = queue.status_view()
    resolved = [item_view(item) for item in removed if item.side_questions]
    if resolved:
      view['resolved_items'] = resolved
    return view

  def require_boundary(batch_id: Optional[int], through: Optional[int]) -> None:
    if through is not None and batch_id is None:
      raise ProxyError('through requires batch_id')

  def _answer(
    text: str,
    child: Optional[int],
    item_id: Optional[int],
    question_id: Optional[str],
    batch_id: Optional[int],
    through: Optional[int],
  ) -> dict[str, Any]:
    require_boundary(batch_id, through)
    with queue_file().changing() as queue:
      batch = select_batch(queue, child, batch_id, item_id)
      if batch.items[0].kind == 'end':
        raise ProxyError(f'child ({batch.child}) has ended: dismiss its report')
      item, pending, counter = target(batch, item_id, question_id, report_only=through is not None)
      quest_id = queue.child(batch.child).quest_id
      answered = None
      if pending is not None:
        delivered(batch.child, lambda: quest.reply(quest_id, pending, text))
        if counter is None:
          item.original_answered = True
          answered = item
        else:
          counter.counter_answered = True
      else:
        if not any(
          (through is None or shown.id <= through) and shown.pending_original() is None
          for shown in batch.items
        ):
          raise ProxyError('there is no shown report to answer')
        delivered(batch.child, lambda: quest.say(quest_id, 'notice', text))
      return settle(queue, batch, through, answered=answered)

  async def answer(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
    batch_id: Optional[int] = None,
    through: Optional[int] = None,
  ) -> dict[str, Any]:
    return await off_loop(_answer, text, child, item_id, question_id, batch_id, through)

  def _ask(
    text: str,
    child: Optional[int],
    item_id: Optional[int],
    question_id: Optional[str],
    batch_id: Optional[int],
  ) -> dict[str, Any]:
    # A reply can reach the handler as soon as the host confirms the send.
    with queue_file().changing() as queue:
      batch = select_batch(queue, child, batch_id, item_id)
      if batch.items[0].kind == 'end':
        raise ProxyError(f'child ({batch.child}) has ended: dismiss its report')
      item, about, _ = target(batch, item_id, question_id)
      quest_id = queue.child(batch.child).quest_id
      asked: list[str] = []
      delivered(
        batch.child, lambda: asked.append(quest.ask(quest_id, text, about=about).question_id)
      )
      item.side_questions.append(SideQuestion(asked[0], text))
      batch.parked = True
      return {'asked': asked[0], 'item_id': item.id, 'batch_id': batch.id, **queue.status_view()}

  async def ask(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
    batch_id: Optional[int] = None,
  ) -> dict[str, Any]:
    return await off_loop(_ask, text, child, item_id, question_id, batch_id)

  def dismiss(
    child: Optional[int] = None, batch_id: Optional[int] = None, through: Optional[int] = None
  ) -> dict[str, Any]:
    require_boundary(batch_id, through)
    with queue_file().changing() as queue:
      batch = queue.batch_for(child, batch_id)
      if all(item.questions() for item in batch.items):
        raise ProxyError(
          f'child ({batch.child}) waits on an answer here: answer it or cancel the child'
        )
      return settle(queue, batch, through)

  def defer(child: int) -> dict[str, Any]:
    with queue_file().changing() as queue:
      queue.defer(child)
      return queue.status_view()

  def _children() -> dict[str, Any]:
    queue = queue_file().read()
    trails = {record['id']: record.get('trail_id') for record in quest.list_quests()['quests']}
    listed = []
    for child in queue.children:
      batch = queue.batch_for_child(child.number)
      entry: dict[str, Any] = {
        'child': child.number,
        'label': child.label,
        'state': 'running' if child.outcome is None else f'ended {child.outcome}',
        'queued': 0 if batch is None else len(batch.items),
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
