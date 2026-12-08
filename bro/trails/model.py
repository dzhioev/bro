"""Documents and validation for the trail record scheme."""

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard, cast, get_args

from bro.base.lulid import is_lulid

SCHEMA = 1
_TIMESTAMP_FORMAT = '%Y-%m-%dT%H:%M:%S.%fZ'
_UNREPORTED_AFTER = timedelta(hours=1)


class InvalidRequest(ValueError):
  pass


class PermissionDenied(Exception):
  pass


class TrailNotFound(Exception):
  def __init__(self, trail_id: str):
    super().__init__(f'trail not found: {trail_id}')
    self.trail_id = trail_id


class ToolNotFound(Exception):
  def __init__(self, digest: str):
    super().__init__(f'tool list not found: {digest}')
    self.digest = digest


class AppendConflict(Exception):
  def __init__(self, expected: int, extent: int):
    super().__init__(f'append offset {expected} does not match trail extent {extent}')
    self.expected = expected
    self.extent = extent


class TrailCollision(Exception):
  def __init__(self, trail_id: str):
    super().__init__(f'trail {trail_id} already holds a different trail')
    self.trail_id = trail_id


class TrailHasForks(Exception):
  def __init__(self, trail_id: str, forks: list[str]):
    super().__init__(f'trail {trail_id} has forks: {", ".join(forks)}')
    self.trail_id = trail_id
    self.forks = forks


class NoProjector(Exception):
  def __init__(self, format: str, version: int):
    super().__init__(f'no projector for {format} record version {version}')
    self.format = format
    self.version = version


class TransientUnavailable(Exception):
  pass


class Record(TypedDict):
  format: str
  version: int
  id: str


EdgeKind = Literal['resume', 'trail', 'branch']


class Edge(TypedDict):
  trail_id: str
  step: int
  kind: EdgeKind


class TrailPointer(TypedDict):
  trail_id: str


class CallPointer(TrailPointer):
  step: int
  call_id: str


class Run(TypedDict):
  harness: str
  interactive: bool
  surface: str
  version: NotRequired[str]
  bro: NotRequired[str]
  hold: NotRequired[str]
  recipe: NotRequired[dict[str, Any]]
  harness_version: NotRequired[str]
  launch: NotRequired[str]
  location: NotRequired[dict[str, Any]]
  git: NotRequired[dict[str, Any]]
  launch_context: NotRequired[list[dict[str, Any]]]
  summoner_session: NotRequired[str]


class Declared(TypedDict):
  record: Record
  run: Run
  forked_from: NotRequired[Edge]
  summoned_by: NotRequired[TrailPointer | CallPointer]


class StartRequest(Declared):
  id: str


EndReason = Literal['ok', 'raised', 'error']


class End(TypedDict):
  at: str
  reason: EndReason
  detail: NotRequired[str]


class InferredEnd(TypedDict):
  at: str
  inference: Literal['unreported']


class ImportMark(TypedDict):
  extent: int
  end: End | None
  tools: list[str]


class TrailFields(StartRequest):
  schema: int
  started_at: str
  last_alive_at: str
  extent: int
  tools: list[str]
  importing: NotRequired[ImportMark]


class StoredHeader(TrailFields):
  end: End | None


class Fold(TypedDict):
  usage: dict[str, dict]
  kinds: dict[str, int]
  turns: int
  subject: NotRequired[str]
  state: NotRequired[Any]


class Stamp(TypedDict):
  by: str
  through: int


class FoldIndex(Fold, Stamp):
  pass


class BuildFailure(TypedDict):
  step: int
  error: str
  missing_wire: NotRequired[str]


class BuildStamp(Stamp):
  build: str
  failed: NotRequired[BuildFailure]


class Index(Fold, BuildStamp):
  pass


class Header(TrailFields):
  end: End | InferredEnd | None
  index: Index | None
  search: BuildStamp | None


class StoredRow(TypedDict):
  trail_id: str
  step: int
  sha256: str
  record: str


class CreditedCall(TypedDict):
  model: str
  usage: dict[str, Any]
  service_tier: NotRequired[str]


