import asyncio
import contextlib
import json
from typing import cast

import pytest

from bro import mission, watches
from bro.artifact import DEFAULT_TIMEOUT as ARTIFACT_TIMEOUT, SHARE
from bro.base.time_util import parse_moment
from bro.broker.client import Client
from bro.broker.dispatcher import DRAIN, QUERY
from bro.broker.environment import BROKER_MISSION
from bro.broker.journal import MAX_EVENT_BATCH
from bro.quest_test_helper import (
  next_chat,
  next_message,
  quest_record,
  reply,
  reply_empty_watch_replay,
  running_server,
)

REF = f'sha256:{"a" * 64}/report.md'


def _typed_entry(
  sequence: int,
  sender: str,
  payload: dict,
  *,
  question_id: str | None = None,
  reply_to: str | None = None,
  pending: bool = False,
) -> dict:
  entry = {
    'seq': sequence,
    'at': 'now',
    'transition': 'message',
    'from': sender,
    'role': 'question' if question_id is not None else 'reply' if reply_to is not None else 'memo',
    'head': payload,
  }
  if question_id is not None:
    entry['id'] = question_id
  if reply_to is not None:
    entry['reply_to'] = reply_to
  if pending:
    entry['pending'] = True
  return entry


def test_help_lists_every_verb(capsys):
  with pytest.raises(SystemExit):
    mission.main(['mission', '--help'])

  output = capsys.readouterr().out
  for verb in (
    'check',
    'history',
    'memo',
    'notice',
    'reply',
    'ask',
    'share',
    'list',
    'watch',
    'cancel',
  ):
    assert f'  {verb}' in output


def test_payload_argument_requires_strict_json_objects():
  assert mission.payload_argument('{}') == {}
  assert mission.payload_argument('{"tool":"snapshot"}') == {'tool': 'snapshot'}
  for value in ('[]', '"text"', 'null', '{', '{"value":NaN}'):
    with pytest.raises(ValueError):
      mission.payload_argument(value)


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['memo', 'notice'])
async def test_say_sends_the_json_object_it_is_given_under_its_role(monkeypatch, role):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(
        mission.main,
        ['mission', role, 'WEB-1', '{"tool":"snapshot","arguments":{}}'],
      )
    )
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={
        'mission': quest_record(
          'WEB-1', 'started', type='webview', talk=['owner.say', 'worker.say']
        )
      },
    )
    message = await next_chat(server)

    assert message.role == role
    assert message.payload == {'tool': 'snapshot', 'arguments': {}}
    assert await task == 0


async def _say_against(server, receipt) -> Exception:
  """the error a notice raises when the host answers its chat request with `receipt`."""
  sending = asyncio.create_task(asyncio.to_thread(mission.say, 'WEB-1', 'notice', {'step': 1}))
  channel, query = await next_message(server)
  await reply(
    server,
    channel,
    query,
    outcome='ok',
    value={'mission': quest_record('WEB-1', 'started', type='webview', talk=['owner.say'])},
  )
  channel, request = await next_message(server)
  if receipt is not None:
    await reply(server, channel, request, **receipt)
  with pytest.raises(mission.MissionError) as raised:
    await sending
  return raised.value


@pytest.mark.asyncio
async def test_a_refused_chat_move_raises_the_hosts_reason(monkeypatch):
  async with running_server(monkeypatch) as server:
    error = await _say_against(server, {'outcome': 'denied', 'error': 'no live mission'})
  assert not isinstance(error, mission.MessageUnconfirmed)
  assert str(error) == 'no live mission'


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'receipt',
  [None, {'outcome': 'ok', 'value': {}}, {'outcome': 'ok'}],
  ids=['no-receipt', 'no-sequence', 'no-value'],
)
async def test_a_chat_move_without_a_usable_receipt_is_unconfirmed(monkeypatch, receipt):
  # the bound the send waits for its receipt within, shortened so the unanswered case ends
  monkeypatch.setattr(mission, 'ACCEPT_TIMEOUT', 0.2)
  async with running_server(monkeypatch) as server:
    error = await _say_against(server, receipt)
  assert isinstance(error, mission.MessageUnconfirmed)


