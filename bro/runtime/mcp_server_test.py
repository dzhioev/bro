import asyncio
import importlib.metadata
import json
from typing import Any, ClassVar, Optional

import pytest
from starlette.testclient import TestClient

from bro.base.args import CLIError
from bro.bro import BaseBro
from bro.datasources.searchable import Hit, SearchableDataSource
from bro.llm.mcp import FunctionTool, InProcessMCPServer, MCPServer, Tool
from bro.mcp import MCPServerSpec, ToolLayer, Toolset, describe, source
from bro.runtime import mcp_server
from bro.runtime.mcp_server import _resolve_servers, create_http_app

TOKEN = 'test-bearer-token'
_MCP_HEADERS = {
  'Authorization': f'Bearer {TOKEN}',
  'Accept': 'application/json, text/event-stream',
}


class _NoopSource(SearchableDataSource):
  name = 'noop'
  summary = 'no-op data source'

  async def search(self, query: str, limit: int = 5) -> list[Hit]:
    return []

  async def _fetch_content(self, id: str) -> str:
    return ''


def _ping() -> str:
  return 'pong'


describe(_ping, 'ping the noop server')


def _create_ping_server() -> MCPServer:
  return InProcessMCPServer('ping', [FunctionTool(_ping)])


_ping_toolset = Toolset('ping')
_ping_toolset.tool('ping the noop server')(_ping)


def _entry_point(
  name: str, value: str, group: str = mcp_server._TOOLSET_ENTRY_POINT_GROUP
) -> importlib.metadata.EntryPoint:
  return importlib.metadata.EntryPoint(name, value, group)


def _resolve_ping_target(value: str) -> list[MCPServer]:
  assert value == 'selected'
  return [_create_ping_server()]


class _ShimBro(BaseBro):
  name = 'shim-test'
  description = 'composes a ping server and a data source'
  tools: ClassVar = [
    source(_NoopSource()),
    ToolLayer(server_specs=(MCPServerSpec(namespace='ping', build=_create_ping_server),)),
  ]

  def __init__(self):
    super().__init__(system_prompt='test')


class _SecondSource(SearchableDataSource):
  name = 'second'
  summary = 'another no-op data source'

  async def search(self, query: str, limit: int = 5) -> list[Hit]:
    return []

  async def _fetch_content(self, id: str) -> str:
    return ''


class _TwoSourceBro(BaseBro):
  name = 'two-source'
  description = 'two searchable sources that both expose search/fetch'
  tools: ClassVar = [source(_NoopSource()), source(_SecondSource())]

  def __init__(self):
    super().__init__(system_prompt='test')


def _client(servers: list[MCPServer]) -> TestClient:
  return TestClient(create_http_app(servers, TOKEN), raise_server_exceptions=False)


def _rpc(client: TestClient, path: str, method: str, params=None, headers=None) -> dict:
  payload = {'jsonrpc': '2.0', 'id': 1, 'method': method}
  if params is not None:
    payload['params'] = params
  response = client.post(
    path, json=payload, headers=headers if headers is not None else _MCP_HEADERS
  )
  assert response.status_code == 200, response.text
  return response.json()