class RowEntry(TypedDict):
  ts: str | None
  kind: str | None
  call: NotRequired[CreditedCall]


class Row(StoredRow):
  index: RowEntry | None


def is_trail_id(value: object) -> bool:
  return isinstance(value, str) and re.fullmatch(r'[0-9A-Za-z-]{1,64}', value) is not None


def is_record_format(value: object) -> bool:
  return isinstance(value, str) and re.fullmatch(r'[a-z][a-z0-9-]*', value) is not None


def is_sha256(value: object) -> TypeGuard[str]:
  return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def json_bytes(value: Any, *, sort_keys: bool = False) -> bytes:
  return json.dumps(
    value, ensure_ascii=False, sort_keys=sort_keys, separators=(',', ':'), allow_nan=False
  ).encode('utf-8')


def canonical_json_bytes(value: Any) -> bytes:
  return json_bytes(value, sort_keys=True)


def record_sha256(record: str) -> str:
  _require(isinstance(record, str), 'record must be text')
  try:
    encoded = record.encode('utf-8')
  except UnicodeEncodeError as error:
    raise InvalidRequest('record must encode as utf-8') from error
  return hashlib.sha256(encoded).hexdigest()


def canonical_tools_sha256(tools: list) -> str:
  """Digest a tool list as encoded by the canonical JSON serializer."""
  return hashlib.sha256(canonical_json_bytes(tools)).hexdigest()


def tools_sha256(tools: list) -> str:
  """Validate and digest a tool list received as JSON values."""
  _require(isinstance(tools, list), 'tool list must be an array')
  return hashlib.sha256(request_json_bytes(tools, 'tool list', sort_keys=True)).hexdigest()


class TrailDigest:
  def __init__(self) -> None:
    self._digest = hashlib.sha256()

  def update(self, record_digest: str) -> None:
    _require(is_sha256(record_digest), 'record digest must be a lowercase sha256')
    self._digest.update(bytes.fromhex(record_digest))

  def hexdigest(self) -> str:
    return self._digest.hexdigest()


def trail_sha256(digests: Iterable[str]) -> str:
  digest = TrailDigest()
  for record_digest in digests:
    digest.update(record_digest)
  return digest.hexdigest()


def timestamp(moment: datetime) -> str:
  if moment.utcoffset() is None:
    raise ValueError('timestamp requires a timezone-aware datetime')
  return moment.astimezone(UTC).isoformat(timespec='microseconds').removesuffix('+00:00') + 'Z'


def declared_members(header: StoredHeader | StartRequest) -> Declared:
  return cast(Declared, {key: header[key] for key in Declared.__annotations__ if key in header})


def validate_start(value: object) -> StartRequest:
  request = _object(value, 'start', StartRequest.__required_keys__, StartRequest.__optional_keys__)
  _require(is_lulid(request['id']), 'start id must be a lulid')
  _validate_declared(request, starting=True)
  return cast(StartRequest, request)


def validate_end_outcome(reason: object, detail: object) -> None:
  _require(isinstance(reason, str) and reason in get_args(EndReason), 'invalid end reason')
  _require(detail is None or isinstance(detail, str), 'end detail must be text or null')
  if reason != 'ok':
    _require(bool(detail), 'end detail must be non-empty text')


def make_end(at: str, reason: object, detail: object = None) -> End:
  fields = {'at': at, 'reason': reason}
  if detail is not None:
    fields['detail'] = detail
  return _validate_end(fields)


def validate_stored_header(value: object) -> StoredHeader:
  header = _header(value, StoredHeader.__required_keys__, StoredHeader.__optional_keys__)
  _validate_header_fields(header)
  if header['end'] is not None:
    _validate_end(header['end'])
  return cast(StoredHeader, header)


def validate_exported_header(value: object) -> StoredHeader:
  header = validate_stored_header(value)
  _require('importing' not in header, 'exported header must not carry an import mark')
  return header


