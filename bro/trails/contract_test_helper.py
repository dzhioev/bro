import json
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Protocol, cast

import pytest

from bro.base.lulid import lulid
from bro.trails import rewind
from bro.trails.cost import strict_trail_cost, trail_cost
from bro.trails.local import LocalStore
from bro.trails.model import (
  AppendConflict,
  Edge,
  Fold,
  InvalidRequest,
  NoProjector,
  Record,
  RowEntry,
  Run,
  StartRequest,
  StoredHeader,
  ToolNotFound,
  TrailCollision,
  TrailHasForks,
  TrailNotFound,
  record_sha256,
  timestamp,
  tools_sha256,
  trail_sha256,
)
from bro.trails.projectors import (
  Message,
  Projector,
  count_kind,
  message,
  registry,
)
from bro.trails.reading import IncompleteIndexError
from bro.trails.search import SearchPage, SearchQuery, Walk
from bro.trails.store import TrailsStore
from bro.trails.transfer import export_trails, exported_header, import_layout


@dataclass
class Projection:
  fold_revision: int = 1
  messages_revision: int = 1
  fail_messages_at: int | None = None
  failing: bool = False
  installed: bool = True
  folded: list[int] | None = None
  projected_messages: dict[str, list[Message]] | None = None

  def fold(self, state: Fold, step: int, record: str) -> tuple[Fold, RowEntry]:
    if self.folded is not None:
      self.folded.append(step)
    if self.failing:
      raise RuntimeError('broken projector')
    entry: RowEntry = {'kind': 'input', 'ts': None}
    if record == 'credited call':
      entry['call'] = {'model': 'gpt-5.6-terra', 'usage': {'input_tokens': 1, 'output_tokens': 1}}
    return count_kind(state, 'input', turn=True), entry

  def messages(self, step: int, record: str) -> list[Message]:
    if step == self.fail_messages_at:
      raise RuntimeError('broken message')
    if self.projected_messages is not None and record in self.projected_messages:
      return self.projected_messages[record]
    return [message(step, None, 'user_input', content=record)]

  def get(self, record: Record) -> Projector | None:
    if not self.installed or (record['format'], record['version']) != ('fixture', 1):
      return None
    return Projector(
      format='fixture',
      fold_revision=self.fold_revision,
      messages_revision=self.messages_revision,
      versions=frozenset({1}),
      fold=self.fold,
      messages=self.messages,
      message_types=frozenset({'user_input'}),
      owner=lambda _: None,
      system_prompt=lambda _: None,
      tools=lambda _: None,
    )


@dataclass
class Clock:
  now: datetime = datetime(2026, 11, 30, 12, tzinfo=UTC)

  def __call__(self) -> datetime:
    return self.now


class StoreFactory(Protocol):
  def __call__(self, name: str) -> TrailsStore: ...


@dataclass
class LocalFactory:
  root: Path
  projection: Projection
  clock: Clock

  def __call__(self, name: str) -> TrailsStore:
    return LocalStore(self.root / name, projector_for=self.projection.get, clock=self.clock)


@pytest.fixture
def projection() -> Projection:
  return Projection(folded=[])


@pytest.fixture
def clock() -> Clock:
  return Clock()


def start_request(*, edge: Edge | None = None) -> StartRequest:
  request: StartRequest = {
    'id': lulid(),
    'record': {'format': 'fixture', 'version': 1, 'id': 'record'},
    'run': {
      'harness': 'fixture',
      'bro': 'dev',
      'version': '0.1',
      'surface': 'call',
      'hold': 'guided',
      'interactive': True,
      'recipe': {'model': 'test', 'provider': 'test'},
    },
  }
  if edge is not None:
    request['forked_from'] = edge
  return request


