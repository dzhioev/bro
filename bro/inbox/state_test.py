import fcntl

import pytest

from bro import watch_handlers, watches
from bro.inbox import HANDLER_NAME
from bro.inbox.state import InboxError, Queue, QueueFile, SideQuestion, launch_tracked

_SEQUENCE = iter(range(100, 10_000))


def _message(mission: str, role: str, text: str, **fields) -> dict:
  return {
    'seq': next(_SEQUENCE),
    'mission': mission,
    'transition': 'message',
    'from': 'worker',
    'role': role,
    'head': {'text': text},
    **fields,
  }


def _own_reply(mission: str, reply_to: str) -> dict:
  return {
    'seq': next(_SEQUENCE),
    'mission': mission,
    'transition': 'message',
    'from': 'owner',
    'role': 'reply',
    'head': {'text': 'answered elsewhere'},
    'reply_to': reply_to,
  }


def _ended(mission: str) -> dict:
  return {'seq': next(_SEQUENCE), 'mission': mission, 'transition': 'ended', 'outcome': 'ok'}


def _outcome(text: str, outcome: str = 'ok'):
  return lambda event: (outcome, text)


def _queued(queue: Queue) -> list[tuple[int, list[str]]]:
  return [
    (batch.child, [item.text for item in batch.items])
    for batch in sorted(queue.batches, key=lambda batch: batch.position)
  ]


@pytest.fixture
def queue() -> Queue:
  queue = Queue()
  for quest_id in ('Q1', 'Q2', 'Q3'):
    queue.track(quest_id, 'dev', f'child {quest_id}', None)
  return queue


def test_interleaved_arrivals_join_each_childs_batch_without_changing_its_place(queue):
  queue.apply(_message('Q2', 'notice', 'opened'))
  queue.apply(_message('Q3', 'notice', 'draft'))
  queue.apply(_message('Q2', 'notice', 'pushed fixes'))
  queue.apply(_message('Q3', 'question', 'which base?', id='A3'))
  queue.apply(_message('Q2', 'question', 'ship it?', id='A2'))
  assert _queued(queue) == [
    (2, ['opened', 'pushed fixes', 'ship it?']),
    (3, ['draft', 'which base?']),
  ]

  queue.defer(2)
  queue.apply(_message('Q2', 'notice', 'CI passed'))
  assert queue.first_ready().child == 3
  assert _queued(queue) == [
    (3, ['draft', 'which base?']),
    (2, ['opened', 'pushed fixes', 'ship it?', 'CI passed']),
  ]


def test_a_child_without_a_label_goes_by_its_target():
  queue = Queue()
  assert queue.track('Q1', 'arch', None, None).name == 'arch'
  assert queue.track('Q2', 'arch', 'L3.5 sweep', None).name == 'L3.5 sweep'


def test_a_side_reply_reopens_the_parked_batch_at_the_front_without_reordering_its_items(queue):
  queue.apply(_message('Q1', 'notice', 'PR open'))
  queue.apply(_message('Q1', 'question', 'ship?', id='A1'))
  batch = queue.batch_for(1, None)
  _, question = batch.items
  question.side_questions.append(SideQuestion('S1', 'why?'))
  batch.parked = True
  queue.apply(_message('Q2', 'notice', 'other child'))
  queue.apply(_message('Q1', 'notice', 'CI passed'))
  assert queue.first_ready().child == 2

  queue.apply(_message('Q1', 'question', 'which tests?', id='C1', reply_to='S1'))

  assert queue.first_ready() is batch
  assert [item.text for item in batch.items] == ['PR open', 'ship?', 'CI passed']
  assert [(item, pending) for item, pending, _ in batch.questions()] == [
    (question, 'A1'),
    (question, 'C1'),
  ]


def test_a_result_replaces_the_childs_items_in_place_and_keeps_them_in_order(queue):
  queue.apply(_message('Q1', 'notice', 'one'))
  queue.apply(_message('Q2', 'question', 'two?', id='A2'))
  queue.apply(_message('Q1', 'notice', 'three'))

  queue.apply(_ended('Q1'), outcome_of=_outcome('finished'))

  assert _queued(queue) == [(1, ['finished']), (2, ['two?'])]
  [result] = queue.batch_for(1, None).items
  assert result.kind == 'result'
  assert [item.text for item in result.replaced] == ['one', 'three']
  assert queue.child(1).outcome == 'ok'