def validate_header(value: object) -> Header:
  header = _header(value, Header.__required_keys__, Header.__optional_keys__)
  _validate_header_fields(header)
  end = header['end']
  if isinstance(end, dict) and 'inference' in end:
    _object(end, 'inferred end', InferredEnd.__required_keys__, frozenset())
    _require(end['inference'] == 'unreported', 'invalid end inference')
    _require(end['at'] == header['last_alive_at'], 'inferred end must match last_alive_at')
  elif end is not None:
    _validate_end(end)
  if header['index'] is not None:
    validate_index(header['index'], extent=header['extent'], format=header['record']['format'])
  if header['search'] is not None:
    validate_search_stamp(
      header['search'], extent=header['extent'], format=header['record']['format']
    )
  return cast(Header, header)


def serve_header(
  header: StoredHeader, index: Index | None, search: BuildStamp | None = None, *, now: datetime
) -> Header:
  end: End | InferredEnd | None = header['end']
  if end is None:
    last_alive = _parse_timestamp(header['last_alive_at'], 'last_alive_at')
    if now - last_alive >= _UNREPORTED_AFTER:
      end = InferredEnd(at=header['last_alive_at'], inference='unreported')
  return {**header, 'end': end, 'index': index, 'search': search}


def validate_stored_row(value: object, *, verify_digest: bool = True) -> StoredRow:
  row = _object(value, 'row', StoredRow.__required_keys__, frozenset())
  _validate_row_fields(row, verify_digest=verify_digest)
  return cast(StoredRow, row)


def validate_row(value: object) -> Row:
  row = _object(value, 'row', Row.__required_keys__, frozenset())
  _validate_row_fields(row)
  if row['index'] is not None:
    validate_row_entry(row['index'])
  return cast(Row, row)


def validate_row_entry(value: object) -> RowEntry:
  entry = _object(value, 'row index', RowEntry.__required_keys__)
  for key in RowEntry.__required_keys__:
    _require(
      entry[key] is None or isinstance(entry[key], str), f'row index {key} must be text or null'
    )
  if 'call' in entry:
    call = _object(entry['call'], 'credited call', CreditedCall.__required_keys__)
    _require(_nonempty(call['model']), 'credited call model must be non-empty text')
    _require(isinstance(call['usage'], dict), 'credited call usage must be an object')
    if 'service_tier' in call:
      _require(isinstance(call['service_tier'], str), 'credited call service_tier must be text')
  return cast(RowEntry, entry)


def _require(condition: bool, message: str) -> None:
  if not condition:
    raise InvalidRequest(message)


def _object(
  value: object, name: str, required: frozenset[str], optional: frozenset[str] | None = None
) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise InvalidRequest(f'{name} must be an object')
  missing = required - value.keys()
  _require(not missing, f'{name} missing fields: {sorted(missing)}')
  if optional is not None:
    unknown = value.keys() - required - optional
    _require(not unknown, f'{name} has unknown fields: {sorted(map(str, unknown))}')
  return value


def _nonempty(value: object) -> bool:
  return isinstance(value, str) and bool(value)


def _ordinal(value: object) -> bool:
  return type(value) is int and value >= 0


def request_json_bytes(value: Any, name: str, *, sort_keys: bool = False) -> bytes:
  try:
    _validate_json_value(value)
    return json_bytes(value, sort_keys=sort_keys)
  except (TypeError, ValueError, RecursionError) as error:
    raise InvalidRequest(f'{name} must be utf-8 json') from error


def _validate_json_value(value: Any) -> None:
  if isinstance(value, dict):
    for key, member in value.items():
      if not isinstance(key, str):
        raise TypeError('json object keys must be text')
      _validate_json_value(member)
  elif isinstance(value, list):
    for member in value:
      _validate_json_value(member)
  elif value is not None and not isinstance(value, (str, int, float)):
    raise TypeError('not a json value')


def validate_summon_pointer(value: object) -> TrailPointer | CallPointer:
  pointer = _object(
    value,
    'summoned_by',
    TrailPointer.__required_keys__,
    CallPointer.__required_keys__ - TrailPointer.__required_keys__,
  )
  _require(is_trail_id(pointer['trail_id']), 'invalid summoned_by trail id')
  if 'step' in pointer or 'call_id' in pointer:
    _require(_ordinal(pointer.get('step')), 'summoned_by requires a non-negative step')
    _require(_nonempty(pointer.get('call_id')), 'summoned_by requires a non-empty call_id')
  return cast(TrailPointer | CallPointer, pointer)


