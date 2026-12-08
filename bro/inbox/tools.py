"""The `inbox::` tools for reading the inbox and acting on its batches."""

from collections.abc import Callable
from typing import Any, Optional

import bro.llm.mcp as llm_mcp
from bro import watches
from bro.base.offload import off_loop
from bro.inbox.state import Batch, InboxError, Item, Queue, QueueFile, SideQuestion, item_view

NAMESPACE = 'inbox'

# a batch's question: its item, the question id, and the side question a counter-question answers
_Question = tuple[Item, str, Optional[SideQuestion]]

_READ_DESCRIPTION = (
  'read the inbox without changing it: the number of batches and the first ready batch, or '
  '`child`’s batch, or the item `item_id` names, as `replaced_item` once a result replaced it. '
  'a batch lists its items in arrival order, each marked `unseen` above the batch’s '
  '`shown_through`, and numbers its unanswered `questions`.'
)
_SHOW_DESCRIPTION = (
  'take the batch to show the principal and mark it shown through its newest item: `child`’s '
  'batch, or else the first ready batch, which has an unseen item unless `unseen` is false. '
  'returns the batch, its items marked `unseen` as they were before this call, and `others`, '
  'the number of other batches; `batch` is null when nothing qualifies.'
)
_TARGET_DESCRIPTION = (
  'select the batch shown by its `batch_id` or `child`, or by an `item_id` in it, and a question '
  'in it by `question_id`; without a question, the batch’s one question shown to the principal '
  'is meant. '
)
_ANSWER_DESCRIPTION = (
  'reply to a child’s question, or send the words as a notice for a batch that shows reports '
  'but no question. ' + _TARGET_DESCRIPTION + 'the send clears the answered question and the '
  'batch’s reports through `through`, which defaults to the shown boundary and needs '
  '`batch_id`; later items stay. `on_behalf` answers the child’s own question for the '
  'principal: it becomes an `answered` report they are shown, and nothing else clears. '
  'refused for an ended child, and when the host refuses or does not confirm the send, leaving '
  'the batch as it was.'
)
_ASK_DESCRIPTION = (
  'ask a child a side question about one of its items without answering it, and park the batch '
  'until the child replies. ' + _TARGET_DESCRIPTION + 'pass `item_id` alone to ask about a '
  'report; with only the batch selected, the question is about its shown question or else its '
  'newest shown item. returns the side question’s id as `asked`.'
)
_NOTE_DESCRIPTION = (
  'set this session’s note on item `item_id`: what it did with the item, or its advice. the '
  'item counts as unseen again.'
)
_DISMISS_DESCRIPTION = (
  'remove one item this session consumed, by `item_id`, or clear the shown reports of the batch '
  '`batch_id` or `child` selects without sending anything, with `through` defaulting to the '
  'shown boundary. an unanswered question stays.'
)
_DEFER_DESCRIPTION = 'move `child`’s batch behind every other batch.'
_CHILDREN_DESCRIPTION = (
  'list every tracked child: its number, label, target and link, whether it runs or ended and '
  'how, how many of its items are queued, its latest memo, and its trail id. changes nothing.'
)