def test_a_result_that_strands_a_side_question_moves_its_batch_to_the_front(queue):
  queue.apply(_message('Q1', 'question', 'ship?', id='A1'))
  queue.apply(_message('Q2', 'notice', 'pr opened'))
  batch = queue.batch_for(2, None)
  [item] = batch.items
  item.side_questions.append(SideQuestion('S2', 'which pr?'))
  batch.parked = True

  queue.apply(_ended('Q2'), outcome_of=_outcome('finished'))

  [result] = queue.first_ready().items
  assert result.kind == 'result' and result.replaced == [item]
  assert queue.find_item(item.id, replaced=True) == (batch, item)


def test_a_memo_records_the_childs_latest_progress_without_an_item(queue):
  queue.apply(_message('Q1', 'notice', 'started'))
  assert queue.apply(_message('Q1', 'memo', 'halfway')) is queue.child(1)
  assert _queued(queue) == [(1, ['started'])]
  assert queue.child(1).latest_memo == 'halfway'


def test_an_event_applied_twice_changes_nothing_the_second_time(queue):
  event = _message('Q1', 'question', 'merge?', id='A1')
  assert queue.apply(event) is queue.child(1)
  assert queue.apply(event) is None
  assert _queued(queue) == [(1, ['merge?'])]


@pytest.mark.parametrize('role', ['question', 'reply'])
def test_a_response_to_a_removed_item_queues_on_its_own(queue, role):
  queue.apply(_message('Q1', 'notice', 'pr opened'))
  batch = queue.batch_for(1, None)
  [item] = batch.items
  item.side_questions.append(SideQuestion('S1', 'which branch?'))
  queue.settle(batch, batch.through)

  queue.apply(_message('Q1', role, 'main', id='C1', reply_to='S1'))

  [new] = queue.batch_for(1, None).items
  assert (new.kind, new.text) == (role, 'main') and new.id != item.id


def test_the_sessions_own_reply_removes_a_question_with_no_side_exchange(queue):
  queue.apply(_message('Q1', 'question', 'reviewing PR 1500 as eyebro-bot', id='A1'))
  queue.apply(_message('Q2', 'notice', 'other'))

  queue.apply(_own_reply('Q1', 'A1'))

  assert queue.batch_for_child(1) is None
  assert _queued(queue) == [(2, ['other'])]


def test_the_sessions_own_reply_keeps_a_question_with_a_side_exchange_as_unseen(queue):
  queue.apply(_message('Q1', 'question', 'merge?', id='A1'))
  batch = queue.batch_for(1, None)
  [item] = batch.items
  item.side_questions.append(SideQuestion('S1', 'green?', reply='yes'))
  queue.show(batch)

  queue.apply(_own_reply('Q1', 'A1'))

  assert batch.items == [item] and batch.questions() == []
  assert batch.unseen()


def test_a_reply_to_a_question_already_answered_changes_nothing(queue):
  queue.apply(_message('Q1', 'question', 'is 200 lx for the room?', id='A1'))
  batch = queue.batch_for(1, None)
  [item] = batch.items
  queue.answer_on_behalf(item, 'the whole room')
  revision = item.revision

  queue.apply(_own_reply('Q1', 'A1'))

  assert batch.items == [item]
  assert (item.kind, item.answer, item.revision) == ('answered', 'the whole room', revision)


def test_settling_clears_only_reports_through_the_shown_boundary(queue):
  queue.apply(_message('Q1', 'notice', 'shown'))
  queue.apply(_message('Q1', 'question', 'merge?', id='A1'))
  batch = queue.batch_for(1, None)
  queue.show(batch)
  queue.apply(_message('Q1', 'notice', 'unseen'))
  _, question, _ = batch.items
  question.original_answered = True

  queue.settle(batch, batch.shown_through, answered=question)

  assert [item.text for item in batch.items] == ['unseen']


def test_showing_moves_the_boundary_and_a_change_makes_the_batch_unseen_again(queue):
  queue.apply(_message('Q1', 'notice', 'pr opened'))
  queue.apply(_message('Q2', 'notice', 'other'))
  first = queue.first_ready(unseen=True)
  queue.show(first)
  assert queue.first_ready(unseen=True).child == 2
  assert queue.first_ready().child == 1

  queue.note(first.items[0].id, 'pulled 1 commit into your tree')

  assert queue.first_ready(unseen=True) is first


def test_an_item_with_an_unanswered_question_cannot_be_dismissed(queue):
  queue.apply(_message('Q1', 'question', 'merge?', id='A1'))
  queue.apply(_message('Q1', 'notice', 'verdict: approve'))
  question, verdict = queue.batch_for(1, None).items

  with pytest.raises(InboxError, match='waits on an answer'):
    queue.dismiss(question.id)
  assert queue.dismiss(verdict.id) is verdict
  assert queue.batch_for(1, None).items == [question]


