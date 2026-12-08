import asyncio
import contextlib

import pytest

from bro import mission, quest, summon, watches
from bro.broker import brotocol
from bro.broker.client import Client
from bro.broker.environment import BROKER_CHANNEL, BROKER_MISSION, BROKER_TALK
from bro.broker.transport import connect
from bro.broker.transports.tcp import LOCAL_HOST
from bro.quest_test_helper import (
  TIMEOUT,
  entry,
  next_message,
  quest_record,
  reply,
  reply_empty_watch_replay,
  running_live_broker,
  running_server,
)


@pytest.mark.asyncio
async def test_watch_arm_replays_live_broker_chat_and_streams_a_racing_message_once(monkeypatch):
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
          'talk': ['owner.say', 'owner.question', 'worker.question'],
        },
      )
      summon._await_acceptance(root, child_request)
      child_endpoint = await asyncio.to_thread(spawner.spawned.get, True, TIMEOUT)
      root.message(child_endpoint.quest, 'notice', {'text': 'start with docs'})

      child = clients.enter_context(
        Client(connect(child_endpoint.channel.host_endpoint.address(LOCAL_HOST)))
      )
      monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(child_endpoint.talk))
      own = quest.query_quest(child, child_endpoint.quest, wait_seconds=1, since=0)
      before_race = own['chat_seq']
      grandchild_request = child.send(
        quest.LAUNCH,
        {'target': 'reviewer', 'prompt': 'review', 'talk': ['worker.question', 'worker.say']},
      )
      summon._await_acceptance(child, grandchild_request)
      grandchild_endpoint = await asyncio.to_thread(spawner.spawned.get, True, TIMEOUT)
      grandchild = clients.enter_context(
        Client(connect(grandchild_endpoint.channel.host_endpoint.address(LOCAL_HOST)))
      )
      monkeypatch.setenv(BROKER_MISSION, grandchild_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(grandchild_endpoint.talk))
      grandchild_question = grandchild.message(
        grandchild_endpoint.quest, 'question', {'text': 'ship this?'}
      )
      grandchild.message(grandchild_endpoint.quest, 'notice', {'text': 'ready at https://x'})
      grandchild.message(grandchild_endpoint.quest, 'memo', {'text': 'halfway'})

      monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(child_endpoint.talk))
      finisher_request = child.send(
        quest.LAUNCH, {'target': 'reviewer', 'prompt': 'preview', 'talk': ['worker.say']}
      )
      summon._await_acceptance(child, finisher_request)
      finisher_endpoint = await asyncio.to_thread(spawner.spawned.get, True, TIMEOUT)
      finisher = clients.enter_context(
        Client(connect(finisher_endpoint.channel.host_endpoint.address(LOCAL_HOST)))
      )
      monkeypatch.setenv(BROKER_MISSION, finisher_endpoint.quest)
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(finisher_endpoint.talk))
      finisher.message(finisher_endpoint.quest, 'notice', {'text': 'preview at https://done'})
      finisher.result(finisher_endpoint.quest, {'outcome': 'ok', 'value': 'done'})
      monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
      finished = quest.query_quest(child, finisher_endpoint.quest, wait_seconds=TIMEOUT)
      assert finished['state'] == 'ended', finished

      monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
      monkeypatch.setenv(BROKER_CHANNEL, child_endpoint.channel.host_endpoint.address(LOCAL_HOST))
      monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(child_endpoint.talk))
      quest.query_quest(child, grandchild_endpoint.quest, wait_seconds=1, since=0)
      original_read = mission._read_value
      raced = False

      def inject_racing_message(client, kind, args, *, timeout):
        nonlocal raced
        value = original_read(client, kind, args, timeout=timeout)
        if not raced and kind == 'events' and args == {}:
          raced = True
          monkeypatch.setenv(BROKER_MISSION, root_endpoint.quest)
          monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(root_endpoint.talk))
          root.message(child_endpoint.quest, 'notice', {'text': 'also run lint'})
          quest.query_quest(root, child_endpoint.quest, wait_seconds=1, since=before_race)
          monkeypatch.setenv(BROKER_MISSION, child_endpoint.quest)
          monkeypatch.setenv(BROKER_TALK, brotocol.encode_talk(child_endpoint.talk))
        return value

      monkeypatch.setattr(mission, '_read_value', inject_racing_message)
      with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
        assert await asyncio.to_thread(next, watch) == (
          'before the watch: summoner sends notice start with docs'
        )
        assert await asyncio.to_thread(next, watch) == (
          f'before the watch: mission {grandchild_endpoint.quest} (bro to reviewer) '
          f'asks ship this? (question {grandchild_question.id})'
        )
        assert await asyncio.to_thread(next, watch) == (
          f'before the watch: mission {grandchild_endpoint.quest} (bro to reviewer) '
          'sends notice ready at https://x'
        )
        assert await asyncio.to_thread(next, watch) == (
          f'before the watch: mission {finisher_endpoint.quest} (bro to reviewer) '
          'sends notice preview at https://done'
        )
        assert await asyncio.to_thread(next, watch) == 'summoner sends notice also run lint'


