import asyncio
import contextlib
import fcntl
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Optional

import pytest

from bro import mission, quest, summon, watch_handlers, watches
from bro.broker import brotocol
from bro.broker.client import Client
from bro.broker.environment import BROKER_CHANNEL, BROKER_MISSION, BROKER_TALK
from bro.broker.transport import connect
from bro.broker.transports.tcp import LOCAL_HOST
from bro.proxy import HANDLER_NAME, tools as proxy_tools
from bro.proxy.handler import handler as proxy_handler
from bro.proxy.state import QueueFile
from bro.quest_test_helper import TIMEOUT, running_live_broker
from bro.watch_handlers import OfferedEvent


@dataclass
class _Journal:
  """the quest surface the tools reach: each quest's retained chat, with the
  host journaling what this session sends unless it refuses it, as it refuses
  a message to a child that has ended."""

  chat: dict[str, list[dict]] = field(default_factory=dict)
  ended: set[str] = field(default_factory=set)
  refusing: set[str] = field(default_factory=set)
  # quests whose sends are journaled but whose receipt never comes back
  unconfirmed: set[str] = field(default_factory=set)
  on_history: Optional[Callable[[], None]] = None
  sequence: int = 100
  asked: int = 0

  def history(self, quest_id, client=None):
    if self.on_history is not None:
      self.on_history()
    entries = tuple(self.chat.get(quest_id, ()))
    chat_seq = max((entry['seq'] for entry in entries), default=0)
    return quest.History(quest_id, (), entries, chat_seq=chat_seq, ended=quest_id in self.ended)

  def _journal(self, quest_id, role, text, **fields):
    if quest_id in self.refusing:
      raise quest.QuestError('no live mission')
    self.sequence += 1
    self.chat.setdefault(quest_id, []).append(
      {
        'seq': self.sequence,
        'transition': 'message',
        'from': 'owner',
        'role': role,
        'head': {'text': text},
        **fields,
      }
    )
    if quest_id in self.unconfirmed:
      raise mission.MessageUnconfirmed('the host did not confirm the message: channel closed')

  def reply(self, quest_id, question_id, text, client=None):
    self._journal(quest_id, 'reply', text, reply_to=question_id)
    return quest_id

  def say(self, quest_id, role, text, client=None):
    self._journal(quest_id, role, text)
    return quest_id

  def ask(self, quest_id, text, client=None, *, about=None):
    self.asked += 1
    question_id = f'S{self.asked}'
    self._journal(quest_id, 'question', text, id=question_id)
    if about is not None:
      self.chat[quest_id][-1]['head']['about'] = about
    return quest.Asked(quest_id, question_id)

  def list_quests(self):
    return {'quests': [{'id': 'Q1', 'trail_id': 'T1'}, {'id': 'Q2'}]}

  def sent(self, quest_id) -> list[tuple]:
    return [
      (entry['role'], entry.get('reply_to'), entry['head']['text'])
      for entry in self.chat.get(quest_id, ())
      if entry['from'] == 'owner'
    ]


def _worker(seq: int, role: str, text: str, **fields) -> dict:
  return {
    'seq': seq,
    'transition': 'message',
    'from': 'worker',
    'role': role,
    'head': {'text': text},
    **fields,
  }


@pytest.fixture
def journal(monkeypatch):
  fake = _Journal()
  for name in ('history', 'reply', 'say', 'ask', 'list_quests'):
    monkeypatch.setattr(quest, name, getattr(fake, name))
  monkeypatch.setattr(quest, 'own_quest', lambda: 'ROOT')
  return fake


@dataclass
class _Proxy:
  """the proxy tools over one watch store, called by name."""

  store: watches.Store
  server: object

  @property
  def queue_file(self) -> QueueFile:
    return QueueFile(watch_handlers.state_directory(self.store, HANDLER_NAME))

  async def __call__(self, name: str, **arguments):
    tools = {tool.name: tool for tool in await self.server.list_tools()}  # type: ignore[attr-defined]
    return await tools[name].call(arguments)

  def deliver(self, event: dict) -> None:
    """offer `event` to the proxy handler as the session watch's producer would."""
    proxy_handler(self.queue_file.directory).handle(OfferedEvent(event, 'ROOT', False, ()))