@pytest.mark.parametrize(
  'operation,refusal',
  [
    (lambda queue: queue.batch_for(None, None), 'select a batch'),
    (lambda queue: queue.batch_for(9, None), r'no child \(9\)'),
    (lambda queue: queue.batch_for(1, None), r'child \(1\) has no batch'),
    (lambda queue: queue.defer(1), r'child \(1\) has no batch'),
    (lambda queue: queue.note(5, 'x'), 'not in the inbox'),
    (lambda queue: queue.track('Q1', 'dev', 'again', None), 'already tracked'),
    (lambda queue: queue.apply(_message('Q9', 'notice', 'x')), 'not a tracked child'),
    (
      lambda queue: queue.apply({**_message('Q1', 'notice', 'x'), 'transition': 'started'}),
      'no chat, end or reply',
    ),
  ],
  ids=[
    'no-selection',
    'unknown-child',
    'child-without-batch',
    'defer-without-batch',
    'note-unknown-item',
    'track-twice',
    'untracked',
    'lifecycle',
  ],
)
def test_an_operation_outside_the_queue_rules_is_refused(queue, operation, refusal):
  with pytest.raises(InboxError, match=refusal):
    operation(queue)


def test_the_queue_file_keeps_its_batches_and_its_indicator(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'dev', 'first', 'https://x')
    queue.apply(_message('Q1', 'notice', 'started'))
    queue.apply(_message('Q1', 'notice', 'ready'))
    batch = queue.batch_for(1, None)
    batch.items[1].side_questions.append(SideQuestion('S1', 'when?'))
    batch.parked = True
    queue.show(batch)
    shown = queue.batch_view(batch)

  reread = queue_file.read()
  assert reread.first_ready() is None
  assert reread.batch_view(reread.batch_for(1, None)) == shown
  assert queue_file.status_file.read_text() == '>1'

  with queue_file.changing() as queue:
    batch = queue.batch_for(1, None)
    queue.settle(batch, batch.through)
  assert queue_file.status_file.read_text() == ''


def test_a_change_that_raises_leaves_the_queue_file_as_it_was(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'dev', 'first', None)
  with pytest.raises(InboxError), queue_file.changing() as queue:
    queue.track('Q2', 'dev', 'other', None)
    queue.batch_for(None, None)
  assert [child.quest_id for child in queue_file.read().children] == ['Q1']


def test_a_malformed_queue_file_fails_its_read(tmp_path):
  (tmp_path / 'queue.json').write_text('{"children": []}')
  with pytest.raises(InboxError, match='malformed queue'):
    QueueFile(tmp_path).read()


@pytest.fixture
def store():
  with watches.Owner.temporary() as owner:
    yield owner.store


def test_an_armed_inbox_tracks_the_launched_child_with_the_queue_locked_throughout(store):
  watch_handlers.add(store, HANDLER_NAME)
  queue_file = QueueFile.of(store)

  def launch() -> str:
    with queue_file.lock_file.open('a') as lock, pytest.raises(BlockingIOError):
      fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    return 'Q1'

  assert launch_tracked(store, launch, target='arch', label='L3.5 sweep', url='https://t/1') == 'Q1'

  [child] = queue_file.read().children
  assert (child.number, child.quest_id, child.name, child.url) == (
    1,
    'Q1',
    'L3.5 sweep',
    'https://t/1',
  )


def test_a_launch_that_fails_tracks_nothing(store):
  watch_handlers.add(store, HANDLER_NAME)

  def denied() -> str:
    raise RuntimeError('summon denied')

  with pytest.raises(RuntimeError, match='denied'):
    launch_tracked(store, denied, target='arch', label=None, url=None)
  assert QueueFile.of(store).read().children == []


@pytest.mark.parametrize('kept', [True, False], ids=['unarmed', 'no-session-watch'])
def test_an_unarmed_inbox_launches_untracked_and_refuses_a_label_or_link(store, kept):
  launched = []

  def launch() -> str:
    launched.append(True)
    return 'Q1'

  inbox_store = store if kept else None
  assert launch_tracked(inbox_store, launch, target='arch', label=None, url=None) == 'Q1'
  for fields in ({'label': 'sweep', 'url': None}, {'label': None, 'url': 'https://t/1'}):
    with pytest.raises(InboxError, match='has not armed'):
      launch_tracked(inbox_store, launch, target='arch', **fields)
  assert launched == [True]
  assert QueueFile.of(store).read().children == []


@pytest.mark.parametrize('label', ['', '  ', 'two\nlines', 'trailing\n', 'carriage\r'])
def test_a_label_is_one_line_checked_before_the_launch(store, label):
  watch_handlers.add(store, HANDLER_NAME)
  with pytest.raises(InboxError, match='one non-empty line'):
    launch_tracked(store, lambda: pytest.fail('launched'), target='arch', label=label, url=None)
