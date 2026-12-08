import asyncio
import contextlib
from dataclasses import dataclass, field

import pytest

from bro import mission, quest, summon, watches
from bro.broker import brotocol
from bro.broker.client import Client
from bro.broker.environment import BROKER_CHANNEL, BROKER_MISSION, BROKER_TALK
from bro.broker.transport import connect
from bro.broker.transports.tcp import LOCAL_HOST
from bro.inbox import tools as inbox_tools
from bro.inbox.handler import handler as inbox_handler
from bro.inbox.state import QueueFile
from bro.quest_test_helper import TIMEOUT, running_live_broker
from bro.watch_handlers import OfferedEvent


@dataclass
class _Journal:
  """the quest surface the tools reach: each quest's retained chat, with the
  host journaling what this session sends unless it refuses it, as it refuses
  a message to a child that has ended."""

  chat: dict[str, list[dict]] = field(default_factory=dict)
  refusing: set[str] = field(default_factory=set)
  # quests whose sends are journaled but whose receipt never comes back
  unconfirmed: set[str] = field(default_factory=set)
  sequence: int = 100
  asked: int = 0

  def _journal(self, quest_id, role, text, **fields) -> dict:
    if quest_id in self.refusing:
      raise quest.QuestError('no live mission')
    self.sequence += 1
    entry = {
      'seq': self.sequence,
      'mission': quest_id,
      'transition': 'message',
      'from': 'owner',
      'role': role,
      'head': {'text': text},
      **fields,
    }
    self.chat.setdefault(quest_id, []).append(entry)
    if quest_id in self.unconfirmed:
      raise mission.MessageUnconfirmed('the host did not confirm the message: channel closed')
    return entry

  def reply(self, quest_id, question_id, text, client=None):
    self._journal(quest_id, 'reply', text, reply_to=question_id)
    return quest_id

  def say(self, quest_id, role, text, client=None):
    self._journal(quest_id, role, text)
    return quest_id

  def ask(self, quest_id, text, client=None, *, about=None):
    self.asked += 1
    question_id = f'S{self.asked}'
    entry = self._journal(quest_id, 'question', text, id=question_id)
    if about is not None:
      entry['head']['about'] = about
    return quest.Asked(quest_id, question_id)

  def list_quests(self):
    return {'quests': [{'id': 'Q1', 'trail_id': 'T1'}, {'id': 'Q2'}]}

  def sent(self, quest_id) -> list[tuple]:
    return [
      (entry['role'], entry.get('reply_to'), entry['head']['text'])
      for entry in self.chat.get(quest_id, ())
    ]


@pytest.fixture
def journal(monkeypatch):
  fake = _Journal()
  for name in ('reply', 'say', 'ask', 'list_quests'):
    monkeypatch.setattr(quest, name, getattr(fake, name))
  return fake


_SEQUENCE = iter(range(1, 10_000))


def _worker(mission_id: str, role: str, text: str, **fields) -> dict:
  return {
    'seq': next(_SEQUENCE),
    'mission': mission_id,
    'transition': 'message',
    'from': 'worker',
    'role': role,
    'head': {'text': text},
    **fields,
  }


@dataclass
class _Inbox:
  """the inbox tools over one watch store, called by name."""

  store: watches.Store
  server: object

  @property
  def queue_file(self) -> QueueFile:
    return QueueFile.of(self.store)

  def track(self, quest_id: str, label: str) -> None:
    with self.queue_file.changing() as queue:
      queue.track(quest_id, 'dev', label, None)

  async def __call__(self, name: str, **arguments):
    tools = {tool.name: tool for tool in await self.server.list_tools()}  # type: ignore[attr-defined]
    return await tools[name].call(arguments)

  def deliver(self, event: dict) -> None:
    """offer `event` to the inbox handler as the session watch's producer would."""
    inbox_handler(self.queue_file.directory).handle(OfferedEvent(event, 'ROOT', False, ()))


def _texts(batch):
  return [item['text'] for item in batch['items']]


def _question(batch, number=1):
  question = batch['questions'][number - 1]
  assert question['number'] == number
  return {'item_id': question['item_id'], 'question_id': question['question_id']}


