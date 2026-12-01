"""Convert and verify the three legacy row shapes."""

import json
from dataclasses import dataclass
from typing import Literal

from bro.llm import wires
from bro.trails.legacy.model import payload_sha256
from bro.trails.model import InvalidRequest, canonical_json_bytes, is_sha256
from bro.trails.projectors import parse_record

RowShape = Literal['claude', 'line', 'spread']
_ROW_FIELDS = frozenset(
  {'trail_id', 'step_id', 'format', 'payload_sha256', 'ts', 'usage', 'kind', 'body'}
)
_STEP_FIELDS = frozenset(
  {
    'kind',
    'body',
    'turn_index',
    'call_index',
    'wire',
    'response_id',
    'tools_sha256',
    'tool_name',
    'call_id',
    'is_error',
    'job_ids',
  }
)
_TOKEN_PATHS = {
  'tokens_in': ('input_tokens',),
  'tokens_out': ('output_tokens',),
  'tokens_reasoning': ('output_tokens_details', 'reasoning_tokens'),
  'tokens_cached': ('input_tokens_details', 'cached_tokens'),
}


@dataclass(frozen=True)
class ConvertedRow:
  shape: RowShape
  record: str
  legacy_digest_matches: bool
  byte_matches: bool
  tool_digest: str | None = None
  filled_wire: bool = False
  filled_session_at: bool = False
  token_differences: tuple[str, ...] = ()
  release: str | None = None


def _extra_fields(row: dict, allowed: frozenset[str]) -> None:
  if extra := row.keys() - allowed:
    raise InvalidRequest(f'unknown row fields: {sorted(extra)}')


def _text(value: object, name: str) -> str:
  if not isinstance(value, str):
    raise InvalidRequest(f'{name} must be text')
  return value


def _member_ends(line: str, target: str) -> int:
  decoder = json.JSONDecoder()
  offset = 0
  while line[offset] in ' \t\r\n':
    offset += 1
  while line[offset] != '}':
    offset += 1
    while line[offset] in ' \t\r\n':
      offset += 1
    key, offset = decoder.raw_decode(line, offset)
    while line[offset] in ' \t\r\n:':
      offset += 1
    _, offset = decoder.raw_decode(line, offset)
    if key == target:
      return offset
    while line[offset] in ' \t\r\n':
      offset += 1
  raise InvalidRequest(f'system prompt has no {target}')


def _insert_session_at(line: str, body: str) -> str:
  offset = _member_ends(line, 'turn_index')
  return f'{line[:offset]},"session_at":{len(body)}{line[offset:]}'


def _without_session_at(line: str) -> str:
  start = _member_ends(line, 'turn_index')
  end = _member_ends(line, 'session_at')
  return line[:start] + line[end:]


def _raw_token_count(usage: object, path: tuple[str, ...]) -> object:
  value = usage
  for field in path[:-1]:
    if value is not None:
      if not isinstance(value, dict):
        return None
      value = value.get(field)
  if value is None:
    return 0
  return value.get(path[-1], 0) if isinstance(value, dict) else None


def _tokens_that_differ(row: dict) -> tuple[str, ...]:
  body = row['body']
  response = body.get('response') if isinstance(body, dict) else None
  usage = response.get('usage') if isinstance(response, dict) else None
  return tuple(
    field
    for field, path in _TOKEN_PATHS.items()
    if field in row and row[field] != _raw_token_count(usage, path)
  )


def _initial_prompt(line: dict) -> str:
  if type(line.get('turn_index')) is not int or line['turn_index'] != 0:
    raise InvalidRequest('initial system prompt requires turn_index 0')
  body = _text(line.get('body'), 'system prompt body')
  if 'session_at' in line and (
    type(line['session_at']) is not int or not 0 <= line['session_at'] <= len(body)
  ):
    raise InvalidRequest('system prompt session_at must be an integer within its body')
  return body