class TestResolveServers:
  def test_contributed_toolset_is_discovered(self, monkeypatch):
    monkeypatch.setattr(
      mcp_server,
      '_toolset_entry_points',
      lambda: (_entry_point('ping', 'bro.runtime.mcp_server_test:_ping_toolset'),),
    )
    servers = _resolve_servers('ping')
    assert len(servers) == 1
    assert servers[0].namespace == 'ping'

  def test_toolset_entry_points_use_the_expected_group(self, monkeypatch):
    calls = []

    def entry_points(**kwargs):
      calls.append(kwargs)
      return ()

    monkeypatch.setattr(importlib.metadata, 'entry_points', entry_points)
    assert mcp_server._toolset_entry_points() == ()
    assert calls == [{'group': 'bro.toolsets'}]

  def test_target_entry_points_use_the_expected_group(self, monkeypatch):
    calls = []

    def entry_points(**kwargs):
      calls.append(kwargs)
      return ()

    monkeypatch.setattr(importlib.metadata, 'entry_points', entry_points)
    assert mcp_server._target_entry_points() == ()
    assert calls == [{'group': 'bro.mcp.targets'}]

  def test_contributed_target_is_discovered(self, monkeypatch):
    entry = _entry_point(
      'fixture',
      'bro.runtime.mcp_server_test:_resolve_ping_target',
      mcp_server._TARGET_ENTRY_POINT_GROUP,
    )
    monkeypatch.setattr(mcp_server, '_target_entry_points', lambda: (entry,))

    [server] = _resolve_servers('fixture:selected')
    assert server.namespace == 'ping'

  def test_unknown_target_has_a_clear_error(self, monkeypatch):
    monkeypatch.setattr(mcp_server, '_target_entry_points', lambda: ())
    with pytest.raises(CLIError, match="unknown assembled target 'missing'"):
      _resolve_servers('missing:value')

  def test_absent_toolset_has_a_clear_error(self, monkeypatch):
    monkeypatch.setattr(mcp_server, '_toolset_entry_points', lambda: ())
    with pytest.raises(CLIError, match="unknown server 'tasks'; expected one of"):
      _resolve_servers('tasks')

  def test_contributed_brog(self, monkeypatch):
    # brog's state factory reads the self-contained config at build time
    from bro.base import credentials

    monkeypatch.setattr(
      credentials,
      'get_json',
      lambda name: {'backend': 'github', 'token': 't', 'repo': 'owner/repository'},
    )
    servers = _resolve_servers('brog')
    assert len(servers) == 1
    assert servers[0].namespace == 'brog'

  def test_unknown(self):
    with pytest.raises(CLIError, match='unknown server'):
      _resolve_servers('does-not-exist')


class TestHTTPBindBeforeResolve:
  def test_port_file_published_before_server_resolution(self, tmp_path, monkeypatch):
    port_file = tmp_path / 'port'

    def resolve(spec):
      # the bind + port-file publish must precede the heavy tool resolution
      assert port_file.exists()
      raise RuntimeError('resolution reached')

    monkeypatch.setattr(mcp_server, '_resolve_servers', resolve)
    with pytest.raises(RuntimeError, match='resolution reached'):
      mcp_server.main(
        [
          'mcp-server',
          'tasks',
          '--http',
          '--port',
          '0',
          '--port-file',
          str(port_file),
          '--bearer-token',
          't',
        ]
      )
    # --port 0 resolved to a real OS-assigned port
    assert 0 < int(port_file.read_text()) < 65536

  def test_http_bearer_token_can_come_from_environment(self, monkeypatch):
    captured: dict[str, str] = {}
    monkeypatch.setenv(mcp_server.BEARER_TOKEN_ENV, 'env-token')
    monkeypatch.setattr(mcp_server, '_resolve_servers', lambda spec: [])

    def capture_app(servers, token):
      captured['token'] = token
      raise RuntimeError('captured token')

    monkeypatch.setattr(mcp_server, 'create_http_app', capture_app)
    with pytest.raises(RuntimeError, match='captured token'):
      mcp_server.main(['mcp-server', 'tasks', '--http', '--port', '0'])
    assert captured['token'] == 'env-token'

  def test_http_requires_a_bearer_token_source(self, monkeypatch, capsys):
    monkeypatch.delenv(mcp_server.BEARER_TOKEN_ENV, raising=False)
    with pytest.raises(SystemExit):
      mcp_server.main(['mcp-server', 'tasks', '--http', '--port', '0'])
    assert 'requires --port and --bearer-token or' in capsys.readouterr().err

  def test_port_file_requires_http(self, capsys):
    with pytest.raises(SystemExit):
      mcp_server.main(['mcp-server', 'tasks', '--port-file', '/tmp/port'])
    assert 'only apply with --http' in capsys.readouterr().err


class TestHealth:
  def test_lists_namespaces_without_auth(self):
    with _client(_ShimBro()._live_mcp_servers('bro')) as client:
      response = client.get('/health')
      assert response.status_code == 200
      assert response.json() == {'status': 'ok', 'namespaces': ['noop-source', 'ping']}