@pytest.fixture
def inbox():
  with watches.Owner.temporary() as owner:
    server = inbox_tools.server(lambda: owner.store)
    with contextlib.closing(server):
      tracked = _Inbox(owner.store, server)
      tracked.track('Q1', 'first')
      tracked.track('Q2', 'second')
      yield tracked


@pytest.mark.asyncio
async def test_show_takes_the_first_unseen_batch_and_marks_it_shown(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'pr opened'))
  inbox.deliver(_worker('Q2', 'notice', 'draft ready'))

  first = await inbox('show')
  second = await inbox('show')

  assert (first['batch']['child'], first['others']) == (1, 1)
  assert [item['unseen'] for item in first['batch']['items']] == [True]
  assert second['batch']['child'] == 2
  assert await inbox('show') == {'batch': None, 'others': 2}
  again = await inbox('show', unseen=False)
  assert again['batch']['child'] == 1
  assert [item['unseen'] for item in again['batch']['items']] == [False]
  assert (await inbox('read'))['batches'] == 2


@pytest.mark.asyncio
async def test_an_answer_settles_only_what_was_shown(inbox, journal):
  inbox.deliver(_worker('Q1', 'question', 'is 200 lx for the room?', id='A1'))
  answered = await inbox('answer', text='the whole room', child=1, question_id='A1', on_behalf=True)
  assert answered['item']['kind'] == 'answered'
  inbox.deliver(_worker('Q1', 'question', 'retry through the browser? (1) yes (2) skip', id='A2'))
  shown = (await inbox('show'))['batch']
  assert _texts(shown) == ['is 200 lx for the room?', 'retry through the browser? (1) yes (2) skip']
  inbox.deliver(_worker('Q1', 'question', 'which maker next?', id='A3'))

  await inbox('answer', text='yes', batch_id=shown['batch_id'])

  assert journal.sent('Q1') == [('reply', 'A1', 'the whole room'), ('reply', 'A2', 'yes')]
  remaining = (await inbox('read', child=1))['batch']
  assert _texts(remaining) == ['which maker next?']
  assert [item['unseen'] for item in remaining['items']] == [True]


@pytest.mark.asyncio
async def test_an_action_reaches_the_batch_it_names_not_the_first_in_line(inbox, journal):
  inbox.deliver(_worker('Q1', 'question', 'which color?', id='A1'))
  inbox.deliver(_worker('Q2', 'question', 'which shade?', id='A2'))
  await inbox('show')
  second = (await inbox('show'))['batch']

  for tool in ('answer', 'ask', 'dismiss'):
    with pytest.raises(Exception, match='select a batch'):
      await inbox(tool, **({} if tool == 'dismiss' else {'text': 'blue'}))
  await inbox('answer', text='blue', batch_id=second['batch_id'])

  assert journal.sent('Q1') == []
  assert journal.sent('Q2') == [('reply', 'A2', 'blue')]


@pytest.mark.asyncio
async def test_a_side_question_survives_acknowledging_the_presentation_it_followed(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'pr opened'))
  shown = (await inbox('show'))['batch']
  asked = await inbox('ask', text='which pr?', batch_id=shown['batch_id'])

  await inbox('dismiss', batch_id=shown['batch_id'], through=shown['through'])
  inbox.deliver(_worker('Q1', 'reply', 'the draft', reply_to=asked['asked']))

  [item] = (await inbox('read', child=1))['batch']['items']
  assert item['item_id'] == asked['item_id']
  assert item['side_questions'][0]['reply'] == 'the draft'


@pytest.mark.asyncio
async def test_an_answer_with_several_shown_questions_needs_one_named(inbox, journal):
  inbox.deliver(_worker('Q1', 'question', 'merge?', id='A1'))
  inbox.deliver(_worker('Q1', 'question', 'roll out?', id='A2'))
  shown = (await inbox('show'))['batch']

  with pytest.raises(Exception, match='several questions'):
    await inbox('answer', text='yes', batch_id=shown['batch_id'])
  await inbox('answer', text='roll it out', **_question(shown, 2))

  assert journal.sent('Q1') == [('reply', 'A2', 'roll it out')]
  assert _texts((await inbox('read', child=1))['batch']) == ['merge?']