def _validate_declared(document: dict, *, starting: bool) -> None:
  record = _object(document['record'], 'record declaration', Record.__required_keys__, frozenset())
  _require(is_record_format(record['format']), 'invalid record format')
  _require(_ordinal(record['version']), 'record version must be a non-negative integer')
  _require(_nonempty(record['id']), 'record id must be non-empty text')
  if 'forked_from' in document:
    edge = _object(document['forked_from'], 'forked_from', Edge.__required_keys__, frozenset())
    _require(is_trail_id(edge['trail_id']), 'invalid forked_from trail id')
    _require(_ordinal(edge['step']), 'forked_from step must be a non-negative integer')
    _require(edge['kind'] in get_args(EdgeKind), 'invalid forked_from kind')
  if 'summoned_by' in document:
    validate_summon_pointer(document['summoned_by'])
  _validate_run(document['run'], starting=starting)
  request_json_bytes(
    {key: document[key] for key in Declared.__annotations__ if key in document}, 'declared members'
  )


def _validate_run(value: object, *, starting: bool) -> None:
  required = Run.__required_keys__
  if starting:
    required |= {'version', 'bro', 'hold', 'recipe'}
  run = _object(value, 'run', required)
  for key in (
    'harness',
    'surface',
    'version',
    'bro',
    'hold',
    'harness_version',
    'summoner_session',
  ):
    if key in run:
      _require(_nonempty(run[key]), f'run.{key} must be non-empty text')
  _require(isinstance(run['interactive'], bool), 'run.interactive must be boolean')
  for key in ('recipe', 'location', 'git'):
    if key in run:
      _require(isinstance(run[key], dict), f'run.{key} must be an object')
  if 'launch' in run:
    _require(isinstance(run['launch'], str), 'run.launch must be text')
  if 'launch_context' in run:
    _require(not starting, 'run.launch_context is only for earlier trails')
    context = run['launch_context']
    if not isinstance(context, list):
      raise InvalidRequest('run.launch_context must be an array')
    for item in context:
      record = _object(item, 'launch context record', frozenset({'kind', 'subtype', 'title'}))
      _require(
        'content' in record or 'fields' in record,
        'launch context record requires content or fields',
      )