class TestBearerAuth:
  def test_missing_token_rejected(self):
    with _client([_create_ping_server()]) as client:
      response = client.post('/ping', json={})
      assert response.status_code == 401

  def test_wrong_token_rejected(self):
    with _client([_create_ping_server()]) as client:
      response = client.post('/ping', json={}, headers={'Authorization': 'Bearer wrong'})
      assert response.status_code == 401


class TestNamespaceEndpoints:
  def test_tools_keep_local_names(self):
    # the namespace reaches the client through the endpoint, so the listing
    # carries bare local names (`_ping`), not `ping___ping` wire names.
    with _client(_ShimBro()._live_mcp_servers('bro')) as client:
      body = _rpc(client, '/ping', 'tools/list')
      assert [t['name'] for t in body['result']['tools']] == ['_ping']

  def test_data_source_served_on_own_endpoint(self):
    with _client(_ShimBro()._live_mcp_servers('bro')) as client:
      body = _rpc(client, '/noop-source', 'tools/list')
      assert {t['name'] for t in body['result']['tools']} == {'search', 'fetch'}

  def test_multiple_searchable_sources_do_not_collide(self):
    # two searchable sources both expose bare `search` / `fetch`; each lives on
    # its own `<name>-source` endpoint when served over HTTP.
    with _client(_TwoSourceBro()._live_mcp_servers('bro')) as client:
      for path in ('/noop-source', '/second-source'):
        body = _rpc(client, path, 'tools/list')
        assert {t['name'] for t in body['result']['tools']} == {'search', 'fetch'}

  def test_unknown_endpoint_404(self):
    with _client([_create_ping_server()]) as client:
      response = client.post('/nope', json={}, headers=_MCP_HEADERS)
      assert response.status_code == 404

  def test_tool_call(self):
    with _client([_create_ping_server()]) as client:
      body = _rpc(client, '/ping', 'tools/call', {'name': '_ping', 'arguments': {}})
      assert body['result']['content'] == [{'type': 'text', 'text': 'pong'}]

  def test_same_namespace_servers_merge(self):
    def _pong() -> str:
      return 'ping'

    describe(_pong, 'pong the noop server')
    servers = [_create_ping_server(), InProcessMCPServer('ping', [FunctionTool(_pong)])]
    with _client(servers) as client:
      body = _rpc(client, '/ping', 'tools/list')
      assert {t['name'] for t in body['result']['tools']} == {'_ping', '_pong'}

  def test_duplicate_tool_in_namespace_raises(self):
    with pytest.raises(CLIError, match="duplicate tool name '_ping'"):
      create_http_app([_create_ping_server(), _create_ping_server()], TOKEN)


class _QueryTool(Tool):
  """a hand-written tool, whose arguments only its declared schema describes"""

  def __init__(self):
    self.calls: list[dict[str, Any]] = []

  @property
  def name(self) -> str:
    return 'lookup'

  @property
  def description(self) -> str:
    return 'look a query up'

  @property
  def parameters(self) -> dict[str, Any]:
    return {
      'type': 'object',
      'properties': {'query': {'type': 'string'}},
      'required': ['query'],
    }

  async def call(self, arguments: dict[str, Any]) -> dict[str, Any] | str:
    self.calls.append(arguments)
    return f'found {arguments["query"]}'


class _CountTool(Tool):
  """a hand-written tool declaring an output schema, returning whatever it is given"""

  def __init__(self, result: dict[str, Any] | str):
    self._result = result

  @property
  def name(self) -> str:
    return 'count'

  @property
  def description(self) -> str:
    return 'count something'

  @property
  def parameters(self) -> dict[str, Any]:
    return {'type': 'object', 'properties': {}}

  @property
  def output_schema(self) -> Optional[dict[str, Any]]:
    return {
      'type': 'object',
      'properties': {'count': {'type': 'integer'}},
      'required': ['count'],
    }

  async def call(self, arguments: dict[str, Any]) -> dict[str, Any] | str:
    return self._result