@pytest.mark.asyncio
async def test_reply_answers_the_question_it_names(monkeypatch):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(mission.main, ['mission', 'reply', 'WEB-1', 'Q1', '{"step":1}'])
    )
    channel, query = await next_message(server)
    live = quest_record('WEB-1', 'started', type='webview', talk=['worker.question'])
    await reply(server, channel, query, outcome='ok', value={'mission': live})
    message = await next_chat(server)

    assert (message.role, message.reply_to, message.payload) == ('reply', 'Q1', {'step': 1})
    assert await task == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
  'arguments',
  [['memo', 'WEB-1'], ['notice', 'WEB-1'], ['reply', 'WEB-1', 'Q1'], ['ask', 'WEB-1']],
  ids=lambda value: value[0],
)
async def test_talk_refuses_a_typed_move_before_it_is_sent(monkeypatch, caplog, arguments):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(mission.main, ['mission', *arguments, '{"step":1}'])
    )
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={'mission': quest_record('WEB-1', 'started', type='webview', talk=[])},
    )

    assert await task == 1
  assert 'forbids this mission chat move' in caplog.text


@pytest.mark.asyncio
async def test_ask_wait_prints_a_typed_reply(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(
        mission.main,
        ['mission', 'ask', 'WEB-1', '{"tool":"snapshot"}', '--wait', '5'],
      )
    )
    channel, query = await next_message(server)
    live = quest_record('WEB-1', 'started', type='webview', talk=['owner.question', 'worker.say'])
    await reply(server, channel, query, outcome='ok', value={'mission': live})
    question = await next_chat(server)
    assert question.id is not None
    channel, query = await next_message(server)
    asked = _typed_entry(1, 'owner', {'tool': 'snapshot'}, question_id=question.id, pending=True)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={'mission': {**live, 'messages': [asked], 'chat_seq': 1}},
    )
    channel, waiting = await next_message(server)
    answered = _typed_entry(2, 'worker', {'text': 'page'}, reply_to=question.id)
    await reply(
      server,
      channel,
      waiting,
      outcome='ok',
      value={'mission': {**live, 'messages': [asked, answered], 'chat_seq': 2}},
    )

    assert await task == 0
    assert json.loads(capsys.readouterr().out) == {'text': 'page'}


@pytest.mark.asyncio
async def test_ask_wait_reports_a_typed_counter_question_and_its_id(monkeypatch, capsys, caplog):
  caplog.set_level('INFO')
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(
        mission.main,
        ['mission', 'ask', 'WEB-1', '{"tool":"snapshot"}', '--wait', '5'],
      )
    )
    channel, query = await next_message(server)
    live = quest_record(
      'WEB-1', 'started', type='webview', talk=['owner.question', 'worker.question']
    )
    await reply(server, channel, query, outcome='ok', value={'mission': live})
    question = await next_chat(server)
    assert question.id is not None
    asked = _typed_entry(1, 'owner', {'tool': 'snapshot'}, question_id=question.id, pending=True)
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={'mission': {**live, 'messages': [asked], 'chat_seq': 1}},
    )
    channel, waiting = await next_message(server)
    counter_question = _typed_entry(
      2,
      'worker',
      {'question': 'Which frame?'},
      question_id='COUNTER-1',
      reply_to=question.id,
      pending=True,
    )
    await reply(
      server,
      channel,
      waiting,
      outcome='ok',
      value={'mission': {**live, 'messages': [asked, counter_question], 'chat_seq': 2}},
    )

    assert await task == mission.QUESTION_EXIT_CODE
    assert json.loads(capsys.readouterr().out) == {'question': 'Which frame?'}
    assert 'counter_question_id COUNTER-1' in caplog.text
    assert "mission ask WEB-1 '<json>' --reply-to COUNTER-1 --wait" in caplog.text

  assert mission.asked_view(
    mission.Asked('WEB-1', question.id, {'question': 'Which frame?'}, 'COUNTER-1')
  ) == {
    'state': 'question',
    'mission_id': 'WEB-1',
    'question_id': question.id,
    'answer': {'question': 'Which frame?'},
    'counter_question_id': 'COUNTER-1',
  }