def _parse_timestamp(value: object, name: str) -> datetime:
  if (
    not isinstance(value, str)
    or re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z', value, re.ASCII) is None
  ):
    raise InvalidRequest(f'{name} must be a utc timestamp with microseconds')
  try:
    return datetime.strptime(value, _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
  except ValueError as error:
    raise InvalidRequest(f'invalid {name} timestamp') from error


def _validate_end(value: object) -> End:
  end = _object(value, 'end', End.__required_keys__, End.__optional_keys__)
  _parse_timestamp(end['at'], 'end.at')
  detail = end.get('detail')
  validate_end_outcome(end['reason'], detail)
  if 'detail' in end:
    if end['reason'] == 'ok':
      _require(_nonempty(detail), 'end detail must be non-empty text')
    request_json_bytes(detail, 'end detail')
  return cast(End, end)


def _header(value: object, required: frozenset[str], optional: frozenset[str]) -> dict:
  header = _object(value, 'header', frozenset({'schema'}))
  schema = header['schema']
  _require(
    type(schema) is int and schema == SCHEMA,
    f'unsupported trail schema {schema!r}; supported schema: {SCHEMA}',
  )
  return _object(header, 'header', required, optional)


def _validate_header_fields(header: dict) -> None:
  _require(is_trail_id(header['id']), 'invalid trail id')
  _validate_declared(header, starting=False)
  for key in ('started_at', 'last_alive_at'):
    _parse_timestamp(header[key], key)
  _validate_extent_tools(header)
  if 'importing' in header:
    mark = _object(header['importing'], 'import mark', ImportMark.__required_keys__, frozenset())
    _validate_extent_tools(mark)
    if mark['end'] is not None:
      _validate_end(mark['end'])


def _validate_extent_tools(value: dict) -> None:
  _require(_ordinal(value['extent']), 'extent must be a non-negative integer')
  tools = value['tools']
  _require(
    isinstance(tools, list) and all(is_sha256(tool) for tool in tools),
    'tools must be an array of lowercase sha256 digests',
  )
  _require(len(tools) == len(set(tools)), 'tools must not contain duplicate digests')


def _validate_stamp(stamp: dict, *, extent: int) -> None:
  _require(_ordinal(stamp['through']), 'stamp through must be a non-negative integer')
  _require(stamp['through'] <= extent, 'stamp through exceeds trail extent')


def _validate_build(stamp: dict, *, extent: int) -> None:
  _require(_nonempty(stamp['build']), 'build identifier must be non-empty text')
  if 'failed' in stamp:
    failed = _object(
      stamp['failed'],
      'build failure',
      BuildFailure.__required_keys__,
      BuildFailure.__optional_keys__,
    )
    _require(
      _ordinal(failed['step']) and stamp['through'] <= failed['step'] < extent,
      'failure step outside unbuilt extent',
    )
    _require(_nonempty(failed['error']), 'build error must be non-empty text')
    if 'missing_wire' in failed:
      _require(isinstance(failed['missing_wire'], str), 'missing wire must be text')


def search_revisions(by: object, format: str) -> tuple[int, int]:
  if not isinstance(by, str):
    raise InvalidRequest('invalid search stamp')
  match = re.fullmatch(rf'{re.escape(format)}@([1-9][0-9]*)/text@([1-9][0-9]*)', by)
  if match is None:
    raise InvalidRequest('invalid search stamp')
  return int(match[1]), int(match[2])


def validate_search_stamp(value: object, *, extent: int, format: str) -> BuildStamp:
  stamp = _object(value, 'search stamp', BuildStamp.__required_keys__, BuildStamp.__optional_keys__)
  search_revisions(stamp['by'], format)
  _validate_stamp(stamp, extent=extent)
  _validate_build(stamp, extent=extent)
  return cast(BuildStamp, stamp)


def validate_index(value: object, *, extent: int, format: str) -> Index:
  index = _object(value, 'index', Index.__required_keys__, Index.__optional_keys__)
  _validate_fold_index(index, extent=extent, format=format)
  _validate_build(index, extent=extent)
  return cast(Index, index)


def validate_fold_index(value: object, *, extent: int, format: str) -> FoldIndex:
  index = _object(value, 'fold index', FoldIndex.__required_keys__, FoldIndex.__optional_keys__)
  _validate_fold_index(index, extent=extent, format=format)
  return cast(FoldIndex, index)


def _validate_fold_index(index: dict, *, extent: int, format: str) -> None:
  by = index['by']
  _require(isinstance(by, str), 'invalid index projector stamp')
  projector_format, _, revision = by.partition('@')
  _require(re.fullmatch(r'[1-9][0-9]*', revision) is not None, 'invalid index projector revision')
  _require(projector_format == format, 'index projector format does not match record format')
  _validate_stamp(index, extent=extent)
  _require(_ordinal(index['turns']), 'index turns must be a non-negative integer')
  kinds = index['kinds']
  _require(
    isinstance(kinds, dict)
    and all(isinstance(key, str) and _ordinal(count) for key, count in kinds.items()),
    'index kinds must map names to non-negative integers',
  )
  usage = index['usage']
  _require(
    isinstance(usage, dict)
    and all(isinstance(key, str) and isinstance(counts, dict) for key, counts in usage.items()),
    'index usage must map models to objects',
  )
  if 'subject' in index:
    _require(_nonempty(index['subject']), 'index subject must be non-empty text')


def _validate_row_fields(row: dict, *, verify_digest: bool = True) -> None:
  _require(is_trail_id(row['trail_id']), 'invalid row trail id')
  _require(_ordinal(row['step']), 'step must be a non-negative integer')
  _require(is_sha256(row['sha256']), 'row digest must be a lowercase sha256')
  _require(isinstance(row['record'], str), 'record must be text')
  if verify_digest:
    _require(row['sha256'] == record_sha256(row['record']), 'row digest does not match record')
