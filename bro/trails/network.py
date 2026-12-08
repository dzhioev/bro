"""Synchronous network proxy for the trails store."""

import gzip
import http.client
import json
import threading
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlencode, urlsplit

from bro.base.retry import RetryPolicy, exponential_backoff, retry
from bro.trails import wire
from bro.trails.derivations import IndexReport
from bro.trails.importing import require_digest
from bro.trails.model import (
  Header,
  InvalidRequest,
  Row,
  StartRequest,
  StoredHeader,
  StoredRow,
  request_json_bytes,
  validate_exported_header,
)
from bro.trails.projectors import MessageType
from bro.trails.search import SearchPage, SearchQuery
from bro.trails.store import (
  ROW_PAGE_SIZE,
  Appended,
  Checked,
  ExportSnapshot,
  ImportSealed,
  ImportStarted,
  MessagePage,
  Reindexed,
  RowPage,
  Started,
  TrailExtent,
  TrailPage,
  TrailsStore,
  TransientUnavailable,
  message_types,
  require_ordinal,
  require_trail_id,
)
from bro.trails.transfer import exported_header
from bro.trails.transition_file import Completion, TransitionFile, TransitionState

_WRITE_RETRIES = (0.1, 0.5, 2.0)
_KEEPALIVE_RETRIES = (0.5,)
_READ_RETRIES = (0.0,)
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException, EOFError, zlib.error)


class HTTPStatusError(Exception):
  def __init__(self, status: int, body: bytes, *, method: str, path: str):
    super().__init__(f'{method} {path} -> HTTP {status}: {body.decode(errors="replace")}')
    self.status = status
    self.body = body