def test_ask_wait_bound_exits_running_and_keeps_the_question_id(monkeypatch, capsys):
  monkeypatch.setattr(
    mission,
    'ask',
    lambda mission_id, payload, *, reply_to, wait: mission.Asked(mission_id, 'QUESTION-1'),
  )

  assert mission._ask('WEB-1', {'tool': 'snapshot'}, None, 0.1) == mission.RUNNING_EXIT_CODE
  assert capsys.readouterr().out == 'QUESTION-1\n'


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ('worker_type', 'result'),
  [
    ('bro', {'outcome': 'ok', 'value': 'answer'}),
    ('webview', {'outcome': 'failed', 'error': 'browser exited'}),
  ],
)
async def test_check_prints_the_retained_result_for_every_worker_type(
  monkeypatch, capsys, worker_type, result
):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(asyncio.to_thread(mission.main, ['mission', 'check', 'M1']))
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={'mission': quest_record('M1', 'ended', type=worker_type, result=result, outcome='ok')},
    )

    assert await task == 0
    output = json.loads(capsys.readouterr().out)
    assert output['type'] == worker_type
    assert output['outcome'] == result['outcome']
    assert output.get('value', output.get('error')) == result.get('value', result.get('error'))


@pytest.mark.asyncio
async def test_history_sequence_reads_the_full_event(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(mission.main, ['mission', 'history', 'WEB-1', '--seq', '12'])
    )
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={'mission': quest_record('WEB-1', 'started', type='webview')},
    )
    channel, events = await next_message(server)
    assert events.args == {'after': 11}
    event = {
      'seq': 12,
      'kind': 'launch',
      'type': 'webview',
      'mission': 'WEB-1',
      'parent': 'ROOT',
      'args': {'type': 'webview'},
      'transition': 'message',
      'from': 'worker',
      'role': 'memo',
      'head': {'snapshot': {'title': 'Example'}},
    }
    await reply(server, channel, events, outcome='ok', value={'head': 12, 'events': [event]})

    assert await task == 0
    assert json.loads(capsys.readouterr().out) == event


@pytest.mark.asyncio
async def test_list_type_filters_the_fully_read_listing(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(mission.main, ['mission', 'list', '--type', 'webview'])
    )
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={
        'missions': [
          quest_record('WEB-1', 'started', type='webview'),
          quest_record('BRO-1', 'started'),
        ]
      },
    )

    assert await task == 0
    assert [record['id'] for record in json.loads(capsys.readouterr().out)['missions']] == ['WEB-1']


@pytest.mark.asyncio
async def test_share_sends_the_artifact_ref_to_an_owned_mission(monkeypatch):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(asyncio.to_thread(mission.main, ['mission', 'share', 'WEB-1', REF]))
    channel, request = await next_message(server)

    assert request.kind == SHARE
    assert request.args == {'id': 'WEB-1', 'ref': REF}
    await reply(server, channel, request, outcome='ok', value={})
    assert await task == 0


def test_share_refuses_a_malformed_ref_before_opening_a_channel():
  with pytest.raises(ValueError, match='artifact ref'):
    mission.share('WEB-1', 'not-a-ref')


def test_share_uses_the_artifact_timeout_and_accepts_an_override(monkeypatch):
  timeouts = []

  def call_ok(client, kind, args, *, timeout):
    timeouts.append(timeout)
    return {}

  monkeypatch.setattr(mission, 'call_ok', call_ok)
  client = cast(Client, object())

  mission.share('WEB-1', REF, client=client)
  mission.share('WEB-1', REF, timeout=42, client=client)

  assert timeouts == [ARTIFACT_TIMEOUT, 42]


def test_share_refuses_an_invalid_timeout():
  with pytest.raises(ValueError, match='finite positive'):
    mission.share('WEB-1', REF, timeout=0, client=cast(Client, object()))


@pytest.mark.asyncio
async def test_cancel_accepts_any_owned_worker_type(monkeypatch):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(mission.main, ['mission', 'cancel', 'WEB-1', '--timeout', '1'])
    )
    channel, cancel = await next_message(server)
    assert cancel.kind == 'cancel'
    await reply(server, channel, cancel, outcome='ok')
    channel, query = await next_message(server)
    ended = quest_record(
      'WEB-1',
      'ended',
      type='webview',
      outcome='failed',
      reason='cancelled',
      result={'outcome': 'failed', 'detail': {'reason': 'cancelled'}},
    )
    await reply(server, channel, query, outcome='ok', value={'mission': ended})

    assert await task == 0


