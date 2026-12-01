import asyncio

import pytest

from bro import quest, summon
from bro.broker import brotocol
from bro.broker.environment import BROKER_CHANNEL
from bro.quest_test_helper import (
  entry,
  message_id,
  next_message,
  quest_record,
  reply,
  running_server,
)


def test_help_points_at_quest_and_the_manual_launch(capsys):
  with pytest.raises(SystemExit):
    summon.main(['summon', '--help'])
  output = ' '.join(capsys.readouterr().out.split())
  assert 'with `quest`' in output
  assert 'ride solo --summoned <token>' in output
  assert '--detach' in output
  assert '--pass' in output


def test_bare_summon_forwards_the_request(monkeypatch):
  calls: list[tuple] = []
  monkeypatch.setattr(
    summon,
    'relay_summon',
    lambda target, prompt, *, timeout, into, hold, grant, revoke, limit, passes, share, llm, harness, placement, export, talk, manual: (
      calls.append((target, prompt, timeout, into)) or 0
    ),
  )

  assert summon.main(['summon', '--timeout', '60', 'dev', 'deploy']) == 0
  assert calls == [('dev', 'deploy', 60.0, None)]


def test_manual_summon_refuses_launch_owned_flags(monkeypatch, caplog):
  monkeypatch.setenv(BROKER_CHANNEL, 'tcp://token@127.0.0.1:1')
  for flags in (
    ['--timeout', '60'],
    ['--timeout', 'none'],
    ['--hold', 'attended'],
    ['--harness', 'claude'],
    ['--llm', ':fable5'],
    ['--start'],
    ['--join'],
    ['--unboxed'],
    ['--export'],
  ):
    assert summon.main(['summon', '--manual', *flags, 'dev', 'work']) == 1
  assert sum('launch owns' in record.getMessage() for record in caplog.records) == 9


@pytest.mark.asyncio
# the host's bro option mapping reads a null timeout as the unbounded `none`
@pytest.mark.parametrize(('flag', 'wire'), [('42', 42), ('none', None)])
async def test_detached_summon_waits_for_acceptance(monkeypatch, capsys, flag, wire):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--detach', '--timeout', flag, 'dev', 'work'])
    )
    channel, request = await next_message(server)
    assert request.kind == 'launch'
    assert request.args == {'type': 'bro', 'target': 'dev', 'prompt': 'work', 'timeout': wire}
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))

    assert await task == 0
    assert capsys.readouterr().out == f'{request.id}\n'


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ('flag', 'field', 'value'),
  [
    ('--start', 'placement', 'boxed'),
    ('--join', 'placement', 'join'),
    ('--boxed', 'placement', 'boxed'),
    ('--unboxed', 'placement', 'unboxed'),
  ],
)
async def test_placement_flags_reach_the_request(monkeypatch, flag, field, value):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--detach', flag, 'dev', 'work'])
    )
    channel, request = await next_message(server)
    assert request.args[field] == value
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))
    assert await task == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('flags', [[], ['--join'], ['--manual']])
async def test_pass_flag_reaches_spawned_joined_and_manual_requests(monkeypatch, flags):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(
        summon.main,
        ['summon', '--detach', *flags, '--pass', 'github+work', 'dev', 'work'],
      )
    )
    channel, request = await next_message(server)
    assert request.args['pass'] == ['github+work']
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))
    assert await task == 0


def test_join_refuses_into_before_opening_a_channel(monkeypatch, caplog):
  monkeypatch.delenv(BROKER_CHANNEL, raising=False)

  assert summon.main(['summon', '--join', '--into', 'feature', 'dev', 'work']) == 1

  assert 'shares the summoner' in caplog.text
  assert BROKER_CHANNEL not in caplog.text