def _texts(batch):
  return [item['text'] for item in batch['items']]


def _question(batch, number=1):
  question = batch['questions'][number - 1]
  assert question['number'] == number
  return {'item_id': question['item_id'], 'question_id': question['question_id']}


def _shown(batch):
  return {'batch_id': batch['batch_id'], 'through': batch['through']}


@pytest.fixture
def proxy():
  with watches.Owner.temporary() as owner:
    server = proxy_tools.server(lambda: owner.store)
    with contextlib.closing(server):
      yield _Proxy(owner.store, server)


@pytest.mark.asyncio
async def test_tracking_imports_what_the_child_sent_but_answered_questions_and_stacks_the_handler(
  proxy, journal
):
  journal.chat['Q1'] = [
    _worker(6, 'question', 'which base?', id='A2', pending=True),
    _worker(4, 'question', 'start now?', id='A1'),
    _worker(5, 'notice', 'draft pr opened'),
  ]

  tracked = await proxy('track', quest_id='Q1', label='fix the board', url='https://t/1')

  assert tracked['child'] == 1
  assert [item['text'] for item in tracked['open']['items']] == ['draft pr opened', 'which base?']
  assert [(item.kind, item.text) for item in proxy.queue_file.read().batch_for(1, None).items] == [
    ('notice', 'draft pr opened'),
    ('question', 'which base?'),
  ]
  assert watch_handlers.stack(proxy.store) == (HANDLER_NAME, watch_handlers.DEFAULT_HANDLER)
  assert (await proxy('track', quest_id='Q2', label='second'))['child'] == 2


@pytest.mark.asyncio
async def test_tracking_reads_the_history_under_the_queue_lock_with_the_handler_stacked(
  proxy, journal
):
  observed = []

  def probe():
    with proxy.queue_file.lock_file.open('a') as lock:
      with pytest.raises(BlockingIOError):
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    observed.append(watch_handlers.stack(proxy.store)[0])

  journal.on_history = probe
  await proxy('track', quest_id='Q1', label='first')
  assert observed == [HANDLER_NAME]


@pytest.mark.asyncio
async def test_an_event_the_import_already_took_is_not_queued_again(proxy, journal):
  question = _worker(4, 'question', 'which base?', id='A1', pending=True)
  journal.chat['Q1'] = [question]
  await proxy('track', quest_id='Q1', label='first')

  proxy.deliver({**question, 'mission': 'Q1'})

  assert len(proxy.queue_file.read().batch_for(1, None).items) == 1


@pytest.mark.asyncio
async def test_a_chat_event_the_snapshot_covered_is_not_queued_when_offered_after_it(
  proxy, journal
):
  answered = _worker(4, 'question', 'start now?', id='A1')
  trimmed = _worker(2, 'notice', 'cloned the repo')
  journal.chat['Q1'] = [answered, _worker(5, 'reply', 'started', reply_to='S0')]
  await proxy('track', quest_id='Q1', label='first')
  queued = len(proxy.queue_file.read().batch_for(1, None).items)

  proxy.deliver({**answered, 'mission': 'Q1'})
  proxy.deliver({**trimmed, 'mission': 'Q1'})
  proxy.deliver({**_worker(6, 'notice', 'pr opened'), 'mission': 'Q1'})

  texts = [item.text for item in proxy.queue_file.read().batch_for(1, None).items]
  assert texts == ['started', 'pr opened'] and queued == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'quest_id,refusal',
  [('ROOT', 'the quest it answers'), ('Q3', 'has ended')],
  ids=['own-quest', 'ended'],
)
async def test_tracking_refuses_the_sessions_own_quest_and_an_ended_one(
  proxy, journal, quest_id, refusal
):
  journal.ended.add('Q3')
  with pytest.raises(Exception, match=refusal):
    await proxy('track', quest_id=quest_id, label='x')
  assert proxy.queue_file.read().children == []