@pytest.mark.asyncio
async def test_watch_renders_both_types_and_cuts_an_oversized_chat_line(monkeypatch):
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    await reply(server, channel, arm, outcome='ok', value={'head': 0, 'events': []})
    await reply_empty_watch_replay(server)
    channel, poll = await next_message(server)
    events = [
      {
        'seq': 1,
        'kind': 'launch',
        'type': 'bro',
        'mission': 'BRO-1',
        'parent': 'ROOT',
        'args': {'target': 'dev'},
        'transition': 'started',
      },
      {
        'seq': 2,
        'kind': 'launch',
        'type': 'webview',
        'mission': 'WEB-1',
        'parent': 'ROOT',
        'args': {'type': 'webview'},
        'transition': 'message',
        'from': 'worker',
        'role': 'memo',
        'head': {'snapshot': 'x' * 1500},
      },
    ]
    await reply(server, channel, poll, outcome='ok', value={'head': 2, 'events': events})

    assert await first_line == watches.quiet('mission BRO-1 (bro to dev) started')
    cut = await asyncio.to_thread(next, watch)
    assert len(cut.removeprefix(watches.quiet('')).encode()) == mission.WATCH_LINE_BYTES
    assert cut.endswith('[1550 bytes, cut; seq 2 in mission history WEB-1]')
    watch.close()


@pytest.mark.asyncio
async def test_watch_promises_a_beat_before_its_first_request_and_before_every_read(monkeypatch):
  beats: list[float] = []
  monkeypatch.setattr(mission.watches, 'beat', beats.append)
  promise = 0.05 + mission.ACCEPT_TIMEOUT
  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    watch = mission.watch(wait_seconds=0.05)
    first_line = asyncio.create_task(asyncio.to_thread(next, watch))
    channel, arm = await next_message(server)
    assert beats == [promise]
    await reply(server, channel, arm, outcome='ok', value={'head': 0, 'events': []})
    await reply_empty_watch_replay(server)
    channel, poll = await next_message(server)
    assert beats == [promise, promise]
    event = {
      'seq': 1,
      'kind': 'launch',
      'type': 'bro',
      'mission': 'BRO-1',
      'parent': 'ROOT',
      'args': {'target': 'dev'},
      'transition': 'started',
    }
    await reply(server, channel, poll, outcome='ok', value={'head': 1, 'events': [event]})

    assert await first_line == watches.quiet('mission BRO-1 (bro to dev) started')
    watch.close()


@pytest.mark.asyncio
async def test_watch_drains_full_and_frame_cut_event_batches_without_skipping(monkeypatch):
  def event(sequence: int) -> dict:
    return {
      'seq': sequence,
      'kind': 'launch',
      'type': 'webview',
      'mission': f'WEB-{sequence}',
      'parent': 'ROOT',
      'args': {'type': 'webview'},
      'transition': 'ended',
      'outcome': 'ok',
    }

  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'ROOT')
    with contextlib.closing(mission.watch('webview', wait_seconds=0.05)) as watch:
      first_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, arm = await next_message(server)
      await reply(server, channel, arm, outcome='ok', value={'head': 0, 'events': []})
      await reply_empty_watch_replay(server)
      channel, first_poll = await next_message(server)
      assert first_poll.args == {'after': 0, 'wait': 0.05}
      await reply(
        server,
        channel,
        first_poll,
        outcome='ok',
        value={
          'head': 300,
          'events': [event(sequence) for sequence in range(1, MAX_EVENT_BATCH + 1)],
        },
      )
      assert await first_line == 'mission WEB-1 (webview) ended ok'
      assert [next(watch) for _ in range(2, MAX_EVENT_BATCH + 1)][-1] == (
        f'mission WEB-{MAX_EVENT_BATCH} (webview) ended ok'
      )

      frame_cut_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, frame_cut_poll = await next_message(server)
      assert frame_cut_poll.args == {'after': MAX_EVENT_BATCH, 'wait': 0.05}
      await reply(
        server,
        channel,
        frame_cut_poll,
        outcome='ok',
        value={'head': 300, 'events': [event(sequence) for sequence in range(257, 281)]},
      )
      assert await frame_cut_line == 'mission WEB-257 (webview) ended ok'
      assert [next(watch) for _ in range(258, 281)][-1] == ('mission WEB-280 (webview) ended ok')

      tail_line = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, tail_poll = await next_message(server)
      assert tail_poll.args == {'after': 280, 'wait': 0.05}
      await reply(
        server,
        channel,
        tail_poll,
        outcome='ok',
        value={'head': 300, 'events': [event(sequence) for sequence in range(281, 301)]},
      )
      assert await tail_line == 'mission WEB-281 (webview) ended ok'
      assert [next(watch) for _ in range(282, 301)][-1] == ('mission WEB-300 (webview) ended ok')

      resumed = asyncio.create_task(asyncio.to_thread(next, watch))
      channel, resumed_poll = await next_message(server)
      assert resumed_poll.args == {'after': 300, 'wait': 0.05}
      await reply(server, channel, resumed_poll, outcome='denied', error='done')
      with pytest.raises(mission.MissionError, match='done'):
        await resumed