@pytest.mark.asyncio
async def test_watch_replays_retained_chat_at_arm_without_repeating_a_racing_message(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})

    before = entry(5, 'owner', 'start with docs', role='notice')
    own_question = entry(6, 'owner', 'which branch?', id='OWN-QUESTION', pending=True)
    racing = entry(11, 'owner', 'also run lint', role='notice')
    channel, own_query = await next_message(server)
    await reply(
      server,
      channel,
      own_query,
      outcome='ok',
      value={
        'mission': quest_record(
          'ROOT',
          'started',
          kind='root',
          messages=[before, own_question, racing],
          chat_seq=11,
        )
      },
    )
    child_question = entry(8, 'worker', 'ship this?', id='CHILD-QUESTION')
    child_notice = entry(7, 'worker', 'ready at https://x', role='notice')
    child_memo = entry(9, 'worker', 'halfway')
    channel, listing = await next_message(server)
    done = quest_record('DONE', 'ended', talk=['worker.say'], chat_seq=4)
    child = quest_record('CHILD', 'started', talk=['worker.question', 'worker.say'], chat_seq=9)
    await reply(
      server,
      channel,
      listing,
      outcome='ok',
      value={'missions': [{**done, 'pending': []}, {**child, 'pending': [child_question]}]},
    )
    channel, done_query = await next_message(server)
    assert done_query.args == {'id': 'DONE'}
    done_notice = entry(4, 'worker', 'preview at https://done', role='notice')
    await reply(
      server,
      channel,
      done_query,
      outcome='ok',
      value={'mission': {**done, 'messages': [done_notice]}},
    )
    channel, child_query = await next_message(server)
    assert child_query.args == {'id': 'CHILD'}
    await reply(
      server,
      channel,
      child_query,
      outcome='ok',
      value={
        'mission': {
          **child,
          'messages': [child_notice, {**child_question, 'pending': True}, child_memo],
          'chat_seq': 9,
        }
      },
    )

    assert await first_line == (
      'before the watch: mission DONE (bro to dev) sends notice preview at https://done'
    )
    assert await asyncio.to_thread(next, watch) == (
      'before the watch: summoner sends notice start with docs'
    )
    assert await asyncio.to_thread(next, watch) == (
      'before the watch: summoner asks which branch? (question OWN-QUESTION)'
    )
    assert await asyncio.to_thread(next, watch) == (
      'before the watch: mission CHILD (bro to dev) sends notice ready at https://x'
    )
    assert await asyncio.to_thread(next, watch) == (
      'before the watch: mission CHILD (bro to dev) asks ship this? (question CHILD-QUESTION)'
    )

    racing_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, poll = await next_message(server)
    assert poll.args == {'after': 10, 'wait': 0.05}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 11,
        'events': [
          {
            **racing,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'ROOT',
            'parent': 'PARENT',
            'args': {'target': 'dev'},
          }
        ],
      },
    )
    assert await racing_line == 'summoner sends notice also run lint'
    watch.close()