class NetworkStore(TrailsStore):
  def __init__(self, base_url: str, token: str, *, timeout: float = 30.0):
    parsed = urlsplit(base_url)
    if (
      parsed.hostname is None
      or parsed.username is not None
      or parsed.query
      or parsed.fragment
      or not (
        parsed.scheme == 'https'
        or parsed.scheme == 'http'
        and parsed.hostname in wire.LOOPBACK_HOSTS
      )
    ):
      raise InvalidRequest('trails service base_url requires https or loopback http')
    self._prefix = parsed.path.rstrip('/') + '/v2'
    self._connection_type = (
      http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    )
    self._host = parsed.hostname
    self._port = parsed.port
    self._token = token
    self._timeout = timeout
    self._idle: list[http.client.HTTPConnection] = []
    self._closed = False
    self._lock = threading.Lock()

  def start_trail(self, request: StartRequest) -> Started:
    return self._request('POST', '/trails', request, retries=_WRITE_RETRIES)

  def append_records(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
  ) -> Appended:
    return self._append(_trail_path(trail_id) + '/rows', offset, records, tools)

  def end_trail(self, trail_id: str, reason: str, detail: str | None = None) -> None:
    body = {'reason': reason}
    if detail is not None:
      body['detail'] = detail
    self._request('POST', _trail_path(trail_id) + '/end', body, retries=_WRITE_RETRIES)

  def keepalive(self, trail_id: str) -> None:
    self._request('POST', _trail_path(trail_id) + '/keepalive', retries=_KEEPALIVE_RETRIES)

  def get_trail(self, trail_id: str) -> Header:
    return self._request('GET', _trail_path(trail_id))

  def list_trails(
    self,
    *,
    harness: str | None = None,
    bro: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    forked_from: str | None = None,
    start: str | None = None,
    end: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
  ) -> TrailPage:
    payload = dict(
      _query(
        harness=harness,
        bro=bro,
        provider=provider,
        model=model,
        forked_from=forked_from,
        start=start,
        end=end,
        cursor=cursor,
        limit=limit,
      )
    )
    return self._request('POST', '/list', payload, retries=_READ_RETRIES)

  def search(
    self, query: SearchQuery, cursor: str | None = None, limit: int | None = None
  ) -> SearchPage:
    page: SearchPage = self._request(
      'POST',
      '/search',
      {'query': query, **dict(_query(cursor=cursor, limit=limit))},
      retry_policy=RetryPolicy(
        retryable=_search_refused, delay=exponential_backoff(0.1, 2.0), window=30
      ),
    )
    for hit in page['hits']:
      for line in hit['lines']:
        line['spans'] = [(start, end) for start, end in line['spans']]
    return page

  def get_rows(
    self, trail_id: str, *, after: int | None = None, limit: int | None = None
  ) -> RowPage:
    return self._request(
      'GET', _trail_path(trail_id) + '/rows', query=_query(after=after, limit=limit)
    )

  def get_row(self, trail_id: str, step: int) -> Row:
    require_ordinal(step, 'step')
    return self._request('GET', _trail_path(trail_id) + f'/rows/{step}')

  def get_messages(
    self,
    trail_id: str,
    *,
    types: Iterable[MessageType] | None = None,
    after: int | None = None,
    limit: int | None = None,
  ) -> MessagePage:
    selected = message_types(types)
    query = _query(after=after, limit=limit)
    if selected:
      query.extend(('type', kind) for kind in sorted(selected))
    page: MessagePage = self._request('GET', _trail_path(trail_id) + '/messages', query=query)
    if selected is not None and not selected:
      return {**page, 'messages': []}
    return page

  def get_tool(self, digest: str) -> list:
    require_digest(digest)
    return self._request('GET', f'/tools/{digest}')

  def begin_import(self, header: StoredHeader, *, replace: bool = False) -> ImportStarted:
    header = validate_exported_header(header)
    payload: dict[str, object] = {'header': header}
    if replace:
      payload['replace'] = True
    return self._long(
      'POST',
      _trail_path(header['id'], admin=True) + '/import',
      payload,
      retries=() if replace else _WRITE_RETRIES,
    )

  def import_rows(
    self, trail_id: str, offset: int, records: list[str], *, tools: dict[str, list] | None = None
  ) -> Appended:
    return self._append(_trail_path(trail_id, admin=True) + '/import/rows', offset, records, tools)

  def _append(
    self, path: str, offset: int, records: list[str], tools: dict[str, list] | None
  ) -> Appended:
    body: dict[str, Any] = {'offset': offset, 'records': records}
    if tools is not None:
      body['tools'] = tools
    return self._request('POST', path, body, retries=_WRITE_RETRIES)

  def seal_import(self, trail_id: str, digest: str) -> ImportSealed:
    return self._long(
      'POST',
      _trail_path(trail_id, admin=True) + '/import/seal',
      {'digest': digest},
      retries=_WRITE_RETRIES,
    )

  def delete_trail(self, trail_id: str) -> TrailExtent:
    return self._long('DELETE', _trail_path(trail_id, admin=True))

  def index_report(self) -> IndexReport:
    return self._request('GET', '/index', retries=_READ_RETRIES)

  def reindex(self, trail_id: str) -> Reindexed:
    return self._long('POST', _trail_path(trail_id, admin=True) + '/rebuild')

  def check(self, trail_id: str | None = None) -> list[Checked]:
    return self._long('POST', '/admin/check', {} if trail_id is None else {'trail_id': trail_id})

  def transition(self) -> TransitionState:
    return self._long('GET', '/admin/transition')

  def freeze(self) -> TransitionState:
    return self._long('POST', '/admin/freeze', retries=_WRITE_RETRIES)

  def unfreeze(self) -> TransitionState:
    return self._long('POST', '/admin/unfreeze', retries=_WRITE_RETRIES)

  def cutover(self, document: TransitionFile) -> TransitionState:
    return self._long('POST', '/admin/cutover', document, retries=_WRITE_RETRIES)

  def undo_cutover(self) -> TransitionState:
    return self._long('POST', '/admin/cutover/undo', retries=_WRITE_RETRIES)

  def reset(self) -> TransitionState:
    return self._long('POST', '/admin/reset', retries=_WRITE_RETRIES)

  def complete(self) -> Completion:
    return self._long('POST', '/admin/complete', retries=_WRITE_RETRIES)

  @contextmanager
  def export_snapshot(self, trail_id: str) -> Iterator[ExportSnapshot]:
    """Read the header and its counted prefix via separate requests.

    A delete and re-import under the same id during export can mix lifetimes.
    """
    header = exported_header(self.get_trail(trail_id))
    yield header, self._export_rows(trail_id, header['extent'])

  def _export_rows(self, trail_id: str, extent: int) -> Iterator[StoredRow]:
    count = 0
    while count < extent:
      page = self.get_rows(
        trail_id, after=count - 1 if count else None, limit=min(ROW_PAGE_SIZE, extent - count)
      )
      if not page['rows']:
        raise InvalidRequest(f'source extent for {trail_id} is {extent}, found {count} rows')
      for row in page['rows']:
        yield StoredRow(
          trail_id=row['trail_id'], step=row['step'], sha256=row['sha256'], record=row['record']
        )
        count += 1

  def close(self) -> None:
    with self._lock:
      self._closed = True
      idle, self._idle = self._idle, []
    for connection in idle:
      connection.close()

  @contextmanager
  def _connection(self) -> Iterator[http.client.HTTPConnection]:
    with self._lock:
      if self._closed:
        raise RuntimeError('trails service connection pool is closed')
      connection = (
        self._idle.pop()
        if self._idle
        else self._connection_type(
          self._host,
          self._port,
          timeout=self._timeout,
        )
      )
    try:
      yield connection
    except BaseException:
      connection.close()
      raise
    else:
      with self._lock:
        if not self._closed:
          self._idle.append(connection)
          return
      connection.close()

  def _long(
    self, method: str, path: str, payload: object = None, *, retries: tuple[float, ...] = ()
  ) -> Any:
    return self._request(method, path, payload, retries=retries, long=True)

  def _request(
    self,
    method: str,
    path: str,
    payload: object = None,
    *,
    query: list[tuple[str, Any]] | None = None,
    retries: tuple[float, ...] = (),
    retry_policy: RetryPolicy | None = None,
    long: bool = False,
  ) -> Any:
    if method == 'GET':
      retries = _READ_RETRIES
    path = self._prefix + path
    if query:
      path += '?' + urlencode(query)
    headers = {'Authorization': f'Bearer {self._token}', 'Accept-Encoding': 'gzip'}
    body = None
    if payload is not None:
      headers['Content-Type'] = 'application/json'
      body = request_json_bytes(payload, 'request body')
      if len(body) > wire.GZIP_THRESHOLD:
        headers['Content-Encoding'] = 'gzip'
        body = gzip.compress(body)

    def exchange() -> Any:
      try:
        with self._connection() as connection:
          return _exchange(connection, method, path, headers, body, long=long)
      except _TRANSPORT_ERRORS as error:
        raise TransientUnavailable(str(error)) from error

    return retry(
      exchange,
      retry_policy
      or RetryPolicy(
        retryable=lambda error: isinstance(error, TransientUnavailable),
        delay=lambda error, attempt: retries[attempt],
        attempts=len(retries) + 1,
      ),
    )