@pytest.mark.asyncio
async def test_an_answer_to_a_batch_of_shown_reports_sends_a_notice(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'pr opened'))
  with pytest.raises(Exception, match='shows no question or report'):
    await inbox('answer', text='thanks', child=1)
  await inbox('show')

  assert await inbox('answer', text='thanks', child=1) == {'batches': 0}
  assert journal.sent('Q1') == [('notice', None, 'thanks')]


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'failure,reason', [('refusing', 'did not receive it'), ('unconfirmed', 'did not confirm')]
)
async def test_a_send_the_host_does_not_confirm_leaves_the_batch(inbox, journal, failure, reason):
  inbox.deliver(_worker('Q1', 'question', 'merge?', id='A1'))
  await inbox('show')
  before = await inbox('read', child=1)
  getattr(journal, failure).add('Q1')

  for tool, fields in (('answer', {}), ('answer', {'on_behalf': True}), ('ask', {})):
    with pytest.raises(Exception, match=reason):
      await inbox(tool, text='yes', child=1, **fields)

  assert await inbox('read', child=1) == before


@pytest.mark.asyncio
async def test_the_sessions_reply_through_another_client_settles_the_question(inbox, journal):
  inbox.deliver(_worker('Q1', 'question', 'reviewing PR 1500 as eyebro-bot', id='A1'))

  quest.reply('Q1', 'A1', 'ok')
  [own_reply] = journal.chat['Q1']
  inbox.deliver(own_reply)

  assert (await inbox('read'))['batches'] == 0


@pytest.mark.asyncio
async def test_an_answer_through_the_inbox_is_applied_once(inbox, journal):
  inbox.deliver(_worker('Q1', 'question', 'merge?', id='A1'))
  inbox.deliver(_worker('Q1', 'notice', 'ci green'))
  await inbox('answer', text='yes', child=1, question_id='A1', on_behalf=True)
  [own_reply] = journal.chat['Q1']

  inbox.deliver(own_reply)

  batch = (await inbox('read', child=1))['batch']
  assert [(item['kind'], item.get('answer')) for item in batch['items']] == [
    ('answered', 'yes'),
    ('notice', None),
  ]


@pytest.mark.asyncio
async def test_on_behalf_answers_only_a_question_the_child_asked(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'pr opened'))
  with pytest.raises(Exception, match='question the child asked'):
    await inbox('answer', text='thanks', child=1, on_behalf=True)
  assert journal.sent('Q1') == []


@pytest.mark.asyncio
async def test_a_side_question_parks_the_batch_until_the_reply_brings_it_to_the_front(
  inbox, journal
):
  inbox.deliver(_worker('Q1', 'question', 'merge?', id='A1'))
  shown = (await inbox('show'))['batch']
  inbox.deliver(_worker('Q2', 'notice', 'other child'))

  asked = await inbox('ask', text='which tests?', **_question(shown))

  assert journal.chat['Q1'][-1]['head']['about'] == 'A1'
  assert (await inbox('read'))['first']['child'] == 2
  inbox.deliver(_worker('Q1', 'reply', 'unit and lint', reply_to=asked['asked']))
  first = (await inbox('show'))['batch']
  assert first['child'] == 1
  [item] = first['items']
  assert item['side_questions'] == [
    {'question_id': asked['asked'], 'question': 'which tests?', 'reply': 'unit and lint'}
  ]


@pytest.mark.asyncio
async def test_dismiss_removes_a_consumed_item_or_clears_shown_reports(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'verdict: approve'))
  inbox.deliver(_worker('Q2', 'question', 'deploy?', id='A2'))
  inbox.deliver(_worker('Q2', 'notice', 'staging green'))
  verdict = (await inbox('read', child=1))['batch']['items'][0]

  assert (await inbox('dismiss', item_id=verdict['item_id']))['batches'] == 1
  await inbox('show', child=2)
  inbox.deliver(_worker('Q2', 'notice', 'prod ready'))
  await inbox('dismiss', child=2)

  assert _texts((await inbox('read', child=2))['batch']) == ['deploy?', 'prod ready']
  question = (await inbox('read', child=2))['batch']['items'][0]
  with pytest.raises(Exception, match='waits on an answer'):
    await inbox('dismiss', item_id=question['item_id'])
  assert journal.sent('Q2') == []