@pytest.mark.asyncio
async def test_watch_arm_replays_an_open_question_older_than_the_tail(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    await reply(server, channel, arm, outcome='ok', value={'head': 40, 'events': []})
    old_question = entry(3, 'owner', 'which branch?', id='OLD-QUESTION', pending=True)
    recent = entry(39, 'owner', 'nearly there?', role='notice')
    channel, own_query = await next_message(server)
    await reply(
      server,
      channel,
      own_query,
      outcome='ok',
      value={
        'mission': quest_record(
          'ROOT',
          'started',
          kind='root',
          messages=[old_question, recent],
          messages_truncated=True,
          chat_seq=39,
        )
      },
    )
    channel, listing = await next_message(server)
    await reply(server, channel, listing, outcome='ok', value={'missions': []})

    assert await first_line == (
      'before the watch: summoner asks which branch? (question OLD-QUESTION)'
    )
    assert (
      await asyncio.to_thread(next, watch)
      == 'before the watch: summoner sends notice nearly there?'
    )
    watch.close()


@pytest.mark.asyncio
async def test_watch_arms_at_head_and_prints_ordered_summon_transitions(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    assert arm.kind == 'events'
    assert arm.args == {}
    await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
    await reply_empty_watch_replay(server)
    channel, poll = await next_message(server)
    assert poll.args == {'after': 10, 'wait': 0.05}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 12,
        'events': [
          {
            'seq': 11,
            'kind': 'launch',
            'type': 'benchmark',
            'mission': 'B1',
            'parent': 'ROOT',
            'args': {'config': 'benchmark/job.yaml'},
            'transition': 'started',
          },
          {
            'seq': 12,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'S1',
            'parent': 'ROOT',
            'args': {'target': 'reviewer'},
            'transition': 'denied',
            'reason': 'summon denied: not allowed',
          },
        ],
      },
    )
    assert await first_line == watches.quiet('mission B1 (benchmark) started')
    assert (
      await asyncio.to_thread(next, watch)
      == 'mission S1 (bro to reviewer) denied summon denied: not allowed'
    )

    second_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, poll = await next_message(server)
    assert poll.args == {'after': 12, 'wait': 0.05}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 13,
        'events': [
          {
            'seq': 13,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'S2',
            'parent': 'ROOT',
            'args': {'target': 'dev'},
            'transition': 'ended',
            'outcome': 'failed',
            'reason': 'timeout',
          }
        ],
      },
    )
    assert await second_line == 'mission S2 (bro to dev) ended failed:timeout'

    third_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, poll = await next_message(server)
    assert poll.args == {'after': 13, 'wait': 0.05}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 14,
        'events': [
          {
            'seq': 14,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'S3',
            'parent': 'ROOT',
            'args': {'target': 'x\ny'},
            'transition': 'denied',
            'reason': "unknown bro 'x\\ny'",
          }
        ],
      },
    )
    assert await third_line == "mission S3 (bro to x\\ny) denied unknown bro 'x\\ny'"

    refusal_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, poll = await next_message(server)
    assert poll.args == {'after': 14, 'wait': 0.05}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 15,
        'events': [
          {
            'seq': 15,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'S4',
            'parent': 'ROOT',
            'args': {'target': 'dev'},
            'transition': 'refused',
            'from': 'owner',
            'role': 'notice',
            'reason': 'quest talk lacks owner.say',
            'head': {'text': 'blocked'},
          }
        ],
      },
    )
    assert await refusal_line == (
      'mission S4 (bro to dev) refused quest talk lacks owner.say: blocked'
    )
    watch.close()


@pytest.mark.asyncio
async def test_watch_quiets_service_marks_and_either_ends_memos(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    lines = asyncio.create_task(asyncio.to_thread(lambda: [next(watch) for _ in range(10)]))
    channel, arm = await next_message(server)
    await reply(server, channel, arm, outcome='ok', value={'head': 0, 'events': []})
    await reply_empty_watch_replay(server)
    channel, poll = await next_message(server)
    child = {
      'kind': 'launch',
      'type': 'bro',
      'mission': 'S1',
      'parent': 'ROOT',
      'args': {'target': 'dev'},
    }
    message = {**child, 'transition': 'message', 'from': 'worker'}
    summoner = {**child, 'mission': 'ROOT', 'parent': 'PARENT', 'transition': 'message'}
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 11,
        'events': [
          {**child, 'seq': 1, 'transition': 'accepted'},
          {**child, 'seq': 2, 'transition': 'started'},
          {**child, 'seq': 3, 'transition': 'trail', 'trail_id': 'T9'},
          {**child, 'seq': 4, 'transition': 'listening'},
          {**child, 'mission': 'ROOT', 'parent': 'PARENT', 'seq': 5, 'transition': 'listening'},
          {**message, 'seq': 6, 'role': 'memo', 'head': {'text': 'halfway'}},
          {**message, 'seq': 7, 'role': 'notice', 'head': {'text': 'ready at https://x'}},
          {**summoner, 'seq': 8, 'from': 'owner', 'role': 'memo', 'head': {'text': 'fyi'}},
          {**summoner, 'seq': 9, 'from': 'owner', 'role': 'notice', 'head': {'text': 'stop'}},
          {**message, 'seq': 10, 'role': 'question', 'id': 'Q1', 'head': {'text': 'approve?'}},
          {**child, 'seq': 11, 'transition': 'ended', 'outcome': 'ok'},
        ],
      },
    )

    assert await lines == [
      watches.quiet('mission S1 (bro to dev) accepted'),
      watches.quiet('mission S1 (bro to dev) started'),
      watches.quiet('mission S1 (bro to dev) trail T9'),
      watches.quiet('mission S1 (bro to dev) listening'),
      watches.quiet('mission S1 (bro to dev) sends memo halfway'),
      'mission S1 (bro to dev) sends notice ready at https://x',
      watches.quiet('summoner sends memo fyi'),
      'summoner sends notice stop',
      'mission S1 (bro to dev) asks approve? (question Q1)',
      'mission S1 (bro to dev) ended ok',
    ]
    watch.close()


