import contextlib

import pytest

from bro import quest
from bro.proxy import handler as proxy_handler
from bro.proxy.state import QueueFile, SideQuestion
from bro.watch_handlers import OfferedEvent, Verdict, WatchLine

_DEFAULT = (WatchLine('the default rendering', wakes=True),)


def _offered(event: dict) -> OfferedEvent:
  return OfferedEvent(event, 'ROOT', False, _DEFAULT)


def _message(seq: int, mission: str, role: str, text: str, **fields) -> dict:
  return {
    'seq': seq,
    'mission': mission,
    'parent': 'ROOT',
    'transition': 'message',
    'from': 'worker',
    'role': role,
    'head': {'text': text},
    **fields,
  }


@pytest.fixture
def handler(tmp_path):
  with QueueFile(tmp_path).changing() as queue:
    queue.track('Q1', 'first', None)
    queue.track('Q2', 'second', None)
  return proxy_handler.handler(tmp_path)


def test_only_arrivals_in_the_open_batch_wake_the_session(handler):
  assert handler.handle(_offered(_message(1, 'Q1', 'question', 'go?', id='A1'))) == Verdict(
    (WatchLine('proxy: (1) is open', wakes=True),), stop=True
  )
  assert handler.handle(_offered(_message(2, 'Q2', 'notice', 'pr opened'))) == Verdict(stop=True)
  assert handler.handle(_offered(_message(3, 'Q1', 'notice', 'ci passed'))) == Verdict(
    (WatchLine('proxy: (1) was updated', wakes=True),), stop=True
  )


def test_arrivals_open_with_all_existing_batches_parked_and_replies_wake_ahead_of_them(
  handler, tmp_path
):
  handler.handle(_offered(_message(1, 'Q1', 'question', 'go?', id='A1')))
  with QueueFile(tmp_path).changing() as queue:
    batch = queue.batch_for(None, None)
    [item] = batch.items
    item.side_questions.append(SideQuestion('S1', 'why?'))
    batch.parked = True

  assert handler.handle(_offered(_message(2, 'Q2', 'notice', 'pr opened'))) == Verdict(
    (WatchLine('proxy: (2) is open', wakes=True),), stop=True
  )
  assert handler.handle(
    _offered(_message(3, 'Q1', 'reply', 'tests pass', reply_to='S1'))
  ) == Verdict((WatchLine('proxy: (1) has a reply', wakes=True),), stop=True)


@pytest.mark.parametrize(
  'event',
  [
    _message(1, 'Q9', 'question', 'untracked?', id='A9'),
    {'seq': 1, 'mission': 'Q1', 'parent': 'ROOT', 'transition': 'started'},
    {**_message(1, 'Q1', 'notice', 'mine'), 'from': 'owner'},
    {'seq': 1, 'mission': 'Q1', 'parent': 'ROOT', 'transition': 'refused', 'reason': 'talk'},
  ],
  ids=['untracked-child', 'service-mark', 'own-message', 'refusal'],
)
def test_events_the_queue_does_not_take_go_on_down_the_stack(handler, event):
  assert handler.handle(_offered(event)) == Verdict()


def _record(quest_id):
  return {'id': quest_id, 'state': 'ended'}


def _unreadable(client, quest_id):
  raise quest.QuestError('broker channel closed')


def _failed_result(record):
  raise quest.QuestError('summon raised: no tests')


@pytest.mark.parametrize(
  'outcome,query,interpret,expected',
  [
    (
      'ok',
      lambda client, quest_id: _record(quest_id),
      lambda record: 'merged as abc',
      ('ok', 'merged as abc'),
    ),
    (
      'failed',
      lambda client, quest_id: _record(quest_id),
      _failed_result,
      ('failed', 'summon raised: no tests'),
    ),
    (
      'ok',
      _unreadable,
      None,
      ('ok', 'the child ended ok, but its record could not be read: broker channel closed'),
    ),
  ],
  ids=['answered', 'failed', 'unreadable'],
)
def test_an_end_queues_the_outcome_its_event_carries_with_the_text_read_from_the_journal(
  monkeypatch, handler, tmp_path, outcome, query, interpret, expected
):
  monkeypatch.setattr(quest, 'open_client', contextlib.nullcontext)
  monkeypatch.setattr(quest, 'query_quest', query)
  monkeypatch.setattr(quest, 'answer_of', interpret)

  verdict = handler.handle(
    _offered(
      {'seq': 3, 'mission': 'Q2', 'parent': 'ROOT', 'transition': 'ended', 'outcome': outcome}
    )
  )

  assert verdict == Verdict((WatchLine('proxy: (2) is open', wakes=True),), stop=True)
  queue = QueueFile(tmp_path).read()
  [end] = queue.batch_for(2, None).items
  assert (queue.child(2).outcome, end.text) == expected