def _search_refused(error: Exception) -> bool:
  cause = error.__cause__
  return (
    isinstance(error, TransientUnavailable)
    and isinstance(cause, HTTPStatusError)
    and cause.status == 503
  )


def _query(**selectors: Any) -> list[tuple[str, Any]]:
  return [(key, value) for key, value in selectors.items() if value is not None]


def _trail_path(trail_id: str, *, admin: bool = False) -> str:
  require_trail_id(trail_id)
  return f'{"/admin" if admin else ""}/trails/{trail_id}'


def _raise_response(status: int, raw: bytes, method: str, path: str) -> None:
  error = HTTPStatusError(status, raw, method=method, path=path)
  try:
    body = json.loads(raw)
  except (ValueError, UnicodeError):
    body = None
  mapped = wire.response_error(status, body, str(error))
  if mapped is not None:
    raise mapped from error
  raise error


def _exchange(
  connection: http.client.HTTPConnection,
  method: str,
  path: str,
  headers: dict[str, str],
  body: bytes | None,
  *,
  long: bool,
) -> Any:
  connection.request(method, path, body=body, headers=headers)
  with connection.getresponse() as response:
    raw = response.read()
    if response.getheader('Content-Encoding') == 'gzip':
      raw = gzip.decompress(raw)
    if not 200 <= response.status < 300:
      _raise_response(response.status, raw, method, path)
    if not long:
      return None if response.status == 204 else json.loads(raw)
    try:
      closing = json.loads(raw)
    except (ValueError, UnicodeError) as error:
      raise TransientUnavailable('long response ended without a closing object') from error
    if isinstance(closing, dict):
      if closing.keys() == {'result'}:
        return closing['result']
      if closing.keys() == {'error'}:
        match closing['error']:
          case {'status': int(status), 'body': dict(error_body)} if 400 <= status <= 599:
            _raise_response(status, json.dumps(error_body).encode(), method, path)
    raise TransientUnavailable('long response ended without a closing object')