@pytest.mark.asyncio
async def test_watch_rearm_replays_only_chat_past_the_last_yielded_entry(monkeypatch):
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      before_gap = entry(8, 'owner', 'already delivered', role='notice')
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': quest_record('ROOT', 'started', kind='root', messages=[before_gap], chat_seq=8)
        },
      )
      channel, listing = await next_message(server)
      await reply(server, channel, listing, outcome='ok', value={'missions': []})
      assert await first_line == 'before the watch: summoner sends notice already delivered'

      gap_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, poll = await next_message(server)
      assert poll.args == {'after': 10, 'wait': 0.05}
      await reply(server, channel, poll, outcome='denied', error='events gap: oldest is 15')
      channel, rearm = await next_message(server)
      assert rearm.args == {}
      await reply(server, channel, rearm, outcome='ok', value={'head': 20, 'events': []})
      assert await gap_line == 'mission watch gap: events gap: oldest is 15; re-armed at 20'

      replay_line = asyncio.create_task(asyncio.to_thread(next, watch))
      retained = entry(18, 'owner', 'while disconnected', role='notice')
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': quest_record(
            'ROOT',
            'started',
            kind='root',
            messages=[before_gap, retained],
            chat_seq=18,
          )
        },
      )
      channel, listing = await next_message(server)
      delivered = quest_record('S0', 'started', talk=['worker.say'], chat_seq=8)
      child = quest_record('S1', 'started', talk=['worker.say'], chat_seq=17)
      evicted = quest_record('S2', 'started', talk=['worker.say'], chat_seq=19)
      await reply(
        server,
        channel,
        listing,
        outcome='ok',
        value={'missions': [{**record, 'pending': []} for record in (delivered, child, evicted)]},
      )
      channel, child_query = await next_message(server)
      assert child_query.args == {'id': 'S1'}
      gap_notice = entry(16, 'worker', 'ready at https://x', role='notice')
      gap_memo = entry(17, 'worker', 'halfway')
      await reply(
        server,
        channel,
        child_query,
        outcome='ok',
        value={'mission': {**child, 'messages': [gap_notice, gap_memo]}},
      )
      channel, evicted_query = await next_message(server)
      assert evicted_query.args == {'id': 'S2'}
      await reply(
        server,
        channel,
        evicted_query,
        outcome='ok',
        value={'mission': {'id': 'S2', 'kind': 'launch', 'parent': 'ROOT', 'state': 'evicted'}},
      )
      assert await replay_line == (
        'before the watch: mission S1 (bro to dev) sends notice ready at https://x'
      )
      assert await asyncio.to_thread(next, watch) == (
        'before the watch: summoner sends notice while disconnected'
      )

      resumed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, poll = await next_message(server)
      assert poll.args == {'after': 20, 'wait': 0.05}
      await reply(
        server,
        channel,
        poll,
        outcome='ok',
        value={
          'head': 21,
          'events': [
            {
              'seq': 21,
              'kind': 'launch',
              'type': 'bro',
              'mission': 'S1',
              'parent': 'ROOT',
              'args': {'target': 'dev'},
              'transition': 'denied',
              'reason': 'not allowed',
            }
          ],
        },
      )
      assert await resumed == 'mission S1 (bro to dev) denied not allowed'