@pytest.mark.asyncio
async def test_denied_detached_summon_fails_without_printing_an_id(monkeypatch, capsys, caplog):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--detach', 'dev', 'work'])
    )
    channel, request = await next_message(server)
    await reply(
      server,
      channel,
      request,
      outcome='denied',
      error="summon denied: 'dev' is not in the list",
    )

    assert await task == 1
    assert capsys.readouterr().out == ''
    assert 'summon denied' in caplog.text


@pytest.mark.asyncio
async def test_manual_detached_summon_returns_launch_token_after_acceptance(
  monkeypatch, capsys, caplog
):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--manual', '--detach', 'dev', 'work'])
    )
    channel, request = await next_message(server)
    assert request.args == {'type': 'bro', 'target': 'dev', 'prompt': 'work', 'manual': True}
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))

    assert await task == 0
    assert capsys.readouterr().out == f'{request.id}\n'
    assert (
      summon.manual_launch_command(message_id(request), 'dev')
      == f'/runtime/venv/bin/ride along --summoned {message_id(request)} dev'
    )
    assert summon.manual_launch_command(message_id(request), 'dev') in caplog.text


@pytest.mark.asyncio
async def test_blocking_summon_relays_the_answer(monkeypatch, capsys, caplog):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--pass', 'github+work', 'dev', 'work'])
    )
    channel, request = await next_message(server)
    assert request.args['pass'] == ['github+work']
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))
    await server.transport.send(channel, brotocol.mark(message_id(request), 'trail', trail_id='T1'))
    await reply(server, channel, request, outcome='ok', value='answer')

    assert await task == 0
    assert capsys.readouterr().out == 'answer\n'
    assert request.id in caplog.text
    assert 'T1' in caplog.text


@pytest.mark.asyncio
async def test_unbounded_blocking_summon_relays_the_answer(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--timeout', 'none', 'dev', 'work'])
    )
    channel, request = await next_message(server)
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))
    await reply(server, channel, request, outcome='ok', value='answer')

    assert await task == 0
    assert capsys.readouterr().out == 'answer\n'


@pytest.mark.asyncio
async def test_blocking_summon_returns_at_a_child_question_and_rides_through_memos_and_notices(
  monkeypatch, capsys, caplog
):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--talk', 'worker.question', 'dev', 'work'])
    )
    channel, request = await next_message(server)
    assert request.args['talk'] == ['worker.question']
    await server.transport.send(channel, brotocol.mark(message_id(request), 'accepted'))
    await server.transport.send(
      channel, brotocol.message(message_id(request), 'memo', {'text': 'still working'})
    )
    await server.transport.send(
      channel, brotocol.message(message_id(request), 'notice', {'text': 'ready at https://x'})
    )
    await server.transport.send(
      channel,
      brotocol.message(message_id(request), 'question', {'text': 'approve?'}, id='QUESTION-1'),
    )

    assert await task == quest.QUESTION_EXIT_CODE
    assert capsys.readouterr().out == 'approve?\n'
    assert 'summon sends memo still working' in caplog.text
    assert 'summon sends notice ready at https://x' in caplog.text
    assert f"quest reply {request.id} QUESTION-1 '<text>'" in caplog.text


@pytest.mark.asyncio
async def test_silent_blocking_wait_queries_live_state_then_resumes(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--timeout', '1', 'dev', 'work'])
    )
    channel, original = await next_message(server)
    await server.transport.send(channel, brotocol.mark(message_id(original), 'accepted'))

    query_channel, query = await next_message(server)
    assert query.kind == 'query'
    assert query.args == {'id': original.id}
    await server.transport.send(
      query_channel, brotocol.result(message_id(original), 'ok', value='answer')
    )
    await reply(
      server,
      query_channel,
      query,
      outcome='ok',
      value={'mission': quest_record(message_id(original), 'started', trail_id='T2')},
    )

    assert await task == 0
    assert capsys.readouterr().out == 'answer\n'


