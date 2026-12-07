from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from sys import getswitchinterval, setswitchinterval
from threading import Event
from time import monotonic
from typing import Any

import pytest
import regex

from bro.trails import search_text
from bro.trails.model import InvalidRequest
from bro.trails.pattern import Pattern
from bro.trails.projectors import MessageType, message
from bro.trails.search_text import (
  EntryMatchTimeout,
  MissingSearchWire,
  SearchEntry,
  SearchHit,
  derive_entries,
  match_entry,
)


@pytest.mark.parametrize(
  ('kind', 'value', 'expected'),
  [
    ('assistant', '{"keep":"the original"}\n', '{"keep":"the original"}'),
    ('reasoning', 'one\x00two\n\n', 'one\ufffdtwo'),
    ('user_input', 'only LF separates lines\r', 'only LF separates lines\r'),
    ('system_prompt', '   ', '   '),
    ('tool_call', {'script': 'one\ntwo\n'}, 'script: |\n  one\n  two'),
    ('tool_call', ' [3, true, null] ', '- 3\n- true\n- null'),
    ('tool_call', {'script': '\n  first\nsecond'}, 'script: |-2\n\n    first\n  second'),
    ('tool_call', {'arg': 'a\u0080b'}, 'arg: "a\\u0080b"'),
    ('tool_result', '\u00a0{"id": 1}\u00a0', 'id: 1'),
    ('tool_result', 0, '0'),
    ('tool_result', False, 'false'),
    ('tool_result', {}, '{}'),
    ('notification', {'z': 1, 'a': 1.5}, 'z: 1\na: 1.5'),
    ('error', ['text', {'type': 'image'}], '- text\n- type: image'),
    ('tool_result', '[{"type":"image"}]', '- type: image'),
    ('tool_result', ' {"not":"json",}\n', ' {"not":"json",}'),
    ('tool_result', ' [NaN, Infinity, -Infinity]\n', ' [NaN, Infinity, -Infinity]'),
    ('tool_result', '{"ratio":1e400}', '{"ratio":1e400}'),
    ('tool_result', '["\\ud800"]', '["\\ud800"]'),
    ('tool_result', '\n', None),
    ('assistant', None, None),
    ('tool_result', [{'type': 'image', 'text': 'not text'}], None),
    ('tool_result', [], None),
    ('tool_call', [], ''),
    ('tool_call', None, ''),
    (
      'tool_result',
      [
        {'type': 'text', 'text': 'first'},
        {'type': 'image', 'data': 'not searchable'},
        {'type': 'text', 'text': 'second\n'},
      ],
      'first\nsecond',
    ),
    (
      'tool_result',
      '{"id":"1174","status":"dropped","tags":["trails","framework"]}',
      'id: "1174"\nstatus: dropped\ntags:\n  - trails\n  - framework',
    ),
  ],
)
def test_persisted_search_text(kind: MessageType, value: Any, expected: str | None) -> None:
  fields = (
    {'arguments': value, 'content': 'not the arguments'}
    if kind == 'tool_call'
    else {
      'content': value,
    }
  )
  entries = derive_entries('trail', 4, [message(4, None, kind, **fields)])
  assert [entry['text'] for entry in entries] == ([] if expected is None else [expected])


def test_tool_json_too_deep_to_render_keeps_its_text() -> None:
  value = '[' * 2000 + '0' + ']' * 2000
  entries = derive_entries('trail', 4, [message(4, None, 'tool_result', content=value)])
  assert entries[0]['text'] == value


def test_malformed_text_block_is_not_silently_ignored() -> None:
  projected = message(4, None, 'user_input', content=[{'type': 'text', 'text': 1}])
  with pytest.raises(ValueError, match='must carry a string'):
    derive_entries('trail', 4, [projected])


def test_entries_keep_row_positions_and_unmodified_metadata() -> None:
  call_id = 'call\x00id\n'
  name = 'Bash\t'
  event = 'prompt_snapshot\x00\n'
  log = '\n'.join(
    [
      '44ae3626 2026-11-30 trails: add the PostgreSQL store and its test database',
      '4bfb5972 2026-12-01 oops: provision aurora and serve both trails stores',
      '11509aed 2026-12-02 trails: read through the record store contract',
      '94:_INDEX_TIMEOUT_SECONDS = 15',
    ]
  )
  entries = derive_entries(
    'trail',
    144,
    [
      message(144, None, 'harness_event', raw='unindexed'),
      message(144, None, 'llm_call', content='unindexed'),
      message(144, None, 'user_input'),
      message(144, None, 'tool_call', index=2, tool_name=name, call_id=call_id),
      message(
        144,
        '2026-12-04T23:54:03.0550009+02:30',
        'tool_result',
        index=2,
        call_id=call_id,
        tool_name=None,
        content=log + '\n',
      ),
      message(144, None, 'notification', event=event, content='prompt'),
    ],
  )
  assert entries == [
    {
      'trail_id': 'trail',
      'step': 144,
      'position': 3,
      'type': 'tool_call',
      'text': '',
      'tool_name': name,
      'call_id': call_id,
    },
    {
      'trail_id': 'trail',
      'step': 144,
      'position': 4,
      'type': 'tool_result',
      'text': log,
      'call_id': call_id,
      'ts': '2026-12-04T21:24:03.055000Z',
    },
    {
      'trail_id': 'trail',
      'step': 144,
      'position': 5,
      'type': 'notification',
      'text': 'prompt',
      'event': event,
    },
  ]