_DENIED_LAUNCH = {
  'kind': 'launch',
  'type': 'bro',
  'mission': 'S1',
  'parent': 'ROOT',
  'args': {'target': 'dev'},
  'transition': 'denied',
  'reason': 'not allowed',
}


@pytest.mark.asyncio
async def test_watch_reconnects_after_a_timed_out_read_and_continues_from_its_cursor(monkeypatch):
  monkeypatch.setattr(mission, 'ACCEPT_TIMEOUT', 0.2)
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
      await reply_empty_watch_replay(server)
      channel, unanswered = await next_message(server)
      assert unanswered.args == {'after': 10, 'wait': 0.05}

      assert await first_line == (
        "mission watch resumed after no reply to broker 'events' request within 0s;"
        ' reading on from 10'
      )
      denied = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, poll = await next_message(server)
      assert poll.args == {'after': 10, 'wait': 0.05}
      await reply(
        server,
        channel,
        poll,
        outcome='ok',
        value={'head': 11, 'events': [{**_DENIED_LAUNCH, 'seq': 11}]},
      )
      assert await denied == 'mission S1 (bro to dev) denied not allowed'


@pytest.mark.asyncio
async def test_watch_retries_an_arm_replay_that_timed_out(monkeypatch):
  monkeypatch.setattr(mission, 'ACCEPT_TIMEOUT', 0.2)
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      resumed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
      channel, unanswered = await next_message(server)
      assert unanswered.args == {'id': 'ROOT'}
      assert (await resumed).endswith('; reading on from 10')

      replayed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': quest_record(
            'ROOT',
            'started',
            kind='root',
            messages=[entry(5, 'owner', 'retained', role='notice')],
            chat_seq=5,
          )
        },
      )
      channel, listing = await next_message(server)
      await reply(server, channel, listing, outcome='ok', value={'missions': []})
      assert await replayed == 'before the watch: summoner sends notice retained'


@pytest.mark.asyncio
async def test_watch_retries_a_gap_replay_that_timed_out(monkeypatch):
  monkeypatch.setattr(mission, 'ACCEPT_TIMEOUT', 0.2)
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      first = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
      await reply_empty_watch_replay(server)
      channel, poll = await next_message(server)
      await reply(server, channel, poll, outcome='denied', error='events gap: oldest is 15')
      channel, rearm = await next_message(server)
      await reply(server, channel, rearm, outcome='ok', value={'head': 20, 'events': []})
      assert await first == 'mission watch gap: events gap: oldest is 15; re-armed at 20'

      resumed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, unanswered = await next_message(server)
      assert unanswered.args == {'id': 'ROOT'}
      assert (await resumed).endswith('; reading on from 20')

      replayed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': quest_record(
            'ROOT',
            'started',
            kind='root',
            messages=[entry(18, 'owner', 'retained', role='notice')],
            chat_seq=18,
          )
        },
      )
      channel, listing = await next_message(server)
      await reply(server, channel, listing, outcome='ok', value={'missions': []})
      assert await replayed == 'before the watch: summoner sends notice retained'


@pytest.mark.asyncio
async def test_a_restarted_watch_reads_on_from_the_published_journal_head(monkeypatch):
  monkeypatch.setattr(watches, 'resumed_journal_head', lambda: 7)
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      assert await asyncio.to_thread(next, watch) == (
        'mission watch resumed after a restart of the watch; reading on from 7'
      )
      denied = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, poll = await next_message(server)
      assert poll.args == {'after': 7, 'wait': 0.05}
      await reply(
        server,
        channel,
        poll,
        outcome='ok',
        value={'head': 8, 'events': [{**_DENIED_LAUNCH, 'seq': 8}]},
      )
      assert await denied == 'mission S1 (bro to dev) denied not allowed'