def test_watch_renders_an_untyped_denial_without_guessing_a_worker_type():
  event = {
    'seq': 3,
    'kind': 'launch',
    'type': None,
    'mission': 'DENIED-1',
    'parent': 'ROOT',
    'args': {},
    'transition': 'denied',
    'reason': 'unknown worker type',
  }

  assert mission._event_line(event, 'ROOT') == (
    'mission DENIED-1 (unknown) denied unknown worker type'
  )


def test_watch_line_cut_preserves_a_unicode_boundary():
  event = {'seq': 7, 'mission': 'WEB-1'}

  line = mission._bounded_chat_line('🙂' * 400, event)

  assert len(line.encode()) <= mission.WATCH_LINE_BYTES
  assert line.endswith('[1600 bytes, cut; seq 7 in mission history WEB-1]')


def test_payload_at_the_message_bound_is_checked_before_a_channel_opens(monkeypatch):
  monkeypatch.delenv('BROKER_CHANNEL', raising=False)
  payload = {'value': 'x' * 20_000}

  assert mission.main(['mission', 'memo', 'M1', json.dumps(payload)]) == 1


def test_watch_type_filter_is_available_as_a_library_argument():
  with pytest.raises(ValueError, match='non-empty'):
    with contextlib.closing(mission.watch('')) as watch:
      next(watch)


@pytest.mark.asyncio
@pytest.mark.parametrize('has_live_work', [True, False])
async def test_shutdown_reports_only_live_work_before_asking_the_broker_to_drain(
  monkeypatch, has_live_work
):
  monkeypatch.setattr(
    'bro.base.time_util.utc_now', lambda: parse_moment('2025-12-01T12:01:06+00:00')
  )
  lines: list[str] = []

  async with running_server(monkeypatch) as server:
    monkeypatch.setenv(BROKER_MISSION, 'owner')
    draining = asyncio.create_task(asyncio.to_thread(mission.drain_owned_work, lines.extend))
    channel, prepare = await next_message(server)
    assert (prepare.kind, prepare.args) == (DRAIN, {'prepare': True})
    await reply(server, channel, prepare, outcome='ok', value={'active': True})
    channel, listing = await next_message(server)
    assert listing.kind == QUERY
    completed = {'id': 'OLD', 'kind': 'launch', 'parent': 'owner', 'state': 'ended'}
    live = {
      'id': 'ACTIVE',
      'kind': 'launch',
      'type': 'bro',
      'parent': 'owner',
      'state': 'started',
      'started_at': '2025-12-01T12:00:00+00:00',
      'trail_id': 'TRAIL',
      'args': {'target': 'reviewer'},
    }
    await reply(
      server,
      channel,
      listing,
      outcome='ok',
      value={'missions': [live, completed] if has_live_work else [completed]},
    )
    channel, finish = await next_message(server)
    assert (finish.kind, finish.args) == (DRAIN, {})
    if has_live_work:
      (line,) = lines
      assert 'ACTIVE to reviewer' in line
      assert '66s' in line and 'TRAIL' in line
    else:
      assert lines == []
    assert not draining.done()
    await reply(server, channel, finish, outcome='ok')
    await draining


@pytest.mark.asyncio
async def test_shutdown_drains_even_when_the_broker_cannot_list_live_work(monkeypatch, caplog):
  lines: list[str] = []
  async with running_server(monkeypatch) as server:
    draining = asyncio.create_task(asyncio.to_thread(mission.drain_owned_work, lines.extend))
    channel, prepare = await next_message(server)
    assert (prepare.kind, prepare.args) == (DRAIN, {'prepare': True})
    await reply(server, channel, prepare, outcome='ok', value={'active': True})
    channel, listing = await next_message(server)
    assert listing.kind == QUERY
    await reply(server, channel, listing, outcome='denied', error='listing unavailable')
    channel, finish = await next_message(server)
    assert (finish.kind, finish.args) == (DRAIN, {})
    assert not draining.done()
    assert 'listing unavailable' in caplog.text
    assert lines == []
    await reply(server, channel, finish, outcome='ok')
    await draining
