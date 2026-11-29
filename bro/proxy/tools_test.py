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

  def ask(self, quest_id, text, client=None):
    self.asked += 1
    question_id = f'S{self.asked}'
    self._journal(quest_id, 'question', text, id=question_id)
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
  assert [(item.kind, item.text) for item in proxy.queue_file.read().items] == [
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

  assert len(proxy.queue_file.read().items) == 1


@pytest.mark.asyncio
async def test_a_chat_event_the_snapshot_covered_is_not_queued_when_offered_after_it(
  proxy, journal
):
  answered = _worker(4, 'question', 'start now?', id='A1')
  trimmed = _worker(2, 'notice', 'cloned the repo')
  journal.chat['Q1'] = [answered, _worker(5, 'reply', 'started', reply_to='S0')]
  await proxy('track', quest_id='Q1', label='first')
  queued = len(proxy.queue_file.read().items)

  proxy.deliver({**answered, 'mission': 'Q1'})
  proxy.deliver({**trimmed, 'mission': 'Q1'})
  proxy.deliver({**_worker(6, 'notice', 'pr opened'), 'mission': 'Q1'})

  texts = [item.text for item in proxy.queue_file.read().items]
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
  assert after_question['open']['text'] == 'pr opened'
  assert after_notice == {'open': None, 'queue_size': 0}


@pytest.mark.asyncio
async def test_an_answer_the_host_refuses_leaves_the_item_queued(proxy, journal):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  journal.refusing.add('Q1')

  with pytest.raises(Exception, match='did not receive it'):
    await proxy('answer', text='yes')

  assert (await proxy('status'))['open']['text'] == 'merge?'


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
  assert (await proxy('status'))['open']['text'] == 'merge?'


@pytest.mark.asyncio
async def test_an_answer_replies_to_the_open_counter_question_and_keeps_the_item(proxy, journal):
  journal.chat['Q1'] = [_worker(4, 'question', 'merge?', id='A1', pending=True)]
  await proxy('track', quest_id='Q1', label='first')
  asked = await proxy('ask', text='which branch?')
  proxy.deliver(
    {**_worker(200, 'question', 'main or dev?', id='C1', reply_to=asked['asked']), 'mission': 'Q1'}
  )

  status = await proxy('answer', text='main')

  assert journal.sent('Q1')[-1] == ('reply', 'C1', 'main')
  assert status['open']['text'] == 'merge?'
  assert status['open']['side_questions'] == [
    {
      'question': 'which branch?',
      'reply': 'main or dev?',
      'reply_is_a_question': True,
      'answered': True,
    },
  ]


@pytest.mark.asyncio
async def test_dismiss_refuses_an_item_the_child_still_waits_on(proxy, journal):
  journal.chat['Q1'] = [
    _worker(4, 'question', 'merge?', id='A1', pending=True),
    _worker(5, 'notice', 'pr opened'),
  ]
  await proxy('track', quest_id='Q1', label='first')
  with pytest.raises(Exception, match='answer it or cancel the child'):
    await proxy('dismiss')
  await proxy('answer', text='yes')

  asked = await proxy('ask', text='which pr?')
  proxy.deliver(
    {**_worker(200, 'question', 'the draft?', id='C1', reply_to=asked['asked']), 'mission': 'Q1'}
  )
  with pytest.raises(Exception, match='answer it or cancel the child'):
    await proxy('dismiss')

  await proxy('answer', text='yes, the draft')
  assert (await proxy('dismiss'))['queue_size'] == 0


@pytest.mark.asyncio
async def test_an_end_item_is_dismissed_rather_than_answered(proxy, journal, monkeypatch):
  await proxy('track', quest_id='Q1', label='first')
  monkeypatch.setattr(quest, 'query_quest', lambda client, quest_id: {'id': quest_id})
  monkeypatch.setattr(quest, 'answer_of', lambda record: 'done')
  proxy.deliver({'seq': 7, 'mission': 'Q1', 'transition': 'ended', 'outcome': 'ok'})

  with pytest.raises(Exception, match='dismiss its report'):
    await proxy('answer', text='ok')
  assert (await proxy('dismiss'))['queue_size'] == 0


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
          assert status['open']['text'] == 'merge?'