@pytest.mark.asyncio
async def test_the_session_watch_offers_each_mission_event_to_its_handler_stack(
  monkeypatch, tmp_path
):
  from bro import watch_handlers
  from bro.watch_handlers import Verdict, WatchLine

  class CatchingS1:
    """stops every event of mission S1 with a quiet line of its own."""

    def __init__(self, state):
      pass

    def handle(self, offered):
      if offered.event['mission'] != 'S1':
        return Verdict()
      return Verdict((WatchLine(f'caught {offered.event["seq"]}', wakes=False),), stop=True)

  class Entry:
    name = 'catching'

    @staticmethod
    def load():
      return CatchingS1

  store = watches.Store(tmp_path / 'watch', tmp_path / 'watch' / '.owner')
  monkeypatch.setattr(watch_handlers, '_entry_points', lambda: (Entry,))
  watch_handlers.add(store, 'catching')
  monkeypatch.setattr(watches, 'session_watch_store', lambda: store)
  monkeypatch.setattr(watches, 'resumed_journal_head', lambda: 7)
  other = {**_DENIED_LAUNCH, 'mission': 'S2'}
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      assert await asyncio.to_thread(next, watch) == (
        'mission watch resumed after a restart of the watch; reading on from 7'
      )
      lines = asyncio.create_task(asyncio.to_thread(lambda: [next(watch) for _ in range(2)]))
      channel, poll = await next_message(server)
      await reply(
        server,
        channel,
        poll,
        outcome='ok',
        value={'head': 9, 'events': [{**_DENIED_LAUNCH, 'seq': 8}, {**other, 'seq': 9}]},
      )
      assert await lines == [
        watches.quiet('caught 8'),
        'mission S2 (bro to dev) denied not allowed',
      ]


def _catching_s1(monkeypatch, tmp_path) -> None:
  """stack a handler that stops every event of mission S1 with a quiet line naming its
  sequence and sender, on the store the watch's producer offers events through."""
  from bro import watch_handlers
  from bro.watch_handlers import Verdict, WatchLine

  class CatchingS1:
    def __init__(self, state):
      pass

    def handle(self, offered):
      event = offered.event
      if event['mission'] != 'S1':
        return Verdict()
      line = WatchLine(f'caught {event["seq"]} {event.get("from")}', wakes=False)
      return Verdict((line,), stop=True)

  class Entry:
    name = 'catching'

    @staticmethod
    def load():
      return CatchingS1

  store = watches.Store(tmp_path / 'watch', tmp_path / 'watch' / '.owner')
  monkeypatch.setattr(watch_handlers, '_entry_points', lambda: (Entry,))
  watch_handlers.add(store, 'catching')
  monkeypatch.setattr(watches, 'session_watch_store', lambda: store)


def _own_reply(seq: int, mission_id: str) -> dict:
  return {
    **_DENIED_LAUNCH,
    **entry(seq, 'owner', 'yes', reply_to='A1'),
    'mission': mission_id,
    'transition': 'message',
  }


@pytest.mark.asyncio
async def test_the_sessions_replies_to_a_child_reach_its_handlers_without_a_line(
  monkeypatch, tmp_path
):
  _catching_s1(monkeypatch, tmp_path)
  monkeypatch.setattr(watches, 'resumed_journal_head', lambda: 7)
  own_notice = {**_own_reply(10, 'S2'), 'role': 'notice'}
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      assert await asyncio.to_thread(next, watch) == (
        'mission watch resumed after a restart of the watch; reading on from 7'
      )
      lines = asyncio.create_task(asyncio.to_thread(lambda: [next(watch) for _ in range(2)]))
      channel, poll = await next_message(server)
      events = [
        _own_reply(8, 'S1'),
        _own_reply(9, 'S2'),
        own_notice,
        {**_DENIED_LAUNCH, 'mission': 'S2', 'seq': 11},
      ]
      await reply(server, channel, poll, outcome='ok', value={'head': 11, 'events': events})
      assert await lines == [
        watches.quiet('caught 8 owner'),
        'mission S2 (bro to dev) denied not allowed',
      ]


@pytest.mark.asyncio
async def test_the_arm_replays_the_sessions_replies_to_a_child(monkeypatch, tmp_path):
  _catching_s1(monkeypatch, tmp_path)
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 10, 'events': []})
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={'mission': quest_record('ROOT', 'started', kind='root')},
      )
      channel, listing = await next_message(server)
      child = quest_record('S1', 'started', talk=['worker.question'], chat_seq=6)
      await reply(
        server, channel, listing, outcome='ok', value={'missions': [{**child, 'pending': []}]}
      )
      channel, child_query = await next_message(server)
      answered = entry(5, 'worker', 'merge?', id='A1')
      own = entry(6, 'owner', 'yes', reply_to='A1')
      await reply(
        server,
        channel,
        child_query,
        outcome='ok',
        value={'mission': {**child, 'messages': [answered, own]}},
      )
      assert await first_line == watches.quiet('caught 6 owner')