@pytest.mark.asyncio
async def test_silent_blocking_wait_interprets_terminal_query(monkeypatch, capsys):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--timeout', '1', 'dev', 'work'])
    )
    _, original = await next_message(server)
    channel, query = await next_message(server)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={
        'mission': quest_record(
          message_id(original),
          'ended',
          result={'outcome': 'ok', 'value': 'retained answer'},
        )
      },
    )

    assert await task == 0
    assert capsys.readouterr().out == 'retained answer\n'


@pytest.mark.asyncio
async def test_silent_blocking_wait_returns_an_open_child_question_from_the_journal(
  monkeypatch, capsys
):
  async with running_server(monkeypatch) as server:
    task = asyncio.create_task(
      asyncio.to_thread(summon.main, ['summon', '--timeout', '1', 'dev', 'work'])
    )
    _, original = await next_message(server)
    channel, query = await next_message(server)
    question = entry(1, 'worker', 'approve?', id='QUESTION-1', pending=True)
    await reply(
      server,
      channel,
      query,
      outcome='ok',
      value={
        'mission': quest_record(
          message_id(original),
          'started',
          talk=['worker.question', 'worker.say'],
          messages=[question],
          chat_seq=1,
        )
      },
    )

    assert await task == quest.QUESTION_EXIT_CODE
    assert capsys.readouterr().out == 'approve?\n'


def test_may_summon_reads_live_authority(monkeypatch):
  from bro.authority_view_test_helper import publish

  publish(monkeypatch, targets=('dev', 'reviewer'))
  assert summon.may_summon() == ('dev', 'reviewer')
  publish(monkeypatch)
  assert summon.may_summon() == ()


def test_errors_without_a_channel(monkeypatch, caplog):
  monkeypatch.delenv(BROKER_CHANNEL, raising=False)
  assert summon.main(['summon', 'dev', 'work']) == 1
  assert BROKER_CHANNEL in caplog.text


def test_summoned_child_env_is_what_the_child_reads_back(monkeypatch):
  for key, value in summon.summoned_child_env({'trail_id': 'T1'}).items():
    monkeypatch.setenv(key, value)
  assert summon.summoned()
  assert summon.summoned_by_from_env() == {'trail_id': 'T1'}


@pytest.mark.parametrize(
  'value',
  [
    '{"unknown":"value"}',
    '{"trail_id":"T1","unknown":true}',
    '{"trail_id":"T1","step":0}',
    '{"trail_id":"T1","call_id":"tool"}',
    '{"trail_id":"T1","step":0,"call_id":null}',
  ],
)
def test_summoner_provenance_refuses_an_unknown_shape(monkeypatch, value):
  monkeypatch.setenv(summon.SUMMONER_ENV, value)
  with pytest.raises(ValueError, match='RIDE_SUMMONER: summoned_by'):
    summon.summoned_by_from_env()


def test_party_member_reads_the_joined_session_mark(monkeypatch):
  assert summon.party_member() is None
  monkeypatch.setenv(summon.PARTY_MEMBER_ENV, 'broker-CH')
  assert summon.party_member() == 'broker-CH'


def test_summoned_child_env_without_a_summoner_carries_no_provenance(monkeypatch):
  env = summon.summoned_child_env(None)
  assert summon.SUMMONER_ENV not in env
  for key, value in env.items():
    monkeypatch.setenv(key, value)
  assert summon.may_summon() is None
  assert summon.summoned_by_from_env() is None


@pytest.mark.parametrize(
  ('flags', 'field', 'value'),
  [
    (
      ['--llm', 'provider:model+passthrough,field=value'],
      'llm',
      'provider:model+passthrough,field=value',
    ),
  ],
)
def test_cli_keeps_recipe_inputs_for_the_host(monkeypatch, flags, field, value):
  calls = []
  monkeypatch.setattr('bro.base.host_config._read', lambda: pytest.fail('session policy reread'))
  monkeypatch.setattr(
    summon, 'relay_summon', lambda target, prompt, **kwargs: calls.append(kwargs) or 0
  )
  assert summon.main(['summon', *flags, 'dev', 'work']) == 0
  assert calls[0][field] == value