class TestToolResults:
  def _call(self, tools: list[Tool], name: str, arguments: dict[str, Any]) -> dict:
    with _client([InProcessMCPServer('tools', tools)]) as client:
      body = _rpc(client, '/tools', 'tools/call', {'name': name, 'arguments': arguments})
    return body['result']

  def test_a_structured_result_carries_its_json_as_text(self):
    def pair() -> dict[str, int]:
      return {'x': 1}

    describe(pair, 'return a pair')
    result = self._call([FunctionTool(pair)], 'pair', {})

    assert result['structuredContent'] == {'x': 1}
    assert json.loads(result['content'][0]['text']) == {'x': 1}
    assert not result.get('isError', False)

  @pytest.mark.parametrize('text', ['Привет', '漢字'])
  def test_structured_text_block_is_compact_and_unescaped(self, text):
    def document() -> dict[str, list[str]]:
      return {'pages': [text, 'second']}

    result = self._call([FunctionTool(document, description='read a document')], 'document', {})

    assert result['structuredContent'] == {'pages': [text, 'second']}
    assert result['content'] == [{'type': 'text', 'text': '{"pages":["' + text + '","second"]}'}]

  @pytest.mark.parametrize('output', [{'count': 3}, 'invalid output'])
  def test_mcp_result_metadata_is_separate_from_content_and_only_sent_on_success(self, output):
    metadata = {'example/mark': True}

    class MarkedCount(_CountTool):
      @property
      def result_metadata(self) -> dict[str, bool]:
        return metadata

    result = self._call([MarkedCount(output)], 'count', {})

    if isinstance(output, dict):
      assert result['_meta'] == metadata
      assert result['structuredContent'] == json.loads(result['content'][0]['text']) == output
    else:
      assert result['isError'] is True
      assert '_meta' not in result

  def test_a_raising_tool_answers_with_an_error_result(self):
    def fail() -> str:
      raise RuntimeError('backend down')

    describe(fail, 'fail every call')
    result = self._call([FunctionTool(fail)], 'fail', {})

    assert result['isError'] is True
    assert result['content'] == [{'type': 'text', 'text': 'backend down'}]

  def test_arguments_outside_the_schema_never_reach_the_tool(self):
    tool = _QueryTool()
    result = self._call([tool], 'lookup', {})

    assert result['isError'] is True
    assert result['content'][0]['text'].startswith('Input validation error:')
    assert 'query' in result['content'][0]['text']
    assert tool.calls == []

  def test_arguments_within_the_schema_reach_the_tool(self):
    tool = _QueryTool()
    result = self._call([tool], 'lookup', {'query': 'q'})

    assert result['content'] == [{'type': 'text', 'text': 'found q'}]
    assert tool.calls == [{'query': 'q'}]

  def test_an_unknown_tool_answers_with_an_error_result(self):
    result = self._call([_QueryTool()], 'missing', {})

    assert result['isError'] is True
    assert 'missing' in result['content'][0]['text']

  def test_a_result_conforming_to_the_output_schema_is_structured(self):
    result = self._call([_CountTool({'count': 3})], 'count', {})

    assert result['structuredContent'] == {'count': 3}
    assert not result.get('isError', False)

  def test_a_result_outside_the_output_schema_answers_with_an_error_result(self):
    result = self._call([_CountTool({'count': 'not an integer'})], 'count', {})

    assert result['isError'] is True
    assert result['content'][0]['text'].startswith('Output validation error:')
    assert 'structuredContent' not in result

  def test_text_from_a_tool_declaring_an_output_schema_answers_with_an_error_result(self):
    result = self._call([_CountTool('three')], 'count', {})

    assert result['isError'] is True
    assert result['content'][0]['text'].startswith('Output validation error:')