def test_chat_watch_lines_show_the_other_end_and_every_refusal():
  child = {
    'kind': 'launch',
    'type': 'bro',
    'mission': 'CHILD',
    'parent': 'ROOT',
    'args': {'target': 'dev'},
    'transition': 'message',
    'from': 'worker',
    'role': 'question',
    'id': 'QUESTION-1',
    'head': {'text': 'approve?'},
  }
  assert mission._chat_event_line(child, 'ROOT') == (
    'mission CHILD (bro to dev) asks approve? (question QUESTION-1)'
  )
  own = {
    **child,
    'mission': 'ROOT',
    'parent': 'PARENT',
    'from': 'owner',
    'role': 'reply',
    'id': None,
    'reply_to': 'QUESTION-2',
    'head': {'text': 'approved'},
  }
  assert mission._chat_event_line(own, 'ROOT') == 'summoner replies approved (to QUESTION-2)'
  for role in ('memo', 'notice'):
    say = {**child, 'role': role, 'id': None, 'head': {'text': 'ready'}}
    assert mission._chat_event_line(say, 'ROOT') == f'mission CHILD (bro to dev) sends {role} ready'
  with pytest.raises(mission.MissionError, match='no known role'):
    mission._chat_event_line({**child, 'role': None}, 'ROOT')
  assert mission._chat_event_line({**own, 'from': 'worker'}, 'ROOT') is None
  refused = {
    **child,
    'transition': 'refused',
    'from': 'owner',
    'id': None,
    'reason': 'quest talk lacks owner.say',
    'head': {'text': 'blocked'},
  }
  assert mission._chat_event_line(refused, 'ROOT') == (
    'mission CHILD (bro to dev) refused quest talk lacks owner.say: blocked'
  )
  counter = {**child, 'id': 'COUNTER', 'reply_to': 'ORIGINAL'}
  assert mission._chat_event_line(counter, 'ROOT') == (
    'mission CHILD (bro to dev) asks approve? (question COUNTER, to ORIGINAL)'
  )
  own_counter = {
    **own,
    'role': 'question',
    'id': 'COUNTER',
    'reply_to': 'ORIGINAL',
    'head': {'text': 'which?'},
  }
  assert mission._chat_event_line(own_counter, 'ROOT') == (
    'summoner asks which? (question COUNTER, to ORIGINAL)'
  )
  oversized = {
    **refused,
    'reason': 'over the message bound',
    'head': {'head': '{"text":"xx', 'truncated': True},
  }
  assert mission._chat_event_line(oversized, 'ROOT') == (
    'mission CHILD (bro to dev) refused over the message bound'
  )


def test_the_watch_line_can_carry_any_registered_name_whole():
  from bro.broker.journal import ARGS_STRING_HEAD
  from bro.registry import MAX_NAME_LENGTH

  assert MAX_NAME_LENGTH <= ARGS_STRING_HEAD