@pytest.mark.asyncio
async def test_a_note_marks_its_item_unseen_again(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'pushed 1 commit'))
  [item] = (await inbox('show'))['batch']['items']

  noted = await inbox('note', item_id=item['item_id'], text='pulled 1 commit into your tree')

  assert noted['item']['note'] == 'pulled 1 commit into your tree'
  assert (await inbox('show'))['batch']['child'] == 1


@pytest.mark.asyncio
async def test_an_ended_childs_question_cannot_be_answered(monkeypatch, inbox, journal):
  monkeypatch.setattr(
    'bro.inbox.handler.outcome_of', lambda event: ('ok', 'done before the answer')
  )
  inbox.deliver(_worker('Q1', 'question', 'merge?', id='A1'))
  await inbox('show')
  inbox.deliver({'seq': next(_SEQUENCE), 'mission': 'Q1', 'transition': 'ended', 'outcome': 'ok'})

  for tool in ('answer', 'ask'):
    with pytest.raises(Exception, match=r'child \(1\) has ended ok'):
      await inbox(tool, text='yes', child=1)

  shown = (await inbox('show'))['batch']
  assert (shown['outcome'], _texts(shown)) == ('ok', ['done before the answer'])
  assert [prior['text'] for prior in shown['items'][0]['replaced']] == ['merge?']


@pytest.mark.asyncio
async def test_defer_moves_a_batch_back_and_children_lists_every_child(inbox, journal):
  inbox.deliver(_worker('Q1', 'notice', 'first'))
  inbox.deliver(_worker('Q2', 'notice', 'second'))
  inbox.deliver(_worker('Q2', 'memo', 'halfway'))

  await inbox('defer', child=1)

  assert (await inbox('read'))['first']['child'] == 2
  assert await inbox('children') == {
    'children': [
      {
        'child': 1,
        'target': 'dev',
        'label': 'first',
        'state': 'running',
        'queued': 1,
        'trail_id': 'T1',
      },
      {
        'child': 2,
        'target': 'dev',
        'label': 'second',
        'state': 'running',
        'queued': 1,
        'latest_memo': 'halfway',
      },
    ]
  }


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['answer', 'dismiss'])
async def test_settling_returns_the_side_exchanges_it_removed(inbox, journal, action):
  original = (
    _worker('Q1', 'question', 'merge?', id='A1')
    if action == 'answer'
    else _worker('Q1', 'notice', 'pr opened')
  )
  inbox.deliver(original)
  shown = (await inbox('show'))['batch']
  asked = await inbox('ask', text='which pr?', batch_id=shown['batch_id'])
  inbox.deliver(_worker('Q1', 'reply', 'the draft', reply_to=asked['asked']))
  await inbox('show')

  fields = {'text': 'yes', **_question(shown)} if action == 'answer' else {}
  settled = await inbox(action, batch_id=asked['batch_id'], **fields)

  [resolved] = settled['resolved_items']
  assert resolved['item_id'] == asked['item_id']
  [side] = resolved['side_questions']
  assert (side['question_id'], side['reply']) == (asked['asked'], 'the draft')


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
      [question] = quest.open_questions(asked, awaiting='owner')

      with watches.Owner.temporary() as owner:
        server = inbox_tools.server(lambda: owner.store)
        with contextlib.closing(server):
          tracked = _Inbox(owner.store, server)
          tracked.track(child_endpoint.quest, 'first')
          [entry] = [
            entry
            for entry in quest.history(child_endpoint.quest).messages
            if entry.get('id') == question.id
          ]
          tracked.deliver({**entry, 'mission': child_endpoint.quest})
          await tracked('show')

          monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
          child.result(child_endpoint.quest, {'outcome': 'ok', 'value': 'done'})
          monkeypatch.setenv(BROKER_MISSION, root_endpoint.quest)
          ended = quest.check(child_endpoint.quest, wait=True, timeout=TIMEOUT)
          assert ended.answer == 'done', ended
          # the sender's liveness read still sees the child running, as it does
          # when the child ends between that read and the send
          monkeypatch.setattr(mission, 'query_mission', lambda client, mission_id: asked)

          with pytest.raises(Exception, match='did not receive it'):
            await tracked('answer', text='yes', child=1)

          assert _texts((await tracked('read', child=1))['batch']) == ['merge?']