def server(store: Callable[[], watches.Store]) -> llm_mcp.InProcessMCPServer:
  """the `inbox::` tools over the queue in the session's watch store `store` reads."""
  from bro import quest

  def queue_file() -> QueueFile:
    return QueueFile.of(store())

  def delivered(child: int, send: Callable[[], object]) -> None:
    """send one message, which returns once the host has journaled it and raises
    with the host's refusal, or as unconfirmed when its receipt never came back."""
    from bro.mission import MessageUnconfirmed

    try:
      send()
    except MessageUnconfirmed as error:
      raise InboxError(
        f'the host did not confirm that child ({child}) received it, so the batch stays; '
        f'read the quest history before sending it again: {error}'
      ) from None
    except quest.QuestError as error:
      raise InboxError(
        f'child ({child}) did not receive it, and the batch stays: {error}'
      ) from None

  def read(child: Optional[int] = None, item_id: Optional[int] = None) -> dict[str, Any]:
    queue = queue_file().read()
    view: dict[str, Any] = {'batches': len(queue.batches)}
    if child is None and item_id is None:
      first = queue.first_ready()
      view['first'] = None if first is None else queue.batch_view(first)
    if child is not None:
      queue.child(child)
      batch = queue.batch_for_child(child)
      view['batch'] = None if batch is None else queue.batch_view(batch)
    if item_id is not None:
      found = queue.find_item(item_id)
      replaced = None if found is not None else queue.find_item(item_id, replaced=True)
      if replaced is not None:
        view['replaced_item'] = item_view(replaced[1])
      else:
        view['item'] = None if found is None else item_view(found[1])
    return view

  def show(child: Optional[int] = None, unseen: bool = True) -> dict[str, Any]:
    with queue_file().changing() as queue:
      if child is not None:
        queue.child(child)
        batch = queue.batch_for_child(child)
      else:
        batch = queue.first_ready(unseen=unseen)
      if batch is None:
        return {'batch': None, 'others': len(queue.batches)}
      view = queue.batch_view(batch)
      queue.show(batch)
      return {'batch': view, 'others': len(queue.batches) - 1}

  def select_batch(
    queue: Queue, child: Optional[int], batch_id: Optional[int], item_id: Optional[int]
  ) -> Batch:
    if item_id is None:
      return queue.batch_for(child, batch_id)
    if child is not None:
      raise InboxError('select by child or item_id, not both')
    batch, _ = queue.item(item_id)
    if batch_id is not None and batch.id != batch_id:
      raise InboxError(f'item {item_id} is not in batch {batch_id}')
    return batch

  def named_question(batch: Batch, item_id: Optional[int], question_id: str) -> _Question:
    for question in batch.questions():
      if question[1] == question_id and item_id in (None, question[0].id):
        return question
    raise InboxError(f'child ({batch.child}) has no unanswered question {question_id}')

  def one_question(questions: list[_Question]) -> Optional[_Question]:
    if len(questions) > 1:
      raise InboxError('the batch has several questions: select one by item_id and question_id')
    return questions[0] if questions else None

  def live_child(queue: Queue, batch: Batch) -> str:
    child = queue.child(batch.child)
    if child.outcome is not None:
      raise InboxError(f'child ({child.number}) has ended {child.outcome}: dismiss its result')
    return child.quest_id

  def settled(
    queue: Queue, batch: Batch, through: int, answered: Optional[Item] = None
  ) -> dict[str, Any]:
    removed = queue.settle(batch, through, answered=answered)
    view: dict[str, Any] = {'batches': len(queue.batches)}
    resolved = [item_view(item) for item in removed if item.side_questions]
    if resolved:
      view['resolved_items'] = resolved
    return view

  def require_boundary(batch_id: Optional[int], through: Optional[int]) -> None:
    if through is not None and batch_id is None:
      raise InboxError('through requires batch_id')

  def _answer(
    text: str,
    child: Optional[int],
    item_id: Optional[int],
    question_id: Optional[str],
    batch_id: Optional[int],
    through: Optional[int],
    on_behalf: bool,
  ) -> dict[str, Any]:
    require_boundary(batch_id, through)
    with queue_file().changing() as queue:
      batch = select_batch(queue, child, batch_id, item_id)
      quest_id = live_child(queue, batch)
      bound = batch.shown_through if through is None else through
      if question_id is not None:
        question = named_question(batch, item_id, question_id)
      else:
        question = one_question(
          [
            question
            for question in batch.questions()
            if (
              question[0].id == item_id
              if item_id is not None
              else on_behalf or question[0].revision <= bound
            )
          ]
        )
      if on_behalf:
        if question is None or question[2] is not None:
          raise InboxError('on_behalf answers a question the child asked itself')
        item, pending, _ = question
        delivered(batch.child, lambda: quest.reply(quest_id, pending, text))
        queue.answer_on_behalf(item, text)
        return {'item': item_view(item), 'batches': len(queue.batches)}
      if question is None:
        if not any(
          item.revision <= bound and item.pending_original() is None for item in batch.items
        ):
          raise InboxError('the batch shows no question or report to answer')
        delivered(batch.child, lambda: quest.say(quest_id, 'notice', text))
        return settled(queue, batch, bound)
      item, pending, counter = question
      delivered(batch.child, lambda: quest.reply(quest_id, pending, text))
      if counter is None:
        item.original_answered = True
      else:
        counter.counter_answered = True
      view = settled(queue, batch, bound, answered=item)
      if item in batch.items:
        queue.revise(item)
      return view

  async def answer(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
    batch_id: Optional[int] = None,
    through: Optional[int] = None,
    on_behalf: bool = False,
  ) -> dict[str, Any]:
    return await off_loop(_answer, text, child, item_id, question_id, batch_id, through, on_behalf)

  def ask_target(
    batch: Batch, item_id: Optional[int], question_id: Optional[str]
  ) -> tuple[Item, Optional[str]]:
    if question_id is not None:
      item, pending, _ = named_question(batch, item_id, question_id)
      return item, pending
    if item_id is not None:
      item = next(item for item in batch.items if item.id == item_id)
      question = one_question([question for question in batch.questions() if question[0] is item])
      return item, None if question is None else question[1]
    shown = [item for item in batch.items if item.revision <= batch.shown_through]
    question = one_question([question for question in batch.questions() if question[0] in shown])
    if question is not None:
      return question[0], question[1]
    if not shown:
      raise InboxError(f'nothing in child ({batch.child})’s batch has been shown to ask about')
    return shown[-1], None

  def _ask(
    text: str,
    child: Optional[int],
    item_id: Optional[int],
    question_id: Optional[str],
    batch_id: Optional[int],
  ) -> dict[str, Any]:
    # the child's reply can reach the handler as soon as the host confirms the send
    with queue_file().changing() as queue:
      batch = select_batch(queue, child, batch_id, item_id)
      quest_id = live_child(queue, batch)
      item, about = ask_target(batch, item_id, question_id)
      asked: list[str] = []
      delivered(
        batch.child, lambda: asked.append(quest.ask(quest_id, text, about=about).question_id)
      )
      item.side_questions.append(SideQuestion(asked[0], text))
      queue.revise(item)
      batch.parked = True
      return {
        'asked': asked[0],
        'item_id': item.id,
        'batch_id': batch.id,
        'batches': len(queue.batches),
      }

  async def ask(
    text: str,
    child: Optional[int] = None,
    item_id: Optional[int] = None,
    question_id: Optional[str] = None,
    batch_id: Optional[int] = None,
  ) -> dict[str, Any]:
    return await off_loop(_ask, text, child, item_id, question_id, batch_id)

  def note(item_id: int, text: str) -> dict[str, Any]:
    with queue_file().changing() as queue:
      return {'item': item_view(queue.note(item_id, text))}

  def dismiss(
    item_id: Optional[int] = None,
    child: Optional[int] = None,
    batch_id: Optional[int] = None,
    through: Optional[int] = None,
  ) -> dict[str, Any]:
    if item_id is not None:
      if child is not None or batch_id is not None or through is not None:
        raise InboxError('dismiss an item_id alone, or a batch')
      with queue_file().changing() as queue:
        dismissed = queue.dismiss(item_id)
        return {'dismissed': item_view(dismissed), 'batches': len(queue.batches)}
    require_boundary(batch_id, through)
    with queue_file().changing() as queue:
      batch = queue.batch_for(child, batch_id)
      if all(item.questions() for item in batch.items):
        raise InboxError(
          f'child ({batch.child}) waits on an answer here: answer it or cancel the child'
        )
      return settled(queue, batch, batch.shown_through if through is None else through)

  def defer(child: int) -> dict[str, Any]:
    with queue_file().changing() as queue:
      queue.defer(child)
      return {'batches': len(queue.batches)}

  def _children() -> dict[str, Any]:
    queue = queue_file().read()
    trails = {record['id']: record.get('trail_id') for record in quest.list_quests()['quests']}
    listed = []
    for child in queue.children:
      batch = queue.batch_for_child(child.number)
      entry: dict[str, Any] = {
        'child': child.number,
        'target': child.target,
        'state': 'running' if child.outcome is None else f'ended {child.outcome}',
        'queued': 0 if batch is None else len(batch.items),
      }
      if child.label is not None:
        entry['label'] = child.label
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
    llm_mcp.FunctionTool(read, name='read', description=_READ_DESCRIPTION),
    llm_mcp.FunctionTool(show, name='show', description=_SHOW_DESCRIPTION),
    llm_mcp.FunctionTool(answer, name='answer', description=_ANSWER_DESCRIPTION),
    llm_mcp.FunctionTool(ask, name='ask', description=_ASK_DESCRIPTION),
    llm_mcp.FunctionTool(note, name='note', description=_NOTE_DESCRIPTION),
    llm_mcp.FunctionTool(dismiss, name='dismiss', description=_DISMISS_DESCRIPTION),
    llm_mcp.FunctionTool(defer, name='defer', description=_DEFER_DESCRIPTION),
    llm_mcp.FunctionTool(children, name='children', description=_CHILDREN_DESCRIPTION),
  ]
  inbox_server = llm_mcp.InProcessMCPServer(NAMESPACE, tools)
  inbox_server.tool_universe = tuple(tool.name for tool in tools)
  return inbox_server