@pytest.mark.asyncio
async def test_an_answer_replies_to_a_question_and_notices_anything_else_then_opens_the_next(
  proxy, journal
):
  journal.chat['Q1'] = [_worker(4, 'question', 'which base?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  await proxy('track', quest_id='Q2', label='second')
  proxy.deliver({**_worker(5, 'notice', 'pr opened'), 'mission': 'Q2'})

  after_question = await proxy('answer', text='master')
  after_notice = await proxy('answer', text='thanks')

  assert journal.sent('Q1') == [('reply', 'A1', 'master')]
  assert journal.sent('Q2') == [('notice', None, 'thanks')]
  assert _texts(after_question['open']) == ['pr opened']
  assert after_notice == {'open': None, 'queue_size': 0}


@pytest.mark.asyncio
async def test_an_answer_the_host_refuses_leaves_the_item_queued(proxy, journal):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  journal.refusing.add('Q1')

  with pytest.raises(Exception, match='did not receive it'):
    await proxy('answer', text='yes')

  assert _texts((await proxy('status'))['open']) == ['merge?']


@pytest.mark.asyncio
async def test_an_answer_whose_receipt_never_arrives_is_reported_unconfirmed_and_kept(
  proxy, journal
):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  journal.unconfirmed.add('Q1')

  with pytest.raises(Exception, match='did not confirm') as raised:
    await proxy('answer', text='yes')

  assert 'did not receive it' not in str(raised.value)
  assert _texts((await proxy('status'))['open']) == ['merge?']


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'failure,reason', [('refusing', 'did not receive'), ('unconfirmed', 'did not confirm')]
)
async def test_an_ask_parks_only_after_the_host_confirms_the_send(proxy, journal, failure, reason):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  before = await proxy('status')
  getattr(journal, failure).add('Q1')

  with pytest.raises(Exception, match=reason):
    await proxy('ask', text='green?')

  assert await proxy('status') == before


@pytest.mark.asyncio
async def test_one_answer_settles_the_reports_and_only_the_selected_question(proxy, journal):
  journal.chat['Q1'] = [
    _worker(4, 'notice', 'draft opened'),
    _worker(5, 'question', 'merge?', id='A1', pending=True),
    _worker(6, 'notice', 'tests green'),
    _worker(7, 'question', 'roll out?', id='A2', pending=True),
  ]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  assert _texts(shown) == ['draft opened', 'merge?', 'tests green', 'roll out?']
  with pytest.raises(Exception, match='multiple questions'):
    await proxy('answer', text='yes')
  assert journal.sent('Q1') == []

  status = await proxy('answer', text='roll it out', **_shown(shown), **_question(shown, 2))

  assert journal.sent('Q1') == [('reply', 'A2', 'roll it out')]
  assert _texts(status['open']) == ['merge?']
  assert (await proxy('answer', text='merge it'))['open'] is None


@pytest.mark.asyncio
async def test_an_answer_to_a_shown_question_leaves_new_items_and_new_side_replies(proxy, journal):
  journal.chat['Q1'] = [
    _worker(4, 'question', 'merge?', id='A1', pending=True),
    _worker(5, 'notice', 'draft opened'),
  ]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  await proxy('track', quest_id='Q2', label='second')
  asked = await proxy('ask', text='which tests?', **_question(shown))
  assert asked['open'] is None
  assert asked['queue_size'] == 1

  proxy.deliver({**_worker(200, 'notice', 'other child'), 'mission': 'Q2'})
  proxy.deliver({**_worker(201, 'notice', 'CI running'), 'mission': 'Q1'})
  still_parked = await proxy('status', child=1)
  assert _texts(still_parked['open']) == ['other child']
  assert still_parked['batch']['parked']
  proxy.deliver({**_worker(202, 'reply', 'unit tests', reply_to=asked['asked']), 'mission': 'Q1'})

  status = await proxy('answer', text='merge it', **_shown(shown), **_question(shown))

  assert journal.sent('Q1')[-1] == ('reply', 'A1', 'merge it')
  assert _texts(status['open']) == ['merge?', 'CI running']
  assert status['open']['questions'] == []
  [side] = status['open']['items'][0]['side_questions']
  assert side['reply'] == 'unit tests'
  with pytest.raises(Exception, match='no unanswered question'):
    await proxy('answer', text='wrong', **_shown(shown), **_question(shown))

  await proxy('ask', text='which unit tests?', item_id=status['open']['items'][0]['item_id'])
  assert journal.sent('Q1')[-1] == ('question', None, 'which unit tests?')
  assert 'about' not in journal.chat['Q1'][-1]['head']


@pytest.mark.asyncio
async def test_the_principals_answer_to_an_old_report_leaves_its_new_side_reply(proxy, journal):
  journal.chat['Q1'] = [_worker(4, 'notice', 'opened a draft')]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  asked = await proxy('ask', text='what is the link?')
  proxy.deliver({**_worker(200, 'reply', 'https://pr/1', reply_to=asked['asked']), 'mission': 'Q1'})

  status = await proxy('answer', text='please add the test plan', **_shown(shown))

  assert journal.sent('Q1')[-1] == ('notice', None, 'please add the test plan')
  [item] = status['open']['items']
  assert item['side_questions'][0]['reply'] == 'https://pr/1'


@pytest.mark.asyncio
async def test_a_new_arrival_does_not_keep_a_settled_reports_place_in_line(proxy, journal):
  journal.chat['Q1'] = [_worker(4, 'notice', 'draft opened')]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  await proxy('track', quest_id='Q2', label='second')
  proxy.deliver({**_worker(200, 'notice', 'other child'), 'mission': 'Q2'})
  proxy.deliver({**_worker(201, 'notice', 'CI passed'), 'mission': 'Q1'})

  after = await proxy('dismiss', **_shown(shown))

  assert _texts(after['open']) == ['other child']
  assert _texts((await proxy('dismiss', **_shown(after['open'])))['open']) == ['CI passed']


@pytest.mark.asyncio
async def test_a_report_answer_cannot_answer_a_later_question_or_clear_later_reports(
  proxy, journal
):
  journal.chat['Q1'] = [_worker(4, 'notice', 'PR opened')]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  proxy.deliver({**_worker(200, 'notice', 'CI green'), 'mission': 'Q1'})
  proxy.deliver({**_worker(201, 'question', 'merge?', id='A1'), 'mission': 'Q1'})

  status = await proxy('answer', text='thanks', **_shown(shown))

  assert journal.sent('Q1') == [('notice', None, 'thanks')]
  assert _texts(status['open']) == ['CI green', 'merge?']


@pytest.mark.asyncio
@pytest.mark.parametrize('with_report', [False, True], ids=['question-only', 'with-report'])
async def test_an_answer_can_retire_its_question_without_clearing_reports(
  proxy, journal, with_report
):
  messages = [_worker(5, 'question', 'did the other child finish?', id='A1', pending=True)]
  if with_report:
    messages.insert(0, _worker(4, 'notice', 'PR opened'))
  journal.chat['Q1'] = messages
  batch = (await proxy('track', quest_id='Q1', label='first'))['open']
  reply = 'the other child reported completion'

  status = await proxy(
    'answer', text=reply, batch_id=batch['batch_id'], through=0, **_question(batch)
  )

  assert journal.sent('Q1') == [('reply', 'A1', reply)]
  if with_report:
    assert status['open']['questions'] == []
    assert status['open']['items'] == [batch['items'][0]]
  else:
    assert status == {'open': None, 'queue_size': 0}


@pytest.mark.asyncio
async def test_an_answer_without_acknowledgment_leaves_its_pending_side_exchange(proxy, journal):
  journal.chat['Q1'] = [
    _worker(4, 'question', 'did the other child finish?', id='A1', pending=True)
  ]
  batch = (await proxy('track', quest_id='Q1', label='first'))['open']
  asked = await proxy('ask', text='which child?', **_question(batch))

  status = await proxy(
    'answer', text='yes', batch_id=batch['batch_id'], through=0, **_question(batch)
  )

  assert status == {'open': None, 'queue_size': 1}
  proxy.deliver({**_worker(200, 'reply', 'child two', reply_to=asked['asked']), 'mission': 'Q1'})
  after = (await proxy('status'))['open']
  assert after['questions'] == []
  [question] = after['items']
  [side] = question['side_questions']
  assert side['reply'] == 'child two'


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['A1', 'C1'])
async def test_an_answer_reaches_the_shown_question_after_a_newer_counter_question(
  proxy, journal, target
):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  original = (await proxy('track', quest_id='Q1', label='first'))['open']
  first = await proxy('ask', text='what tests?', **_question(original))
  second = await proxy('ask', text='what branch?', **_question(original))
  proxy.deliver(
    {**_worker(200, 'question', 'unit or e2e?', id='C1', reply_to=first['asked']), 'mission': 'Q1'}
  )
  earlier_counter = (await proxy('status'))['open']
  shown = original if target == 'A1' else earlier_counter
  proxy.deliver(
    {**_worker(201, 'question', 'main or dev?', id='C2', reply_to=second['asked']), 'mission': 'Q1'}
  )

  status = await proxy(
    'answer',
    text='principal’s words',
    **_shown(shown),
    **_question(shown, 1 if target == 'A1' else 2),
  )

  assert journal.sent('Q1')[-1] == ('reply', target, 'principal’s words')
  remaining = 'C1' if target == 'A1' else 'A1'
  assert [question['question_id'] for question in status['open']['questions']] == [remaining, 'C2']
  await proxy('answer', text='main', **_question(status['open'], 2))
  assert (await proxy('answer', text='final answer'))['open'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'reply', ['the draft', None], ids=['reply-before-end', 'end-without-reply']
)
async def test_a_side_exchange_is_readable_after_end_replaces_its_item(
  proxy, journal, monkeypatch, reply
):
  journal.chat['Q1'] = [_worker(4, 'notice', 'pr opened')]
  await proxy('track', quest_id='Q1', label='first')
  asked = await proxy('ask', text='which pr?')
  if reply is not None:
    proxy.deliver({**_worker(200, 'reply', reply, reply_to=asked['asked']), 'mission': 'Q1'})
  monkeypatch.setattr(quest, 'open_client', contextlib.nullcontext)
  monkeypatch.setattr(quest, 'query_quest', lambda client, quest_id: {'id': quest_id})
  monkeypatch.setattr(quest, 'answer_of', lambda record: 'done')
  proxy.deliver({'seq': 201, 'mission': 'Q1', 'transition': 'ended', 'outcome': 'ok'})

  status = await proxy('status', item_id=asked['item_id'])
  assert status['open']['items'][0]['kind'] == 'end'
  assert status['item'] is None
  [side] = status['replaced_item']['side_questions']
  assert side['question_id'] == asked['asked']
  assert side.get('reply') == reply


