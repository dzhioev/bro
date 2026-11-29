import pytest

from bro.proxy.state import ProxyError, Queue, QueueFile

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


def _ended(mission: str) -> dict:
  return {'seq': next(_SEQUENCE), 'mission': mission, 'transition': 'ended', 'outcome': 'ok'}


def _outcome(text: str, outcome: str = 'ok'):
  return lambda event: (outcome, text)


def _queued(queue: Queue) -> list[tuple[int, str, str]]:
  return [(item.child, item.kind, item.text) for item in queue.items]


@pytest.fixture
def queue() -> Queue:
  queue = Queue()
  for quest_id in ('Q1', 'Q2', 'Q3'):
    queue.track(quest_id, f'child {quest_id}', None)
  return queue


def test_the_worked_example_wakes_only_when_the_open_item_changes_or_gains_a_reply(queue):
  assert queue.apply(_message('Q2', 'question', 'ship it?', id='A1')) == 'open'
  assert queue.apply(_message('Q3', 'notice', 'pr opened')) is None
  assert _queued(queue) == [(2, 'question', 'ship it?'), (3, 'notice', 'pr opened')]

  item = queue.item_for(None)
  queue.record_side_question(item.id, 'S1', 'what does it cost?')
  assert queue.item_for(None).child == 3

  assert queue.apply(_message('Q2', 'reply', 'nothing', reply_to='S1')) == 'reply'
  assert queue.item_for(None) is item
  assert item.side_questions[0].reply == 'nothing'

  queue.resolve(queue.item_for(None).id)
  assert queue.apply(_ended('Q1'), outcome_of=_outcome('done')) is None
  assert _queued(queue) == [(3, 'notice', 'pr opened'), (1, 'end', 'done')]

  queue.defer(3)
  assert _queued(queue) == [(1, 'end', 'done'), (3, 'notice', 'pr opened')]
  queue.resolve(queue.item_for(None).id)

  assert queue.apply(_ended('Q3'), outcome_of=_outcome('crashed', 'failed')) == 'open'
  (end,) = queue.items
  assert (end.child, end.kind, end.text) == (3, 'end', 'crashed')
  assert queue.item_view(end)['replaced'] == [{'kind': 'notice', 'text': 'pr opened'}]
  assert queue.child(3).outcome == 'failed'


def test_an_end_takes_the_place_of_the_earliest_item_it_replaces(queue):
  queue.apply(_message('Q1', 'notice', 'one'))
  queue.apply(_message('Q2', 'question', 'two?', id='A2'))
  queue.apply(_message('Q1', 'notice', 'three'))

  queue.apply(_ended('Q1'), outcome_of=_outcome('finished'))

  assert _queued(queue) == [(1, 'end', 'finished'), (2, 'question', 'two?')]
  assert [item.text for item in queue.items[0].replaced] == ['one', 'three']


def test_an_end_surfaces_when_it_cuts_off_an_outstanding_side_question(queue):
  queue.apply(_message('Q1', 'question', 'ship?', id='A1'))
  queue.apply(_message('Q2', 'notice', 'pr opened'))
  queue.record_side_question(queue.item_for(2).id, 'S2', 'which pr?')

  assert queue.apply(_ended('Q2'), outcome_of=_outcome('finished')) == 'open'
  assert queue.item_for(None).kind == 'end'
  assert queue.item_view(queue.item_for(None))['replaced'] == [
    {'kind': 'notice', 'text': 'pr opened'}
  ]
  assert queue.item_for(1).text == 'ship?'


def test_a_memo_records_the_childs_latest_progress_and_queues_nothing(queue):
  assert queue.apply(_message('Q1', 'memo', 'halfway')) is None
  assert queue.items == []
  assert queue.child(1).latest_memo == 'halfway'


def test_an_event_applied_twice_changes_nothing_the_second_time(queue):
  event = _message('Q1', 'question', 'merge?', id='A1')
  assert queue.apply(event) == 'open'
  assert queue.apply(event) is None
  assert len(queue.items) == 1


def test_a_counter_question_to_a_side_question_joins_its_item_and_waits_for_an_answer(queue):
  queue.apply(_message('Q1', 'question', 'approve?', id='A1'))
  item = queue.item_for(None)
  queue.record_side_question(item.id, 'S1', 'which branch?')

  assert queue.apply(_message('Q1', 'question', 'main or dev?', id='C1', reply_to='S1')) == 'reply'

  assert queue.item_for(None) is item
  assert len(queue.items) == 1
  counter = item.open_counter_question()
  assert counter is not None and counter.counter_question_id == 'C1'