@pytest.mark.asyncio
async def test_watch_refuses_a_quest_this_session_did_not_summon(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    await reply(server, channel, arm, outcome='ok', value={'head': 0, 'events': []})
    await reply_empty_watch_replay(server)
    channel, poll = await next_message(server)
    await reply(
      server,
      channel,
      poll,
      outcome='ok',
      value={
        'head': 1,
        'events': [
          {
            'seq': 1,
            'kind': 'launch',
            'type': 'bro',
            'mission': 'GRANDCHILD',
            'parent': 'CHILD',
            'args': {'target': 'dev'},
            'transition': 'started',
          }
        ],
      },
    )
    with pytest.raises(quest.QuestError, match='did not launch'):
      await first_line


@pytest.mark.asyncio
async def test_watch_refuses_to_start_without_the_quest_this_session_answers(monkeypatch):
  async with running_server(monkeypatch):
    monkeypatch.delenv(BROKER_MISSION, raising=False)
    watch = mission.watch(wait_seconds=0.05)
    with pytest.raises(quest.QuestError, match=BROKER_MISSION):
      await asyncio.to_thread(next, watch)


@pytest.mark.asyncio
@pytest.mark.parametrize('replayed', [False, True])
async def test_operator_overrides_deliver_the_contract_once_without_hiding_worker_events(
  monkeypatch, tmp_path, replayed
):
  from bro.authority_view_test_helper import publish
  from bro.harness import get_harness
  from bro.monitor import SESSION_DIR_ENV
  from bro.prompts import save_deferred_contract, take_deferred_contract

  monkeypatch.setenv(SESSION_DIR_ENV, str(tmp_path))
  publish(monkeypatch)
  save_deferred_contract(harness=get_harness('bro'), hold='unattended', interactive=False)
  overrides = [
    {
      'seq': sequence,
      'kind': 'root',
      'mission': 'ROOT',
      'transition': 'override',
      'operation': f'operation-{sequence}',
      'changes': [[verb, '@bro']],
      'may_summon': ['bro'] if verb == 'grant' else [],
    }
    for sequence, verb in [(4, 'grant'), (5, 'revoke'), (6, 'grant')]
  ]
  worker_event = {
    'seq': 7,
    'kind': 'launch',
    'type': 'benchmark',
    'mission': 'BENCHMARK',
    'parent': 'ROOT',
    'args': {},
    'transition': 'ended',
    'outcome': 'ok',
  }
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 6 if replayed else 3})
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': {
            **quest_record('ROOT', 'started', kind='root'),
            'overrides': overrides if replayed else [],
          }
        },
      )
      channel, listing = await next_message(server)
      await reply(server, channel, listing, outcome='ok', value={'missions': []})
      if not replayed:
        channel, poll = await next_message(server)
        await reply(
          server,
          channel,
          poll,
          outcome='ok',
          value={'head': 7, 'events': [*overrides, worker_event]},
        )
      assert await first_line == 'operator override operation-4 applied: --grant @bro'
      assert '# Summoning session' in await asyncio.to_thread(next, watch)
      assert await asyncio.to_thread(next, watch) == (
        'operator override operation-5 applied: --revoke @bro'
      )
      assert await asyncio.to_thread(next, watch) == (
        'operator override operation-6 applied: --grant @bro'
      )
      worker_line = asyncio.create_task(asyncio.to_thread(next, watch))
      if replayed:
        channel, poll = await next_message(server)
        await reply(
          server, channel, poll, outcome='ok', value={'head': 7, 'events': [worker_event]}
        )
      assert await worker_line == 'mission BENCHMARK (benchmark) ended ok'
      assert take_deferred_contract() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('replayed', [False, True])
async def test_shares_into_the_sessions_own_mission_wake_it_with_their_refs(monkeypatch, replayed):
  own = {'kind': 'root', 'mission': 'ROOT', 'parent': None, 'args': {}, 'transition': 'share'}
  shares = [
    {**own, 'seq': 4, 'ref': 'sha256:aa/notes.txt', 'by': 'operator'},
    {**own, 'seq': 5, 'ref': 'sha256:bb/build', 'by': 'owner'},
  ]
  child = {'kind': 'launch', 'type': 'bro', 'mission': 'CHILD', 'parent': 'ROOT'}
  child_share = {
    **child,
    'seq': 6,
    'args': {'target': 'dev'},
    'transition': 'share',
    'ref': 'sha256:cc/input',
    'by': 'owner',
  }
  child_end = {**child, 'seq': 7, 'args': {'target': 'dev'}, 'transition': 'ended', 'outcome': 'ok'}
  async with running_server(monkeypatch) as server:
    with contextlib.closing(mission.watch(wait_seconds=0.05)) as watch:
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 5 if replayed else 3})
      channel, own_query = await next_message(server)
      await reply(
        server,
        channel,
        own_query,
        outcome='ok',
        value={
          'mission': {
            **quest_record('ROOT', 'started', kind='root'),
            'shares': shares if replayed else [],
          }
        },
      )
      channel, listing = await next_message(server)
      await reply(server, channel, listing, outcome='ok', value={'missions': []})
      if not replayed:
        channel, poll = await next_message(server)
        await reply(
          server,
          channel,
          poll,
          outcome='ok',
          value={'head': 7, 'events': [*shares, child_share, child_end]},
        )
      prefix = 'before the watch: ' if replayed else ''
      assert await first_line == f'{prefix}operator shared artifact sha256:aa/notes.txt'
      assert await asyncio.to_thread(next, watch) == (
        f'{prefix}summoner shared artifact sha256:bb/build'
      )
      child_line = asyncio.create_task(asyncio.to_thread(next, watch))
      if replayed:
        channel, poll = await next_message(server)
        await reply(
          server, channel, poll, outcome='ok', value={'head': 7, 'events': [child_share, child_end]}
        )
      assert await child_line == 'mission CHILD (bro to dev) ended ok'