@pytest.mark.asyncio
async def test_dismiss_clears_only_shown_reports_without_sending_anything(proxy, journal):
  journal.chat['Q1'] = [
    _worker(4, 'notice', 'pr opened'),
    _worker(5, 'notice', 'tests green'),
    _worker(6, 'question', 'merge?', id='A1', pending=True),
  ]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  proxy.deliver({**_worker(200, 'notice', 'deployment ready'), 'mission': 'Q1'})

  status = await proxy('dismiss', **_shown(shown))

  assert _texts(status['open']) == ['merge?', 'deployment ready']
  assert journal.sent('Q1') == []
  assert _texts((await proxy('dismiss'))['open']) == ['merge?']
  with pytest.raises(Exception, match='answer it or cancel the child'):
    await proxy('dismiss')


@pytest.mark.asyncio
async def test_an_end_report_cannot_be_cleared_by_an_earlier_dismissal(proxy, journal, monkeypatch):
  journal.chat['Q1'] = [_worker(4, 'notice', 'pr opened')]
  shown = (await proxy('track', quest_id='Q1', label='first'))['open']
  monkeypatch.setattr(quest, 'open_client', contextlib.nullcontext)
  monkeypatch.setattr(quest, 'query_quest', lambda client, quest_id: {'id': quest_id})
  monkeypatch.setattr(quest, 'answer_of', lambda record: 'done')
  proxy.deliver({'seq': 7, 'mission': 'Q1', 'transition': 'ended', 'outcome': 'ok'})

  with pytest.raises(Exception, match='dismiss its report'):
    await proxy('answer', text='thanks', **_shown(shown))
  status = await proxy('dismiss', **_shown(shown))
  assert _texts(status['open']) == ['done']
  assert (await proxy('dismiss', **_shown(status['open'])))['queue_size'] == 0