def test_an_answer_goes_to_the_counter_question_that_arrived_last(queue):
  queue.apply(_message('Q1', 'question', 'merge?', id='A1'))
  item = queue.item_for(None)
  queue.record_side_question(item.id, 'S1', 'which branch?')
  queue.record_side_question(item.id, 'S2', 'which tests?')

  queue.apply(_message('Q1', 'question', 'unit or e2e?', id='C2', reply_to='S2'))
  assert queue.apply(_message('Q1', 'question', 'main or dev?', id='C1', reply_to='S1')) == 'reply'

  counter = item.open_counter_question()
  assert counter is not None and counter.counter_question_id == 'C1'
  marked = [
    side for side in queue.item_view(item)['side_questions'] if side.get('receives_the_answer')
  ]
  assert [side['reply'] for side in marked] == ['main or dev?']
  counter.counter_answered = True
  following = item.open_counter_question()
  assert following is not None and following.counter_question_id == 'C2'


def test_a_counter_question_to_a_side_question_whose_item_is_resolved_queues_as_a_question(queue):
  queue.apply(_message('Q1', 'notice', 'pr opened'))
  item = queue.item_for(None)
  queue.record_side_question(item.id, 'S1', 'which base?')
  queue.resolve(item.id)

  assert queue.apply(_message('Q1', 'question', 'main or dev?', id='C1', reply_to='S1')) == 'open'

  (late,) = queue.items
  assert (late.kind, late.question_id) == ('question', 'C1')


def test_a_reply_to_a_side_question_whose_item_is_resolved_queues_on_its_own(queue):
  queue.apply(_message('Q1', 'question', 'approve?', id='A1'))
  item = queue.item_for(None)
  queue.record_side_question(item.id, 'S1', 'which branch?')
  queue.resolve(item.id)

  assert queue.apply(_message('Q1', 'reply', 'main', reply_to='S1')) == 'open'
  assert _queued(queue) == [(1, 'reply', 'main')]


def test_an_import_queues_the_waiting_questions_without_a_wake(queue):
  assert queue.apply(_message('Q1', 'question', 'go?', id='A1'), import_only=True) is None
  assert _queued(queue) == [(1, 'question', 'go?')]


@pytest.mark.parametrize(
  'operation,refusal',
  [
    (lambda queue: queue.item_for(None), 'queue is empty'),
    (lambda queue: queue.item_for(9), r'no child \(9\)'),
    (lambda queue: queue.item_for(1), r'child \(1\) has no item'),
    (lambda queue: queue.defer(1), r'child \(1\) has no item'),
    (lambda queue: queue.track('Q1', 'again', None), 'already tracked'),
    (lambda queue: queue.apply(_message('Q9', 'notice', 'x')), 'not a tracked child'),
    (
      lambda queue: queue.apply({**_message('Q1', 'notice', 'x'), 'transition': 'started'}),
      'no chat or end',
    ),
  ],
  ids=[
    'empty',
    'unknown-child',
    'child-without-items',
    'defer-without-items',
    'track-twice',
    'untracked',
    'lifecycle',
  ],
)
def test_an_operation_outside_the_queue_rules_is_refused(queue, operation, refusal):
  with pytest.raises(ProxyError, match=refusal):
    operation(queue)


def test_the_queue_file_keeps_the_queue_and_its_status_line(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'first', 'https://x')
    queue.apply(_message('Q1', 'question', 'go?', id='A1'))
    item_id = queue.item_for(None).id
    queue.record_side_question(item_id, 'S1', 'why?')

  reread = queue_file.read()
  assert reread.status_view() == {'open': None, 'queue_size': 1}
  assert reread.item_view(reread.item_for(1)) == {
    'item_id': item_id,
    'child': 1,
    'label': 'first',
    'url': 'https://x',
    'kind': 'question',
    'answer_question_id': 'A1',
    'text': 'go?',
    'parked': True,
    'side_questions': [{'question_id': 'S1', 'question': 'why?'}],
  }
  assert queue_file.status_file.read_text() == 'proxy: 1 queued'

  with queue_file.changing() as queue:
    queue.resolve(item_id)
  assert queue_file.status_file.read_text() == ''


def test_a_change_that_raises_leaves_the_queue_file_as_it_was(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'first', None)
  with pytest.raises(ProxyError), queue_file.changing() as queue:
    queue.track('Q2', 'other', None)
    queue.item_for(None)
  assert [child.quest_id for child in queue_file.read().children] == ['Q1']


def test_a_malformed_queue_file_fails_its_read(tmp_path):
  (tmp_path / 'queue.json').write_text('{"children": []}')
  with pytest.raises(ProxyError, match='malformed queue'):
    QueueFile(tmp_path).read()