@pytest.mark.parametrize(
  'value',
  [
    None,
    '',
    '2026-12-04',
    '2026-12-04T21:24:03',
    '2026-12-04!21:24:03Z',
    '2026-12-04T21:24:03+01:60',
    '2026-12-04T+02:00',
    '2026-12-04T15:01:02+00:0',
    '2026-12-04T24:00:00.0000001Z',
    '2025-W53-1T00:00:00Z',
    '2026-02-30T11:00:00Z',
    '0001-01-01T00:00:00+01:00',
  ],
)
def test_non_instants_leave_no_timestamp(value: str | None) -> None:
  entries = derive_entries('trail', 4, [message(4, value, 'assistant', content='text')])
  assert 'ts' not in entries[0]


@pytest.mark.parametrize(
  ('value', 'expected'),
  [
    ('2026-12-04T15:30.5Z', '2026-12-04T15:30:30.000000Z'),
    ('20261204T15,125-0330', '2026-12-04T18:37:30.000000Z'),
    ('2026-338T15:01:02.123456789Z', '2026-12-04T15:01:02.123456Z'),
    ('2026-W49-5T24:00+00', '2026-12-05T00:00:00.000000Z'),
    ('2026-W53-1T00:00:00Z', '2026-12-28T00:00:00.000000Z'),
  ],
)
def test_normalizes_iso_instants(value: str, expected: str) -> None:
  entries = derive_entries('trail', 4, [message(4, value, 'assistant', content='text')])
  assert entries[0].get('ts') == expected


def test_missing_decoder_fails_the_derivation_even_for_an_unindexed_message() -> None:
  projected = message(4, None, 'harness_event', missing_wire='unknown')
  with pytest.raises(MissingSearchWire) as failure:
    derive_entries('trail', 4, [projected])
  assert failure.value.wire == 'unknown'


def _entry(text: str) -> SearchEntry:
  return {'trail_id': 'trail', 'step': 4, 'position': 2, 'type': 'assistant', 'text': text}


def _match(text: str, source: str, *, before: int = 0, after: int = 0) -> list[SearchHit]:
  return match_entry(_entry(text), Pattern(source).compile_python(), before=before, after=after)


@pytest.mark.parametrize(
  ('source', 'expected'),
  [
    ('^$', [('', [(0, 0)])]),
    (r'b\n', [('ab', [(1, 2)])]),
    (r'\n\n', [('ab', [(2, 2)]), ('', [(0, 0)])]),
    (r'b\n\nc', [('ab', [(1, 2)]), ('', [(0, 0)]), ('cd', [(0, 1)])]),
    ('$', [('ab', [(2, 2)]), ('', [(0, 0)]), ('cd', [(2, 2)])]),
    ('^', [('ab', [(0, 0)]), ('', [(0, 0)]), ('cd', [(0, 0)])]),
  ],
)
def test_line_ownership(source: str, expected: list[tuple[str, list[tuple[int, int]]]]) -> None:
  (hit,) = _match('ab\n\ncd', source)
  assert [(line['text'], line['spans']) for line in hit['lines']] == expected
  assert all(line['match'] for line in hit['lines'])


def test_empty_text_never_matches() -> None:
  assert _match('', '^$') == []


def test_matches_are_leftmost_and_non_overlapping_in_character_offsets() -> None:
  (hit,) = _match('★ababa\rab', 'ab|aba')
  assert hit['lines'] == [{'text': '★ababa\rab', 'match': True, 'spans': [(1, 3), (3, 5), (7, 9)]}]


def test_hits_merge_touching_context_but_not_a_gap_and_keep_location() -> None:
  entry: SearchEntry = {
    'trail_id': 'trail',
    'step': 2,
    'position': 3,
    'type': 'notification',
    'event': 'alert',
    'ts': '2026-12-04T21:24:03.055000Z',
    'text': 'a\nhit\nb\nc\nhit\nd\ngap\ne\nhit',
  }
  first, second = match_entry(entry, Pattern('hit').compile_python(), before=1, after=1)
  assert [line['text'] for line in first['lines']] == ['a', 'hit', 'b', 'c', 'hit', 'd']
  assert [line['match'] for line in first['lines']] == [False, True, False, False, True, False]
  assert second == {
    'trail_id': 'trail',
    'step': 2,
    'position': 3,
    'type': 'notification',
    'event': 'alert',
    'ts': '2026-12-04T21:24:03.055000Z',
    'lines': [
      {'text': 'e', 'match': False, 'spans': []},
      {'text': 'hit', 'match': True, 'spans': [(0, 3)]},
    ],
  }