@pytest.mark.asyncio
async def test_defer_moves_a_childs_items_to_the_back_and_children_lists_every_child(
  proxy, journal
):
  journal.chat['Q1'] = [_worker(4, 'question', 'first?', id='A1', pending=True)]
  journal.chat['Q2'] = [_worker(5, 'question', 'second?', id='A2', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  await proxy('track', quest_id='Q2', label='second')

  deferred = await proxy('defer', child=1)
  listed = await proxy('children')

  assert deferred['open']['child'] == 2
  assert listed == {
    'children': [
      {'child': 1, 'label': 'first', 'state': 'running', 'queued': 1, 'trail_id': 'T1'},
      {'child': 2, 'label': 'second', 'state': 'running', 'queued': 1},
    ]
  }


@pytest.mark.asyncio
async def test_an_answer_racing_the_childs_end_is_refused_by_the_live_journal(monkeypatch):
  async with running_live_broker() as (spawner, root_endpoint):
    with contextlib.ExitStack() as clients:
      root = clients.enter_context(
        Client(connect(root_endpoint.channel.host_endpoint.address(LOCAL_HOST)))
      )
      monkeypatch.setenv(BROKER_MISSION, root_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(root_endpoint.talk))
      child_request = root.send(
        quest.LAUNCH,
        {
          'target': 'dev',
          'prompt': 'work',
          'talk': ['owner.say', 'owner.question', 'worker.say', 'worker.question'],
        },
      )
      summon._await_acceptance(root, child_request)
      child_endpoint = await asyncio.to_thread(spawner.spawned.get, True, TIMEOUT)
      child = clients.enter_context(
        Client(connect(child_endpoint.channel.host_endpoint.address(LOCAL_HOST)))
      )
      monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(child_endpoint.talk))
      child.message(child_endpoint.quest, 'question', {'text': 'merge?'})

      monkeypatch.setenv(BROKER_MISSION, root_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(root_endpoint.talk))
      monkeypatch.setenv(BROKER_CHANNEL, root_endpoint.channel.host_endpoint.address(LOCAL_HOST))
      asked = quest.query_quest(root, child_endpoint.quest, wait_seconds=TIMEOUT, since=0)
      assert len(quest.open_questions(asked, awaiting='owner')) == 1, asked

      with watches.Owner.temporary() as owner:
        server = proxy_tools.server(lambda: owner.store)
        with contextlib.closing(server):
          tools = {tool.name: tool for tool in await server.list_tools()}
          await tools['track'].call({'quest_id': child_endpoint.quest, 'label': 'first'})

          monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
          child.result(child_endpoint.quest, {'outcome': 'ok', 'value': 'done'})
          monkeypatch.setenv(BROKER_MISSION, root_endpoint.quest)
          ended = quest.check(child_endpoint.quest, wait=True, timeout=TIMEOUT)
          assert ended.answer == 'done', ended
          # the sender's liveness read still sees the child running, as it does
          # when the child ends between that read and the send
          monkeypatch.setattr(mission, 'query_mission', lambda client, mission_id: asked)

          with pytest.raises(Exception, match='did not receive it'):
            await tools['answer'].call({'text': 'yes'})

          status = await tools['status'].call({})
          assert isinstance(status, dict)
          assert _texts(status['open']) == ['merge?']


@pytest.mark.asyncio
async def test_a_chained_proxy_can_present_another_batch_while_one_is_parked(proxy, monkeypatch):
  async with running_live_broker() as (spawner, root_endpoint):
    with contextlib.ExitStack() as scope:

      def activate(endpoint):
        address = endpoint.channel.host_endpoint.address(LOCAL_HOST)
        monkeypatch.setenv(BROKER_CHANNEL, address)
        monkeypatch.setenv(BROKER_MISSION, endpoint.quest)
        monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(endpoint.talk))

      async def launch():
        with quest.open_client() as parent:
          request = parent.send(
            quest.LAUNCH,
            {
              'target': 'dev',
              'prompt': 'work',
              'talk': ['owner.question', 'worker.question'],
            },
          )
          summon._await_acceptance(parent, request)
        return await asyncio.to_thread(spawner.spawned.get, True, TIMEOUT)

      activate(root_endpoint)
      inner_endpoint = await launch()
      activate(inner_endpoint)
      first_leaf = await launch()
      second_leaf = await launch()
      activate(first_leaf)
      first = quest.ask('self', 'merge?')
      activate(second_leaf)
      second = quest.ask('self', 'roll out?')

      activate(inner_endpoint)
      owner = scope.enter_context(watches.Owner.temporary())
      server = scope.enter_context(contextlib.closing(proxy_tools.server(lambda: owner.store)))
      inner_proxy = _Proxy(owner.store, server)
      shown = (await inner_proxy('track', quest_id=first_leaf.quest, label='first'))['open']
      await inner_proxy('track', quest_id=second_leaf.quest, label='second')
      first_presentation = quest.ask('self', 'merge?')

      activate(root_endpoint)
      shown_upstream = (await proxy('track', quest_id=inner_endpoint.quest, label='inner'))['open']
      side = await proxy('ask', text='which tests?', **_question(shown_upstream))
      assert side['open'] is None

      activate(inner_endpoint)
      conversation = quest.history('self')
      [incoming] = conversation.awaiting
      entry = next(entry for entry in conversation.messages if entry.get('id') == incoming.id)
      assert entry['head']['about'] == first_presentation.question_id
      assert 'reply_to' not in entry
      forwarded = await inner_proxy('ask', text=incoming.text, **_question(shown))
      following = forwarded['open']
      assert _question(shown)['question_id'] == first.question_id
      assert _question(following)['question_id'] == second.question_id
      second_presentation = quest.ask('self', 'roll out?')

      activate(root_endpoint)
      conversation = quest.history(inner_endpoint.quest)
      assert [question.id for question in conversation.awaiting] == [
        first_presentation.question_id,
        second_presentation.question_id,
      ]
      entry = next(
        entry
        for entry in conversation.messages
        if entry.get('id') == second_presentation.question_id
      )
      proxy.deliver({**entry, 'mission': inner_endpoint.quest})
      outer = await proxy('status', child=1)
      assert outer['open'] is None
      assert _texts(outer['batch']) == ['merge?', 'roll out?']
      await proxy('answer', text='roll it out', **_question(outer['batch'], 2))

      activate(inner_endpoint)
      conversation = quest.history('self')
      [reply] = [entry for entry in conversation.messages if entry['role'] == 'reply']
      assert reply['reply_to'] == second_presentation.question_id
      await inner_proxy(
        'answer', text=reply['head']['text'], **_shown(following), **_question(following)
      )

      activate(second_leaf)
      [reply] = [entry for entry in quest.history('self').messages if entry['role'] == 'reply']
      assert (reply['reply_to'], reply['head']['text']) == (second.question_id, 'roll it out')
      activate(first_leaf)
      assert {question.id for question in quest.history('self').awaiting} == {forwarded['asked']}


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['answer', 'dismiss'])
@pytest.mark.parametrize(
  'reply', ['the draft', None], ids=['reply-before-removal', 'removed-without-reply']
)
async def test_local_removal_returns_the_final_side_exchange(proxy, journal, action, reply):
  original = (
    _worker(4, 'question', 'merge?', id='A1', pending=True)
    if action == 'answer'
    else _worker(4, 'notice', 'pr opened')
  )
  journal.chat['Q1'] = [original]
  journal.chat['Q2'] = [_worker(5, 'question', 'deploy?', id='A2', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  await proxy('track', quest_id='Q2', label='second')
  asked = await proxy('ask', text='which pr?')
  assert _texts(asked['open']) == ['deploy?']
  if reply is not None:
    proxy.deliver({**_worker(200, 'reply', reply, reply_to=asked['asked']), 'mission': 'Q1'})

  fields = (
    {'text': 'yes', 'item_id': asked['item_id'], 'question_id': 'A1'} if action == 'answer' else {}
  )
  status = await proxy(action, batch_id=asked['batch_id'], **fields)

  assert _texts(status['open']) == ['deploy?']
  assert status['queue_size'] == 1
  [resolved] = status['resolved_items']
  assert resolved['item_id'] == asked['item_id']
  [side] = resolved['side_questions']
  assert side['question_id'] == asked['asked']
  assert side.get('reply') == reply
