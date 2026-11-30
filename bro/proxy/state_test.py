import pytest

from bro.proxy.state import ProxyError, Queue, QueueFile, SideQuestion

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


def _queued(queue: Queue) -> list[tuple[int, list[str]]]:
  return [
    (batch.child, [item.text for item in batch.items])
    for batch in sorted(queue.batches, key=lambda batch: batch.position)
  ]


@pytest.fixture
def queue() -> Queue:
  queue = Queue()
  for quest_id in ('Q1', 'Q2', 'Q3'):
    queue.track(quest_id, f'child {quest_id}', None)
  return queue


def test_interleaved_arrivals_join_each_childs_batch_without_changing_its_place(queue):
  assert queue.apply(_message('Q2', 'notice', 'opened')) == 'open'
  assert queue.apply(_message('Q3', 'notice', 'draft')) is None
  assert queue.apply(_message('Q2', 'notice', 'pushed fixes')) == 'updated'
  assert queue.apply(_message('Q3', 'question', 'which base?', id='A3')) is None
  assert queue.apply(_message('Q2', 'question', 'ship it?', id='A2')) == 'updated'
  assert _queued(queue) == [
    (2, ['opened', 'pushed fixes', 'ship it?']),
    (3, ['draft', 'which base?']),
  ]

  queue.defer(2)
  assert queue.apply(_message('Q2', 'notice', 'CI passed')) is None
  assert queue.batch_for(None, None).child == 3
  assert _queued(queue) == [
    (3, ['draft', 'which base?']),
    (2, ['opened', 'pushed fixes', 'ship it?', 'CI passed']),
  ]


def test_side_reply_reopens_the_whole_parked_batch_without_reordering_its_items(queue):
  queue.apply(_message('Q1', 'notice', 'PR open'))
  queue.apply(_message('Q1', 'question', 'ship?', id='A1'))
  batch = queue.batch_for(None, None)
  _, question = batch.items
  question.side_questions.append(SideQuestion('S1', 'why?'))
  batch.parked = True

  assert queue.apply(_message('Q2', 'notice', 'other child')) == 'open'
  assert queue.apply(_message('Q1', 'notice', 'CI passed')) is None
  assert queue.apply(_message('Q1', 'question', 'which tests?', id='C1', reply_to='S1')) == 'reply'
  assert queue.open_batch() is batch
  assert [item.text for item in batch.items] == ['PR open', 'ship?', 'CI passed']
  assert [(item, pending) for item, pending, _ in batch.questions()] == [
    (question, 'A1'),
    (question, 'C1'),
  ]


def test_an_end_replaces_the_childs_items_in_place_and_keeps_them_in_order(queue):
  queue.apply(_message('Q1', 'notice', 'one'))
  queue.apply(_message('Q2', 'question', 'two?', id='A2'))
  queue.apply(_message('Q1', 'notice', 'three'))

  assert queue.apply(_ended('Q1'), outcome_of=_outcome('finished')) == 'updated'

  assert _queued(queue) == [(1, ['finished']), (2, ['two?'])]
  [end] = queue.batch_for(None, None).items
  assert [item.text for item in end.replaced] == ['one', 'three']
  assert queue.child(1).outcome == 'ok'


def test_an_end_surfaces_when_it_cuts_off_an_outstanding_side_question(queue):
  queue.apply(_message('Q1', 'question', 'ship?', id='A1'))
  queue.apply(_message('Q2', 'notice', 'pr opened'))
  batch = queue.batch_for(2, None)
  [item] = batch.items
  item.side_questions.append(SideQuestion('S2', 'which pr?'))
  batch.parked = True

  assert queue.apply(_ended('Q2'), outcome_of=_outcome('finished')) == 'open'
  [end] = queue.batch_for(None, None).items
  assert end.kind == 'end'
  assert end.replaced == [item]
  assert queue.find_item(item.id, replaced=True) == (batch, item)


def test_a_memo_records_the_childs_latest_progress_without_changing_the_batch(queue):
  queue.apply(_message('Q1', 'notice', 'started'))
  assert queue.apply(_message('Q1', 'memo', 'halfway')) is None
  assert _queued(queue) == [(1, ['started'])]
  assert queue.child(1).latest_memo == 'halfway'


def test_an_event_applied_twice_changes_nothing_the_second_time(queue):
  event = _message('Q1', 'question', 'merge?', id='A1')
  assert queue.apply(event) == 'open'
  assert queue.apply(event) is None
  assert _queued(queue) == [(1, ['merge?'])]


@pytest.mark.parametrize('role', ['question', 'reply'])
def test_a_response_to_a_removed_item_queues_on_its_own(queue, role):
  queue.apply(_message('Q1', 'notice', 'pr opened'))
  batch = queue.batch_for(None, None)
  [item] = batch.items
  item.side_questions.append(SideQuestion('S1', 'which branch?'))
  queue.settle(batch, None)

  assert queue.apply(_message('Q1', role, 'main', id='C1', reply_to='S1')) == 'open'
  assert _queued(queue) == [(1, ['main'])]
  [new] = queue.batch_for(None, None).items
  assert new.kind == role and new.id != item.id


def test_an_import_queues_the_waiting_questions_without_a_wake(queue):
  assert queue.apply(_message('Q1', 'question', 'go?', id='A1'), import_only=True) is None
  assert _queued(queue) == [(1, ['go?'])]


@pytest.mark.parametrize(
  'operation,refusal',
  [
    (lambda queue: queue.batch_for(None, None), 'queue is empty'),
    (lambda queue: queue.batch_for(9, None), r'no child \(9\)'),
    (lambda queue: queue.batch_for(1, None), r'child \(1\) has no batch'),
    (lambda queue: queue.defer(1), r'child \(1\) has no batch'),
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
    'child-without-batch',
    'defer-without-batch',
    'track-twice',
    'untracked',
    'lifecycle',
  ],
)
def test_an_operation_outside_the_queue_rules_is_refused(queue, operation, refusal):
  with pytest.raises(ProxyError, match=refusal):
    operation(queue)


def test_the_queue_file_keeps_a_parked_batch_and_its_status_line(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'first', 'https://x')
    queue.apply(_message('Q1', 'notice', 'started'))
    queue.apply(_message('Q1', 'notice', 'ready'))
    batch = queue.batch_for(None, None)
    batch.items[1].side_questions.append(SideQuestion('S1', 'when?'))
    batch.parked = True
    shown = queue.batch_view(batch)

  reread = queue_file.read()
  assert reread.status_view() == {'open': None, 'queue_size': 1}
  assert reread.batch_view(reread.batch_for(1, None)) == shown
  assert queue_file.status_file.read_text() == 'proxy: 1 queued'

  with queue_file.changing() as queue:
    queue.settle(queue.batch_for(1, None), None)
  assert queue_file.status_file.read_text() == ''


def test_a_change_that_raises_leaves_the_queue_file_as_it_was(tmp_path):
  queue_file = QueueFile(tmp_path)
  with queue_file.changing() as queue:
    queue.track('Q1', 'first', None)
  with pytest.raises(ProxyError), queue_file.changing() as queue:
    queue.track('Q2', 'other', None)
    queue.batch_for(None, None)
  assert [child.quest_id for child in queue_file.read().children] == ['Q1']


def test_a_malformed_queue_file_fails_its_read(tmp_path):
  (tmp_path / 'queue.json').write_text('{"children": []}')
  with pytest.raises(ProxyError, match='malformed queue'):
    QueueFile(tmp_path).read()