class StoreContract:
  def test_start_is_decided_by_stored_declarations(self, stores: StoreFactory) -> None:
    request = start_request()
    with stores('store') as store:
      answer = store.start_trail(request)
      assert answer == {
        'id': request['id'],
        'started_at': store.get_trail(request['id'])['started_at'],
        'extent': 0,
        'created': True,
      }
      store.append_records(request['id'], 0, ['a'])
      reordered: StartRequest = {
        **request,
        'run': {**request['run'], 'recipe': {'provider': 'test', 'model': 'test'}},
      }
      assert store.start_trail(reordered) == {**answer, 'extent': 1, 'created': False}
      with pytest.raises(TrailCollision):
        store.start_trail({**request, 'run': {**request['run'], 'interactive': False}})
      with pytest.raises(InvalidRequest, match='lulid'):
        store.start_trail({**request, 'id': 'not-a-lulid'})
      with pytest.raises(InvalidRequest, match='unknown fields'):
        store.start_trail(cast(StartRequest, {**request, 'extent': 0}))

  def test_start_refuses_non_json_declarations(self, stores: StoreFactory) -> None:
    request = start_request()
    with stores('store') as store:
      for recipe in ({'values': ('tuple',)}, {1: 'non-text key'}):
        with pytest.raises(InvalidRequest):
          store.start_trail({**request, 'run': {**request['run'], 'recipe': cast(dict, recipe)}})
      assert store.list_trails()['trails'] == []

  def test_append_and_reads(self, stores: StoreFactory, clock: Clock) -> None:
    request = start_request()
    trail = request['id']
    records = ['nul:\x00', 'separator:\u2028', 'feed:\n']
    tools = [{'name': 'example'}]
    digest = tools_sha256(tools)
    other_tools = [{'name': 'other'}]
    attachments = dict(
      sorted({digest: tools, tools_sha256(other_tools): other_tools}.items(), reverse=True)
    )
    with stores('store') as store:
      started = store.start_trail(request)
      clock.now += timedelta(seconds=1)
      assert store.append_records(trail, 0, records, tools=attachments) == {
        'extent': 3,
        'appended': 3,
      }
      liveness = store.get_trail(trail)['last_alive_at']
      assert liveness > started['started_at']
      clock.now += timedelta(seconds=1)
      assert store.append_records(trail, 0, records) == {
        'extent': 3,
        'appended': 0,
        'duplicate': True,
      }
      assert store.append_records(trail, 3, []) == {'extent': 3, 'appended': 0}
      assert store.get_trail(trail)['last_alive_at'] == liveness
      with pytest.raises(AppendConflict) as conflict:
        store.append_records(trail, 0, ['other', *records[1:]])
      assert (conflict.value.expected, conflict.value.extent) == (0, 3)
      with pytest.raises(AppendConflict):
        store.append_records(trail, 0, records[:1])
      with pytest.raises(AppendConflict):
        store.append_records(trail, 4, ['later'])
      for invalid in (cast(str, 1), '\ud800'):
        with pytest.raises(InvalidRequest):
          store.append_records(trail, 3, ['would be valid', invalid])
      with pytest.raises(InvalidRequest):
        store.append_records(trail, -1, [])
      with pytest.raises(InvalidRequest, match='digest'):
        store.append_records(trail, 3, ['other'], tools={digest: []})
      page = store.get_rows(trail, limit=2)
      assert (page['next'], page['last']) == (1, 1)
      assert [row['record'] for row in page['rows']] == records[:2]
      assert store.get_rows(trail, after=1)['rows'] == [store.get_row(trail, 2)]
      assert store.get_row(trail, 2)['record'] == records[-1]
      assert store.get_rows(trail, after=2) == {'rows': [], 'next': None, 'last': None}
      with pytest.raises(TrailNotFound):
        store.get_row(trail, 3)
      with pytest.raises(InvalidRequest):
        store.get_rows(trail, limit=501)
      assert store.get_messages(trail, types={'assistant'}, limit=2) == {
        'messages': [],
        'next': 1,
        'last': 1,
      }
      assert [event.get('content') for event in store.collect_messages(trail, extent=3)] == records
      assert [row['record'] for row in store.collect_rows(trail, extent=2)] == records[:2]
      assert store.get_trail(trail)['tools'] == list(attachments)
      assert store.get_tool(digest) == tools
      assert store.check(trail) == [
        {
          'trail_id': trail,
          'extent': 3,
          'ok': True,
          'digest': trail_sha256(record_sha256(record) for record in records),
        }
      ]

  def test_import_preserves_native_message_and_usage_key_order(
    self,
    stores: StoreFactory,
    projection: Projection,
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    monkeypatch.setattr(projection, 'get', registry.get)
    request = start_request()
    request['record'] = {'format': 'bro', 'version': 2, 'id': 'record'}
    request['run']['harness'] = 'bro'
    trail = request['id']
    at = timestamp(clock.now)
    arguments = {'target': 'notes.md', 'dry_run': True, 'timeout_seconds': 5}
    usage = {'output_tokens': 3, 'input_tokens': 12}
    content = {'type': 'text', 'text': 'notes'}
    records = [
      json.dumps(
        {
          'kind': 'llm_call',
          'at': at,
          'wire': 'responses',
          'body': {
            'response': {
              'model': 'fixture-model',
              'status': 'completed',
              'usage': usage,
              'output': [
                {
                  'type': 'function_call',
                  'name': 'read',
                  'call_id': 'call_1',
                  'arguments': json.dumps(arguments),
                }
              ],
            }
          },
        }
      ),
      json.dumps(
        {
          'kind': 'tool_result',
          'at': at,
          'tool_name': 'read',
          'call_id': 'call_1',
          'is_error': False,
          'body': [content],
        }
      ),
    ]
    exported = tmp_path / 'order-export'
    with LocalStore(tmp_path / 'order-source', clock=clock) as source:
      source.start_trail(request)
      source.append_records(trail, 0, records)
      export_trails(source, [trail], exported)
    with stores('order-destination') as destination:
      assert import_layout(exported, destination) == [{'trail_id': trail, 'extent': len(records)}]
      call_usage, call, result = destination.get_messages(trail)['messages']
      assert call_usage['type'] == 'llm_call' and 'usage' not in call_usage
      entry = destination.get_row(trail, 0)['index']
      assert entry is not None and 'call' in entry
      assert list(entry['call']['usage'].items()) == list(usage.items())
      assert call['type'] == 'tool_call' and 'arguments' in call
      assert list(call['arguments'].items()) == list(arguments.items())
      assert result['type'] == 'tool_result' and 'content' in result
      [block] = result['content']
      assert list(block.items()) == list(content.items())
      index = destination.get_trail(trail)['index']
      assert index is not None
      assert list(index['usage']['fixture-model'].items()) == list(usage.items())

  def test_claude_attachment_keeps_recorded_key_order(
    self, stores: StoreFactory, projection: Projection, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(projection, 'get', registry.get)
    request = start_request()
    request['record'] = {'format': 'claude', 'version': 1, 'id': 'record'}
    request['run']['harness'] = 'claude'
    trail = request['id']
    content = {'path': 'notes.md', 'content': 'notes'}
    record = json.dumps({'type': 'attachment', 'attachment': {'type': 'file', **content}})
    with stores('store') as store:
      store.start_trail(request)
      store.append_records(trail, 0, [record])
      [attachment] = store.get_messages(trail)['messages']
      assert attachment['type'] == 'notification' and 'content' in attachment
      assert list(attachment['content'].items()) == list(content.items())

  def test_liveness_and_end(self, stores: StoreFactory, clock: Clock) -> None:
    request = start_request()
    trail = request['id']
    with stores('store') as store:
      store.start_trail(request)
      clock.now += timedelta(hours=1)
      assert store.get_trail(trail)['end'] == {
        'inference': 'unreported',
        'at': timestamp(clock.now - timedelta(hours=1)),
      }
      store.keepalive(trail)
      assert store.get_trail(trail)['end'] is None
      with pytest.raises(InvalidRequest):
        store.end_trail(trail, 'bad')
      with pytest.raises(InvalidRequest):
        store.end_trail(trail, 'raised')
      store.end_trail(trail, 'raised', 'test detail')
      assert store.get_trail(trail)['end'] == {
        'at': timestamp(clock.now),
        'reason': 'raised',
        'detail': 'test detail',
      }
      clock.now += timedelta(seconds=1)
      store.end_trail(trail, 'ok')
      store.append_records(trail, 0, ['late row'])
      assert store.get_trail(trail)['end'] == {'at': timestamp(clock.now), 'reason': 'ok'}
      assert store.get_trail(trail)['last_alive_at'] == timestamp(clock.now)

  def test_list_filters_cursor_and_delete(self, stores: StoreFactory, clock: Clock) -> None:
    parent = start_request()
    child = start_request(edge={'trail_id': parent['id'], 'step': 0, 'kind': 'resume'})
    other = start_request()
    with stores('store') as store:
      store.start_trail(parent)
      clock.now += timedelta(seconds=1)
      store.start_trail(child)
      store.start_trail({**other, 'run': {**other['run'], 'bro': 'other'}})
      page = store.list_trails(limit=1)
      assert [header['id'] for header in page['trails']] == [max(other['id'], child['id'])]
      assert page['next'] is not None
      assert [header['id'] for header in store.list_trails(cursor=page['next'])['trails']] == [
        min(other['id'], child['id']),
        parent['id'],
      ]
      assert [
        header['id']
        for header in store.iter_trails(harness='fixture', bro='dev', forked_from=parent['id'])
      ] == [child['id']]
      with pytest.raises(InvalidRequest):
        store.list_trails(cursor='!invalid')
      with pytest.raises(InvalidRequest):
        store.list_trails(limit=0)
      with pytest.raises(TrailHasForks) as forks:
        store.delete_trail(parent['id'])
      assert forks.value.forks == [child['id']]
      assert store.delete_trail(child['id']) == {'trail_id': child['id'], 'extent': 0}
      store.delete_trail(parent['id'])
      assert [item['trail_id'] for item in store.check()] == [other['id']]

  def test_rewind_list_selects_recorded_names(
    self, stores: StoreFactory, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    wanted = start_request()
    recipe = {'type': 'engine\x00one', 'model': 'v1'}
    wanted['run'].update(harness='Fixture[1]', bro='Ops', recipe=recipe)
    alternate = start_request()
    alternate['run'].update(
      harness='Fixture[2]', bro='staff', recipe={'type': 'other', 'model': 'fallback'}
    )
    run = wanted['run']
    excluded_runs: list[Run] = [
      {**run, 'harness': 'fixture[1]'},
      {**run, 'bro': 'ops'},
      {**run, 'recipe': {**recipe, 'type': 'xengine\x00one'}},
      {**run, 'recipe': {**recipe, 'model': 'v12'}},
      {**run, 'recipe': {'type': 3, 'model': ['v1']}},
      {**run, 'recipe': {}},
    ]
    excluded: list[StartRequest] = [{**start_request(), 'run': run} for run in excluded_runs]
    with stores('store') as store:
      for request in (wanted, alternate, *excluded):
        store.start_trail(request)
      monkeypatch.setattr(rewind, 'default_store', lambda: nullcontext(store))
      assert (
        rewind.main(
          [
            'rewind',
            'list',
            '--harness',
            'missing,Fixture[?]',
            '--bro',
            'staff,Ops*',
            '--provider',
            'engine?one,other',
            '--model',
            'v?,fallback',
          ]
        )
        == 0
      )
      output = capsys.readouterr().out
      assert wanted['id'] in output and alternate['id'] in output
      assert all(request['id'] not in output for request in excluded)
      for option in ('--provider', '--model'):
        assert rewind.main(['rewind', 'list', '--harness', 'other,Fixture[1]', option, '*']) == 0
        output = capsys.readouterr().out
        assert wanted['id'] in output and alternate['id'] not in output
        assert all(request['id'] not in output for request in excluded[-2:])

  def test_rewind_list_overlaps_the_trail_lifetime(
    self,
    stores: StoreFactory,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    with stores('store') as store:
      live = store.start_trail(start_request())['id']
      unreported = store.start_trail(start_request())['id']
      ended_before = store.start_trail(start_request())['id']
      clock.now += timedelta(minutes=15)
      store.end_trail(ended_before, 'ok')
      clock.now += timedelta(minutes=15)
      ended_at_start = store.start_trail(start_request())['id']
      clock.now += timedelta(minutes=15)
      store.end_trail(ended_at_start, 'ok')
      clock.now += timedelta(minutes=15)
      started_at_end = store.start_trail(start_request())['id']
      store.keepalive(live)
      store.append_records(ended_before, 0, ['late row'])
      monkeypatch.setattr(rewind, 'default_store', lambda: nullcontext(store))
      assert (
        rewind.main(
          [
            'rewind',
            'list',
            '--start',
            '2026-11-30T12:45',
            '--end',
            '2026-11-30T13',
          ]
        )
        == 0
      )
      output = capsys.readouterr().out
      assert output.index(ended_at_start) < output.index(live)
      assert 'done:ok' in output and 'live' in output
      assert all(trail not in output for trail in (unreported, ended_before, started_at_end))

  def test_list_pages_are_cut_between_matches(self, stores: StoreFactory, clock: Clock) -> None:
    with stores('store') as store:
      matches = []
      for model in ('hit-oldest', 'miss', 'hit-middle', 'hit-newest', 'miss'):
        request = start_request()
        request['run']['recipe'] = {'model': model}
        if model != 'miss':
          matches.append(request['id'])
        store.start_trail(request)
        clock.now += timedelta(seconds=1)
      assert [header['id'] for header in store.iter_trails(model='hit-*', limit=1)] == matches[::-1]

  def test_missing_items(self, stores: StoreFactory) -> None:
    trail = start_request()['id']
    with stores('store') as store:
      for operation in (
        lambda: store.get_trail(trail),
        lambda: store.get_rows(trail),
        lambda: store.get_row(trail, 0),
        lambda: store.get_messages(trail),
        lambda: store.append_records(trail, 0, []),
        lambda: store.end_trail(trail, 'ok'),
        lambda: store.keepalive(trail),
        lambda: store.delete_trail(trail),
        lambda: store.reindex(trail),
        lambda: store.check(trail),
        lambda: store.seal_import(trail, trail_sha256([])),
        lambda: store.import_rows(trail, 0, []),
      ):
        with pytest.raises(TrailNotFound):
          operation()
      with pytest.raises(ToolNotFound):
        store.get_tool(tools_sha256([]))

  def test_index_advances_catches_up_and_rebuilds(
    self, stores: StoreFactory, projection: Projection
  ) -> None:
    request = start_request()
    trail = request['id']
    assert projection.folded is not None
    with stores('store') as store:
      store.start_trail(request)
      index = store.list_trails()['trails'][0]['index']
      assert index is not None and index['through'] == 0
      store.append_records(trail, 0, ['a'])
      assert projection.folded == [0]
      projection.failing = True
      store.append_records(trail, 1, ['b'])
      assert store.list_trails()['trails'][0]['index'] == {
        **index,
        'through': 1,
        'turns': 1,
        'kinds': {'input': 1},
      }
      assert [event.get('content') for event in store.get_messages(trail)['messages']] == ['a', 'b']
      projection.failing = False
      projection.folded.clear()
      store.append_records(trail, 2, ['c'])
      assert not projection.folded
      assert store.get_trail(trail)['extent'] == 3
      assert projection.folded == [1, 2]
      projection.fold_revision += 1
      projection.folded.clear()
      store.append_records(trail, 3, ['d'])
      assert not projection.folded
      assert store.get_rows(trail)['rows'][-1]['index'] is not None
      assert projection.folded == list(range(4))
      previous = store.get_trail(trail)['index']
      assert previous is not None
      projection.folded.clear()
      rebuilt = store.reindex(trail)['index']
      assert rebuilt is not None and rebuilt['current'] and rebuilt['through'] == 4
      assert rebuilt['build'] != previous['build']
      assert projection.folded == list(range(4))

  def test_search_stamp_advance_and_forced_rebuild(
    self, stores: StoreFactory, projection: Projection
  ) -> None:
    with stores('search') as store:
      trail = store.start_trail(start_request())['id']
      initial = store.get_trail(trail)['search']
      assert initial is not None and initial['through'] == 0
      store.append_records(trail, 0, ['first'])
      committed = {**initial, 'through': 1}
      assert store.list_trails()['trails'][0]['search'] == committed

      projection.fail_messages_at = 1
      store.append_records(trail, 1, ['second'])
      header = store.get_trail(trail)
      assert header['extent'] == 2 and header['search'] == committed
      assert header['index'] is not None and header['index']['through'] == 2
      broken = store.reindex(trail)
      failed = broken['search']
      assert broken['index'] is not None and broken['index']['current']
      assert failed is not None and not failed['current'] and failed['through'] == 0
      assert failed['build'] != initial['build']
      assert failed.get('failed') == {'step': 1, 'error': 'broken message'}
      stored = store.get_trail(trail)['search']
      projection.fail_messages_at = None
      store.append_records(trail, 2, ['third'])
      assert store.get_trail(trail)['search'] == stored

      rebuilt = store.reindex(trail)['search']
      assert rebuilt is not None and rebuilt['current'] and rebuilt['through'] == 3
      assert rebuilt['build'] != failed['build'] and 'failed' not in rebuilt

  def test_search_stamp_is_forward_only(self, stores: StoreFactory, projection: Projection) -> None:
    with stores('search-revisions') as store:
      projection.messages_revision += 1
      trail = store.start_trail(start_request())['id']
      store.append_records(trail, 0, ['first'])
      current = store.get_trail(trail)['search']
      assert current is not None and current['through'] == 1

      projection.messages_revision -= 1
      store.append_records(trail, 1, ['second'])
      assert store.get_trail(trail)['search'] == current
      refused = store.reindex(trail)
      assert refused['index'] is not None and refused['index']['current']
      assert refused['search'] == {**current, 'current': False, 'refused': True}

      projection.installed = False
      store.append_records(trail, 2, ['third'])
      assert store.reindex(trail)['search'] == refused['search']
      assert store.list_trails()['trails'][0]['search'] == current

      projection.installed = True
      projection.messages_revision += 2
      assert store.get_trail(trail)['search'] == current
      rebuilt = store.reindex(trail)['search']
      assert rebuilt is not None and rebuilt['current'] and rebuilt['through'] == 3
      assert rebuilt['by'] != current['by'] and rebuilt['build'] != current['build']

  @pytest.mark.parametrize('has_stamp', [False, True])
  def test_messages_never_refresh_an_absent_or_behind_index(
    self, stores: StoreFactory, projection: Projection, has_stamp: bool
  ) -> None:
    projection.installed = has_stamp
    with stores('messages-without-index') as store:
      trail = store.start_trail(start_request())['id']
      projection.failing = True
      store.append_records(trail, 0, ['first', 'second'])
      [header] = store.list_trails()['trails']
      stamp = header['index']
      if has_stamp:
        assert stamp is not None and stamp['through'] == 0
      else:
        assert stamp is None
      projection.installed = True
      assert projection.folded is not None
      projection.folded.clear()
      page = store.get_messages(trail, after=0)
      assert [event.get('content') for event in page['messages']] == ['second']
      assert projection.folded == []
      assert store.list_trails()['trails'][0]['index'] == stamp

  def test_cost_uses_credited_entries_and_requires_full_coverage(
    self, stores: StoreFactory, projection: Projection
  ) -> None:
    request = start_request()
    request['run']['recipe'] = {'type': 'openai', 'model': 'gpt-5.6-terra'}
    with stores('cost') as store:
      trail = store.start_trail(request)['id']
      store.append_records(trail, 0, ['credited call'])
      assert trail_cost(store, trail) == Decimal('0.000014')
      assert strict_trail_cost(store, trail) == Decimal('0.000014')

      projection.failing = True
      store.append_records(trail, 1, ['unindexed call'])
      assert trail_cost(store, trail) is None
      with pytest.raises(IncompleteIndexError, match='complete call index through extent 2'):
        strict_trail_cost(store, trail)

  def test_no_projector_serves_stored_index(
    self, stores: StoreFactory, projection: Projection
  ) -> None:
    request = start_request()
    trail = request['id']
    with stores('store') as store:
      store.start_trail(request)
      store.append_records(trail, 0, ['a'])
      stamp = store.get_trail(trail)['index']
      projection.installed = False
      store.append_records(trail, 1, ['b'])
      assert store.get_trail(trail)['index'] == stamp
      assert store.get_row(trail, 0)['index'] is not None
      assert store.get_row(trail, 1)['index'] is None
      with pytest.raises(NoProjector):
        store.get_messages(trail)
      assert stamp is not None
      outcome = store.reindex(trail)['index']
      assert outcome is not None and outcome.get('refused') and not outcome['current']
      assert outcome['build'] == stamp['build']
      absent = store.start_trail(start_request())['id']
      assert store.get_trail(absent)['index'] is None
      with pytest.raises(NoProjector) as error:
        store.get_messages(absent)
      assert (error.value.format, error.value.version) == ('fixture', 1)
      with pytest.raises(NoProjector):
        store.reindex(absent)

  def test_import_admission_and_seal(self, stores: StoreFactory) -> None:
    request = start_request()
    trail = request['id']
    record = 'source row'
    digest = trail_sha256([record_sha256(record)])
    tools = [{'name': 'tool'}]
    other_tools = [{'name': 'other'}]
    extra_tools = [{'name': 'extra'}]
    tool = tools_sha256(tools)
    other = tools_sha256(other_tools)
    extra = tools_sha256(extra_tools)
    with stores('source') as source, stores('destination') as destination:
      source.start_trail(request)
      source.append_records(trail, 0, [record], tools={tool: tools, other: other_tools})
      source.end_trail(trail, 'ok')
      header = exported_header(source.get_trail(trail))
      first = destination.begin_import(header)
      assert first == {'trail_id': trail, 'extent': 0, 'digest': trail_sha256([]), 'created': True}
      imported = destination.get_trail(trail)
      assert imported['index'] is not None
      assert imported['search'] is not None and imported['search']['through'] == 0
      with pytest.raises(TrailCollision):
        destination.start_trail(request)
      with pytest.raises(TrailCollision):
        destination.append_records(trail, 0, [record])
      with pytest.raises(TrailCollision):
        destination.import_rows(trail, 0, [record, record])
      with pytest.raises(TrailCollision):
        destination.begin_import({**header, 'extent': 2})
      with pytest.raises(InvalidRequest, match='incomplete'):
        destination.seal_import(trail, first['digest'])
      assert destination.import_rows(trail, 0, [record])['appended'] == 1
      assert destination.import_rows(trail, 0, [record]).get('duplicate')
      with pytest.raises(InvalidRequest, match='incomplete'):
        destination.seal_import(trail, digest)
      destination.import_rows(
        trail, 1, [], tools={other: other_tools, extra: extra_tools, tool: tools}
      )
      assert destination.begin_import(header) == {
        **first,
        'extent': 1,
        'digest': digest,
        'created': False,
      }
      with pytest.raises(TrailCollision):
        destination.seal_import(trail, first['digest'])
      assert destination.seal_import(trail, digest) == {'trail_id': trail, 'extent': 1}
      assert destination.seal_import(trail, digest).get('duplicate')
      assert destination.begin_import(header) == {
        **first,
        'extent': 1,
        'digest': digest,
        'created': False,
      }
      with pytest.raises(TrailCollision):
        destination.seal_import(trail, first['digest'])
      assert destination.import_rows(trail, 0, [record]).get('duplicate')
      with pytest.raises(TrailCollision):
        destination.import_rows(trail, 1, ['more'])
      assert exported_header(destination.get_trail(trail)) == header

  def test_transfer_round_trip_ancestry_and_inferred_end(
    self, stores: StoreFactory, clock: Clock, tmp_path: Path
  ) -> None:
    parent = start_request()
    trail = parent['id']
    child = start_request(edge={'trail_id': trail, 'step': 0, 'kind': 'resume'})
    tool_list = [{'name': 'zero-row tool'}]
    digest = tools_sha256(tool_list)
    with stores('source') as source, stores('destination') as destination:
      source.start_trail(parent)
      source.append_records(trail, 0, ['source input'])
      source.start_trail(child)
      source.append_records(child['id'], 0, [], tools={digest: tool_list})
      source.end_trail(child['id'], 'ok')
      clock.now += timedelta(hours=1)
      served = source.get_trail(trail)['end']
      assert served is not None and 'inference' in served
      header = exported_header(source.get_trail(trail))
      with pytest.raises(InvalidRequest):
        destination.begin_import(cast(StoredHeader, {**header, 'end': served}))
      with pytest.raises(InvalidRequest, match='parent'):
        destination.begin_import(exported_header(source.get_trail(child['id'])))
      output = tmp_path / 'export'
      assert [item['trail_id'] for item in export_trails(source, [child['id']], output)] == [
        trail,
        child['id'],
      ]
      exported = output / 'trails' / trail
      assert json.loads((exported / 'header.json').read_bytes())['end'] is None
      assert not (exported / 'fold.json').exists()
      assert [item['trail_id'] for item in import_layout(output, destination)] == [
        trail,
        child['id'],
      ]
      assert all(item.get('duplicate') for item in import_layout(output, destination))
      assert source.check() == destination.check()
      assert destination.get_trail(trail)['end'] == served
      assert destination.get_messages(trail) == source.get_messages(trail)
      assert destination.get_tool(digest) == tool_list

  def test_resumed_directory_import_proves_the_prefix(
    self, stores: StoreFactory, tmp_path: Path
  ) -> None:
    request = start_request()
    trail = request['id']
    output = tmp_path / 'export'
    changed = tmp_path / 'changed'
    records = [str(index) for index in range(215)]
    with stores('source') as source, stores('other') as other, stores('destination') as destination:
      source.start_trail(request)
      other.start_trail(request)
      source.append_records(trail, 0, records)
      other.append_records(trail, 0, ['different', *records[1:]])
      export_trails(source, None, output)
      export_trails(other, None, changed)
      destination.begin_import(exported_header(source.get_trail(trail)))
      destination.import_rows(trail, 0, records[:12])
      before = destination.check(trail)
      with pytest.raises(TrailCollision):
        import_layout(changed, destination)
      assert destination.check(trail) == before
      assert import_layout(output, destination) == [{'trail_id': trail, 'extent': len(records)}]
      assert source.check() == destination.check()
      assert [
        row['record'] for row in destination.collect_rows(trail, extent=len(records))
      ] == records
      with pytest.raises(TrailCollision):
        import_layout(changed, destination)

  def test_search_filters_message_time_and_resolves_tools_across_pages(
    self, stores: StoreFactory, projection: Projection, clock: Clock
  ) -> None:
    when = timestamp(clock.now)
    projection.projected_messages = {
      'early': [
        message(0, timestamp(clock.now - timedelta(days=1)), 'user_input', content='target')
      ],
      'choices': [
        message(1, when, 'tool_call', tool_name='First', call_id='repeat', arguments='target'),
        message(1, when, 'tool_call', tool_name='Read\0File', call_id='repeat', arguments='target'),
        message(1, when, 'tool_result', call_id='repeat', content='target'),
        message(1, when, 'tool_result', call_id='unknown', content='target'),
        message(1, when, 'notification', event='prompt_snapshot', content='target'),
        message(1, when, 'system_prompt', content='target'),
        message(1, when, 'notification', event='other', content='target'),
        message(1, timestamp(clock.now + timedelta(days=1)), 'assistant', content='target'),
      ],
    }
    with stores('search') as store:
      request = start_request()
      request['run']['recipe'] = {'type': 'fixture', 'model': 'version-a'}
      trail = store.start_trail(request)['id']
      store.append_records(trail, 0, ['early', 'choices', 'target without a timestamp'])
      other = store.start_trail(start_request())['id']
      store.append_records(other, 0, ['target'])
      query: SearchQuery = {
        'pattern': 'TARGET',
        'ignore_case': True,
        'harness': 'missing,fix*',
        'bro': 'd?v',
        'provider': 'fixture',
        'model': 'version-*',
        'start': '2026-11-30',
        'end': '2026-12-01',
      }
      hits = [hit for page in search_pages(store, query, limit=1) for hit in page['hits']]
      assert [(hit['trail_id'], hit['step'], hit['position']) for hit in hits] == [
        (trail, 1, position) for position in (0, 1, 2, 3, 6)
      ]
      assert hits[0]['lines'] == [{'text': 'target', 'match': True, 'spans': [(0, 6)]}]
      tools = search_pages(store, {**query, 'tool': 'Read*', 'types': 'tool_*'}, limit=1)
      assert [(hit['type'], hit.get('tool_name')) for page in tools for hit in page['hits']] == [
        ('tool_call', 'Read\0File'),
        ('tool_result', 'Read\0File'),
      ]
      prompts = store.search({**query, 'types': 'system_prompt'})
      assert [hit['type'] for hit in prompts['hits']] == ['notification', 'system_prompt']
      included = store.search({**query, 'system_prompts': True})
      assert [hit['position'] for hit in included['hits']] == list(range(7))
      with pytest.raises(TrailNotFound):
        store.search({'pattern': 'target', 'trails': [lulid()]})

  def test_search_chain_order_deduplicates_prefixes_and_stops_at_a_break(
    self, stores: StoreFactory, clock: Clock
  ) -> None:
    with stores('chains') as store:
      parent = start_request()
      root = store.start_trail(parent)['id']
      store.append_records(root, 0, ['target root 0', 'target root 1', 'target root 2'])
      clock.now += timedelta(seconds=1)
      child = start_request(edge={'kind': 'branch', 'trail_id': root, 'step': 2})
      older = store.start_trail(child)['id']
      store.append_records(older, 0, ['target older'])
      clock.now += timedelta(seconds=1)
      child = start_request(edge={'kind': 'branch', 'trail_id': root, 'step': 0})
      newer = store.start_trail(child)['id']
      store.append_records(newer, 0, ['target newer'])
      clock.now += timedelta(seconds=1)
      child = start_request(edge={'kind': 'branch', 'trail_id': older, 'step': 9})
      broken = store.start_trail(child)['id']
      store.append_records(broken, 0, ['target broken'])
      pages = search_pages(
        store,
        {'pattern': 'target', 'trails': [older, newer, root], 'chain': True},
        limit=1,
      )
      assert [(hit['trail_id'], hit['step']) for page in pages for hit in page['hits']] == [
        (root, 0),
        (newer, 0),
        (root, 1),
        (root, 2),
        (older, 0),
      ]
      assert sum(page['coverage']['current'] for page in pages) == 3
      page = store.search({'pattern': 'target', 'trails': [broken], 'chain': True})
      assert [hit['trail_id'] for hit in page['hits']] == [older, broken]
      assert page['coverage']['current'] == page['coverage']['failed'] == 1
      page = store.search({'pattern': 'target'})
      assert [hit['trail_id'] for hit in page['hits']] == [broken, newer, older, root, root, root]

  def test_search_keeps_a_chain_cut_when_parent_grows_between_pages(
    self,
    stores: StoreFactory,
  ) -> None:
    with stores('growing-chain') as store:
      ancestor = store.start_trail(start_request())['id']
      store.append_records(ancestor, 0, ['target ancestor'])
      parent = store.start_trail(
        start_request(edge={'kind': 'branch', 'trail_id': ancestor, 'step': 0})
      )['id']
      store.append_records(parent, 0, ['target parent'])
      child = store.start_trail(
        start_request(edge={'kind': 'branch', 'trail_id': parent, 'step': 1})
      )['id']
      store.append_records(child, 0, ['target child'])
      query: SearchQuery = {'pattern': 'target', 'trails': [child], 'chain': True}
      first = store.search(query, limit=1)
      assert [hit['trail_id'] for hit in first['hits']] == [parent]
      assert first['next'] is not None
      store.append_records(parent, 1, ['target appended'])
      second = store.search(query, first['next'])
      assert [hit['trail_id'] for hit in second['hits']] == [child]
      assert second['coverage']['failed'] == 1
      assert second['next'] is None

  def test_search_page_character_bound_is_between_entries(self, stores: StoreFactory) -> None:
    text = '\n'.join(['x' * 415] * 21 + ['target' + 'x' * 415] + ['x' * 415] * 20)
    record = '\n'.join([text] * 30)
    with stores('characters') as store:
      trail = store.start_trail(start_request())['id']
      store.append_records(trail, 0, [record] * 4)
      query: SearchQuery = {'pattern': 'target', 'before': 20, 'after': 20}
      first, last = search_pages(store, query)
      assert {hit['step'] for hit in first['hits']} == {0, 1, 2}
      assert {hit['step'] for hit in last['hits']} == {3}
      assert len(first['hits']) == 3 * len(last['hits'])

  def test_search_budget_resumes_after_rejected_headers_and_entries(
    self, stores: StoreFactory, clock: Clock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with stores('budget') as store:
      found = start_request()
      trail = store.start_trail(found)['id']
      store.append_records(trail, 0, ['target first', 'target second'])
      clock.now += timedelta(seconds=1)
      excluded = start_request()
      excluded['run']['bro'] = 'other'
      store.start_trail(excluded)
      ticks = 0.0
      passed, advance = Walk.passed, Walk.advance

      def pass_trail(self, segment):
        nonlocal ticks
        passed(self, segment)
        if not segment.selected:
          ticks = self.deadline

      def advance_entry(self, *args, **kwargs):
        nonlocal ticks
        advance(self, *args, **kwargs)
        ticks = self.deadline

      monkeypatch.setattr('bro.trails.search.monotonic', lambda: ticks)
      monkeypatch.setattr(Walk, 'passed', pass_trail)
      monkeypatch.setattr(Walk, 'advance', advance_entry)
      rejected, first, second, done = search_pages(store, {'pattern': 'target', 'bro': 'dev'})
      assert rejected['hits'] == [] and rejected['reached'] == timestamp(clock.now)
      assert [hit['step'] for hit in first['hits']] == [0]
      assert [hit['step'] for hit in second['hits']] == [1]
      assert done['hits'] == [] and done['coverage']['trails'] == 1
      assert done['reached'] == store.get_trail(trail)['started_at']

  def test_search_coverage_follows_the_build_read(
    self, stores: StoreFactory, projection: Projection
  ) -> None:
    with stores('coverage') as store:
      projection.installed = False
      absent = store.start_trail(start_request())['id']
      store.append_records(absent, 0, ['not indexed'])
      assert store.search({'pattern': 'target'})['coverage']['absent'] == 1
      projection.installed = True
      trail = store.start_trail(start_request())['id']
      store.append_records(trail, 0, ['target', 'target'])
      query: SearchQuery = {'pattern': 'target', 'trails': [trail]}
      page = store.search(query, limit=1)
      assert page['coverage']['trails'] == 0 and page['next'] is not None
      store.reindex(trail)
      last = store.search(query, page['next'])
      assert [hit['step'] for hit in last['hits']] == [1]
      assert last['coverage']['older'] == 1
      assert store.search(query)['coverage']['current'] == 1
      projection.fail_messages_at = 1
      store.reindex(trail)
      assert store.search(query)['coverage']['failed'] == 1

  def test_search_skips_a_message_that_cannot_finish(
    self, stores: StoreFactory, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from bro.trails import search
    from bro.trails.search_text import EntryMatchTimeout

    match_entry = search.match_entry

    def time_out_first(entry, *args, **kwargs):
      if entry['step'] == 0:
        raise EntryMatchTimeout('test timeout')
      return match_entry(entry, *args, **kwargs)

    monkeypatch.setattr(search, 'match_entry', time_out_first)
    with stores('timeout') as store:
      trail = store.start_trail(start_request())['id']
      store.append_records(trail, 0, ['target', 'target'])
      page = store.search({'pattern': 'target'})
      assert page['skipped'] == [{'trail_id': trail, 'step': 0, 'position': 0}]
      assert [hit['step'] for hit in page['hits']] == [1]


def search_pages(
  store: TrailsStore, query: SearchQuery, *, limit: int | None = None
) -> list[SearchPage]:
  cursor = None
  pages: list[SearchPage] = []
  seen: set[str] = set()
  while True:
    page = store.search(query, cursor, limit)
    pages.append(page)
    cursor = page['next']
    if cursor is None:
      return pages
    assert cursor not in seen and len(pages) < 100
    seen.add(cursor)


def transfer_between(source: StoreFactory, destination: StoreFactory, tmp_path: Path) -> None:
  request = start_request()
  trail_id = request['id']
  tools = [{'name': 'transfer tool'}]
  digest = tools_sha256(tools)
  output = tmp_path / 'export'
  with source('source') as original, destination('destination') as restored:
    original.start_trail(request)
    original.append_records(
      trail_id, 0, [f'{step}:\n\x00\u2028' for step in range(215)], tools={digest: tools}
    )
    original.end_trail(trail_id, 'ok')
    export_trails(original, None, output)
    import_layout(output, restored)
    assert restored.check() == original.check()
    assert restored.check(trail_id)[0]['ok']
    assert restored.get_tool(digest) == tools
