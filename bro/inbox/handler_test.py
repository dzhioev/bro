import contextlib

import pytest

from bro import quest
from bro.inbox import handler as inbox_handler
from bro.inbox.state import QueueFile
from bro.watch_handlers import OfferedEvent, Verdict, WatchLine

_DEFAULT = (WatchLine('mission Q1 (bro to arch) asks go? (question A1)', wakes=True),)


def _offered(event: dict, default: tuple[WatchLine, ...] = _DEFAULT) -> OfferedEvent:
  return OfferedEvent(event, 'ROOT', False, default)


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
    queue.track('Q1', 'arch', 'L3.5 sweep', None)
    queue.track('Q2', 'eyebro', None, None)
  return inbox_handler.handler(tmp_path)


def test_a_childs_message_queues_and_wakes_under_its_number_and_name(handler, tmp_path):
  verdict = handler.handle(_offered(_message(1, 'Q1', 'question', 'go?', id='A1')))

  assert verdict == Verdict(
    (WatchLine('inbox (1) L3.5 sweep: mission Q1 (bro to arch) asks go? (question A1)', True),),
    stop=True,
  )
  [item] = QueueFile(tmp_path).read().batch_for(1, None).items
  assert (item.kind, item.question_id) == ('question', 'A1')


def test_a_memo_keeps_its_quiet_line_under_the_childs_name(handler, tmp_path):
  quiet = (WatchLine('mission Q2 (bro to eyebro) sends memo halfway', wakes=False),)

  verdict = handler.handle(_offered(_message(1, 'Q2', 'memo', 'halfway'), quiet))

  assert verdict == Verdict(
    (WatchLine('inbox (2) eyebro: mission Q2 (bro to eyebro) sends memo halfway', False),),
    stop=True,
  )
  queue = QueueFile(tmp_path).read()
  assert queue.batches == [] and queue.child(2).latest_memo == 'halfway'


def test_the_sessions_own_reply_settles_the_question_without_a_line(handler, tmp_path):
  handler.handle(_offered(_message(1, 'Q2', 'question', 'reviewing PR 1500?', id='A1')))
  own_reply = {
    **_message(2, 'Q2', 'reply', 'ok', reply_to='A1'),
    'from': 'owner',
  }

  assert handler.handle(_offered(own_reply, ())) == Verdict(stop=True)
  assert QueueFile(tmp_path).read().batches == []


def test_an_event_applied_before_emits_nothing_again(handler):
  event = _message(1, 'Q1', 'notice', 'pr opened')
  handler.handle(_offered(event))
  assert handler.handle(OfferedEvent(event, 'ROOT', True, _DEFAULT)) == Verdict(stop=True)


@pytest.mark.parametrize(
  'event',
  [
    _message(1, 'Q9', 'question', 'untracked?', id='A9'),
    {'seq': 1, 'mission': 'Q1', 'parent': 'ROOT', 'transition': 'started'},
    {**_message(1, 'Q1', 'notice', 'mine'), 'from': 'owner'},
    {'seq': 1, 'mission': 'Q1', 'parent': 'ROOT', 'transition': 'refused', 'reason': 'talk'},
  ],
  ids=['untracked-child', 'service-mark', 'own-notice', 'refusal'],
)
def test_events_the_inbox_does_not_take_go_on_down_the_stack(handler, event):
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
  ended = (WatchLine(f'mission Q2 (bro to eyebro) ended {outcome}', wakes=True),)

  verdict = handler.handle(
    _offered(
      {'seq': 3, 'mission': 'Q2', 'parent': 'ROOT', 'transition': 'ended', 'outcome': outcome},
      ended,
    )
  )

  assert verdict == Verdict(
    (WatchLine(f'inbox (2) eyebro: mission Q2 (bro to eyebro) ended {outcome}', True),),
    stop=True,
  )
  queue = QueueFile(tmp_path).read()
  [result] = queue.batch_for(2, None).items
  assert (queue.child(2).outcome, result.kind, result.text) == (expected[0], 'result', expected[1])