class TestCredsRendering:
  def test_description_renders_against_availability(self, monkeypatch):
    from bro.base import credentials

    monkeypatch.setattr(credentials, 'available', lambda name: False)
    with _client(_ShimBro()._live_mcp_servers('bro')) as client:
      body = _rpc(client, '/noop-source', 'tools/list')
      fetch = next(t for t in body['result']['tools'] if t['name'] == 'fetch')
      # SearchableDataSource's fetch description carries a credential directive on the
      # summary LLM key; with the secret absent the listing advertises raw-only mode
      assert '{{' not in fetch['description']
      assert 'summarisation is unavailable' in fetch['description']


class _ClosingServer(InProcessMCPServer):
  def __init__(self, name: str = 'closing'):
    super().__init__(name, [FunctionTool(_ping)])
    self.close_count = 0

  def close(self) -> None:
    self.close_count += 1
    super().close()


class TestServerLifetime:
  def test_http_lifespan_closes_every_resolved_server_once(self):
    first = _ClosingServer('first')
    second = _ClosingServer('second')
    app = create_http_app([first, second], TOKEN)

    with TestClient(app) as client:
      assert client.get('/health').status_code == 200

    assert first.close_count == 1
    assert second.close_count == 1
    app.close()
    assert first.close_count == 1
    assert second.close_count == 1

  def test_http_construction_failure_closes_every_server(self):
    first = _ClosingServer('same')
    second = _ClosingServer('same')
    with pytest.raises(CLIError, match="duplicate tool name '_ping'"):
      create_http_app([first, second], TOKEN)
    assert first.close_count == 1
    assert second.close_count == 1

  @pytest.mark.asyncio
  async def test_stdio_closes_the_server_after_its_streams(self, monkeypatch):
    import contextlib

    import mcp.server.stdio

    events: list[str] = []
    served = _ClosingServer()

    class LowLevelServer:
      def create_initialization_options(self):
        return None

      async def run(self, read_stream, write_stream, options):
        assert (read_stream, write_stream, options) == ('read', 'write', None)
        events.append('served')

    @contextlib.asynccontextmanager
    async def streams():
      yield 'read', 'write'
      events.append('streams closed')

    monkeypatch.setattr(mcp_server, '_lowlevel_server', lambda label, tools: LowLevelServer())
    monkeypatch.setattr(mcp.server.stdio, 'stdio_server', streams)

    await mcp_server.run(served)

    assert events == ['served', 'streams closed']
    assert served.close_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('body_parts', [[], [b'first'], [b'first', b'last']])
async def test_disconnect_cancels_request_before_during_or_after_its_body(body_parts):
  messages = asyncio.Queue()
  consumed = asyncio.Event()
  cancelled = asyncio.Event()
  received = []

  async def app(scope, receive, send):
    try:
      for _ in body_parts:
        received.append(await receive())
      consumed.set()
      await asyncio.Future()
    except asyncio.CancelledError:
      cancelled.set()
      raise

  async def send(message):
    raise AssertionError('disconnected request must not send a response')

  async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
    task = tasks.create_task(mcp_server._CancelOnDisconnect(app)({}, messages.get, send))
    frames = [
      {'type': 'http.request', 'body': part, 'more_body': index == 0}
      for index, part in enumerate(body_parts)
    ]
    for frame in frames:
      await messages.put(frame)
    await consumed.wait()
    await messages.put({'type': 'http.disconnect'})
    await task
  assert received == frames
  assert cancelled.is_set()


@pytest.mark.asyncio
async def test_completed_response_does_not_cancel_handler_cleanup():
  response_sent = asyncio.Event()
  disconnect_received = asyncio.Event()
  finish = asyncio.Event()
  finished = asyncio.Event()

  async def receive():
    await response_sent.wait()
    disconnect_received.set()
    return {'type': 'http.disconnect'}

  async def send(message):
    if message['type'] == 'http.response.body':
      response_sent.set()

  async def app(scope, receive, send):
    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    await send({'type': 'http.response.body', 'body': b'ok'})
    await finish.wait()
    finished.set()

  async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
    task = tasks.create_task(mcp_server._CancelOnDisconnect(app)({}, receive, send))
    await disconnect_received.wait()
    finish.set()
    await task
  assert finished.is_set()