def _require_call_decoder(line: dict, *, filled_wire: bool) -> None:
  wire = line.get('wire')
  if not isinstance(wire, str) or not wire:
    raise InvalidRequest('llm_call wire must be non-empty text')
  wires.registry.get(wire)
  if filled_wire and wires.registry.legacy_name() != wire:
    raise InvalidRequest(f'{wire} decoder must claim untagged llm_call records')


def convert_row(row: dict, harness: str) -> ConvertedRow:
  missing = {'body', 'kind', 'ts'} - row.keys()
  if missing:
    raise InvalidRequest(f'missing row fields: {sorted(missing)}')
  digest = row.get('payload_sha256')
  if 'usage' in row and not isinstance(row['usage'], dict):
    raise InvalidRequest('row usage must be an object')
  body = row['body']
  if harness == 'claude':
    _extra_fields(row, _ROW_FIELDS | {'uuid', 'message_id', 'isMeta', 'isSidechain'})
    record = _text(body, 'claude body')
    line = parse_record(record)
    if (
      line is not None
      and line.get('type') == 'assistant'
      and (isinstance(line.get('message'), dict) and line.get('isApiErrorMessage') is not True)
    ):
      wires.registry.get('messages')
    release = line.get('version') if line is not None else None
    return ConvertedRow(
      'claude',
      record,
      payload_sha256(body) == digest,
      record == body,
      release=release if isinstance(release, str) and release not in ('', 'unknown') else None,
    )

  if 'run_log' in row:
    _extra_fields(row, _ROW_FIELDS | {'run_log', 'tools_sha256'})
    if type(row['run_log']) is not int or row['run_log'] != 1:
      raise InvalidRequest('unsupported native row run_log format')
    record = _text(body, 'native line body')
    line = parse_record(record)
    if line is None:
      raise InvalidRequest('native line body must be a json object')
    fill = False
    if row['step_id'] == 0 and line.get('kind') == 'system_prompt':
      prompt = _initial_prompt(line)
      if 'session_at' not in line:
        fill = True
        record = _insert_session_at(record, prompt)
    byte_matches = (_without_session_at(record) if fill else record) == body
    if row.get('tools_sha256') != line.get('tools_sha256'):
      raise InvalidRequest('row and record tool digests differ')
    matches = payload_sha256({'run_log': row['run_log'], 'body': body}) == digest
    shape: RowShape = 'line'
    filled_wire = False
    token_differences = ()
  else:
    _extra_fields(row, _ROW_FIELDS | _STEP_FIELDS | _TOKEN_PATHS.keys())
    payload = {key: row[key] for key in _STEP_FIELDS | _TOKEN_PATHS.keys() if key in row}
    # The store kept one timestamp whether the writer supplied it or not.
    matches = (
      payload_sha256(payload) == digest or payload_sha256({**payload, 'ts': row['ts']}) == digest
    )
    line = {key: row[key] for key in _STEP_FIELDS if key in row}
    line['at'] = _text(row['ts'], 'row timestamp')
    filled_wire = line['kind'] == 'llm_call' and line.get('wire') is None
    if filled_wire:
      line['wire'] = 'responses'
    fill = row['step_id'] == 0 and line['kind'] == 'system_prompt'
    if fill:
      line['session_at'] = len(_initial_prompt(line))
    record = canonical_json_bytes(line).decode('utf-8')
    shape = 'spread'
    byte_matches = True
    token_differences = _tokens_that_differ(row)

  if line.get('kind') == 'llm_call':
    _require_call_decoder(line, filled_wire=filled_wire)
  tools = row.get('tools_sha256')
  if (line.get('kind') == 'llm_call' or 'tools_sha256' in row) and not is_sha256(tools):
    raise InvalidRequest('row tools_sha256 must be a digest')
  release = line.get('version')
  return ConvertedRow(
    shape,
    record,
    legacy_digest_matches=matches,
    byte_matches=byte_matches,
    tool_digest=tools,
    filled_wire=filled_wire,
    filled_session_at=fill,
    token_differences=token_differences,
    release=release if isinstance(release, str) and release not in ('', 'unknown') else None,
  )