@pytest.mark.parametrize('extra_match', [False, True])
def test_matching_line_cap_ends_context_before_the_next_matching_line(extra_match: bool) -> None:
  suffix = ['51 hit', 'not returned'] if extra_match else ['all done']
  text = '\n'.join(['hit'] * 49 + ['gap one', 'gap two', 'gap three', '50 hit', 'tail', *suffix])
  first, last = _match(text, 'hit', after=2)
  assert 'truncated' not in first
  assert sum(line['match'] for line in first['lines'] + last['lines']) == 50
  if extra_match:
    assert last.get('truncated') is True
    assert [line['text'] for line in last['lines']] == ['50 hit', 'tail']
  else:
    assert 'truncated' not in last
    assert [line['text'] for line in last['lines']] == ['50 hit', 'tail', 'all done']


def test_matching_line_cap_counts_all_lines_of_a_single_match() -> None:
  (hit,) = _match('\n'.join(['a'] * 70), r'(a\n){60}a', after=5)
  assert hit.get('truncated') is True
  assert hit['lines'] == [{'text': 'a', 'match': True, 'spans': [(0, 1)]}] * 50


def test_windows_clip_a_long_first_match_and_drop_spans_outside_the_window() -> None:
  context = 'c' * 450
  text = 'é' * 230 + 'a' * 450 + 'b'
  (hit,) = _match(context + '\n' + text, 'a+|b', before=1)
  assert hit['lines'] == [
    {
      'text': 'c' * 400 + '…',
      'match': False,
      'spans': [],
      'clipped_start': False,
      'clipped_end': True,
    },
    {
      'text': '…' + 'é' * 200 + 'a' * 200 + '…',
      'match': True,
      'spans': [(201, 401)],
      'clipped_start': True,
      'clipped_end': True,
    },
  ]


def test_window_near_end_keeps_the_final_zero_width_match() -> None:
  (hit,) = _match('x' * 430 + 'a', 'a|$')
  assert hit['lines'] == [
    {
      'text': '…' + 'x' * 200 + 'a',
      'match': True,
      'spans': [(201, 202), (202, 202)],
      'clipped_start': True,
      'clipped_end': False,
    },
  ]


@pytest.mark.parametrize(('before', 'after'), [(-1, 0), (0, 21), (21, 0)])
def test_context_bounds(before: int, after: int) -> None:
  with pytest.raises(InvalidRequest, match='context must be'):
    _match('text', 'text', before=before, after=after)


def test_entry_deadline_includes_rendering_context(monkeypatch) -> None:
  now = 0.0
  render = search_text._LineWindow.render

  def render_with_expiring_context(window: search_text._LineWindow, text: str, matched: bool):
    nonlocal now
    line = render(window, text, matched)
    if not matched:
      now += search_text._MATCH_TIMEOUT_SECONDS
    return line

  monkeypatch.setattr(search_text, 'monotonic', lambda: now)
  monkeypatch.setattr(search_text._LineWindow, 'render', render_with_expiring_context)
  with pytest.raises(EntryMatchTimeout, match='trail:4 position 2'):
    _match('hit\ncontext', 'hit', after=1)


@contextmanager
def _without_periodic_thread_switches() -> Iterator[None]:
  interval = getswitchinterval()
  setswitchinterval(10)
  try:
    yield
  finally:
    setswitchinterval(interval)


def test_slow_pattern_times_out_and_releases_the_interpreter_lock(monkeypatch) -> None:
  matching_started = Event()
  ran_during_match = Event()
  matching_lines = search_text._matching_lines

  def observe_match() -> None:
    assert matching_started.wait(10)
    ran_during_match.set()

  def observe_iterator(text: str, matches: Iterable[regex.Match[str]], deadline: float):
    def observed() -> Iterator[regex.Match[str]]:
      with _without_periodic_thread_switches():
        matching_started.set()
        try:
          yield from matches
        except TimeoutError:
          assert ran_during_match.is_set()
          raise

    return matching_lines(text, observed(), deadline)

  monkeypatch.setattr(search_text, '_matching_lines', observe_iterator)
  with ThreadPoolExecutor(max_workers=1) as executor:
    observer = executor.submit(observe_match)
    started = monotonic()
    with pytest.raises(EntryMatchTimeout, match='trail:4 position 2'):
      _match('a' * 500 + '!', '(a|aa)+$')
    assert monotonic() - started < 4
    observer.result()
