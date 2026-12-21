import asyncio
import json
import socket
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, nullcontext
from http import HTTPStatus
from typing import cast, get_args, get_type_hints
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import mcp.types as mcp_types
import niquests
import pytest
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION
from pydantic import BaseModel
from urllib3.exceptions import ProtocolError

from padwan_ai._base import _SseExtension, to_sse_url as _to_sse_url
from padwan_ai.mcp import McpStdio, McpStreamable, McpTool, ProgressEvent
from padwan_ai.mcp.client import (
    _PROTOCOL_VERSION,
    _build_tools,
    _list_tools,
    _reply_to,
    _sanitize_prefix,
)
from padwan_ai.mcp.http import _SseCursor
from padwan_ai.mcp.types import (
    _JsonRpcError,
    _JsonRpcErrorReply,
    _JsonRpcNotification,
    _JsonRpcRequest,
    _JsonRpcResult,
    _Notification,
    _RpcMethod,
    _ToolCallParams,
)


def _make_server() -> MCPServer:
    server = MCPServer("test")

    @server.tool()
    def get_weather(city: str) -> str:
        """Get the weather for a given city."""
        return f"Sunny in {city}"

    @server.tool()
    def add(a: int, b: int) -> int:
        """Add two numbers together."""
        return a + b

    @server.tool()
    def no_params() -> str:
        """A tool with no parameters."""
        return "ok"

    @server.tool()
    async def ping_client(ctx: Context) -> str:
        """Ping the client, then return."""
        await ctx.session.send_ping()
        return "pinged"

    return server


@asynccontextmanager
async def _serve_http(json_response: bool) -> AsyncGenerator[str]:
    """Serve `_make_server()` over streamable HTTP on a free port and yield its URL."""
    app = _make_server().streamable_http_app(json_response=json_response)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    with socket.create_server(("127.0.0.1", 0)) as sock:
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("MCP server stopped during startup")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await task


@pytest.fixture
def mcp_wire_tools() -> list[dict]:
    """Wire-format tool dicts as returned by a real mcp MCPServer server."""
    server = _make_server()
    tools = asyncio.run(server.list_tools())
    return [t.model_dump(by_alias=True, exclude_none=True) for t in tools]


def _wire_to_mcp_tool(wire: dict) -> McpTool:
    """Same logic as McpStreamable._refresh_tools."""
    return McpTool(
        name=wire["name"],
        description=wire.get("description") or "",
        input_schema=wire.get("inputSchema") or {"type": "object", "properties": {}},
    )


class TestMcpTool:
    def test_round_trip_fields_and_tool_defs(self, mcp_wire_tools):
        """McpTool correctly captures name, description, and input schema from mcp wire format."""
        tool_map = {t["name"]: _wire_to_mcp_tool(t) for t in mcp_wire_tools}

        weather = tool_map["get_weather"]
        assert weather.name == "get_weather"
        assert weather.description == "Get the weather for a given city."
        assert weather.input_schema["type"] == "object"
        assert "city" in weather.input_schema["properties"]

        add = tool_map["add"]
        assert add.name == "add"
        assert set(add.input_schema["required"]) == {"a", "b"}

        for wire in mcp_wire_tools:
            tool = _wire_to_mcp_tool(wire)
            td = tool.to_tool_def()
            assert td["name"] == wire["name"]
            assert td["description"] == wire.get("description", "")
            assert td["parameters"] == wire["inputSchema"]
            assert td["parameters"]["type"] == "object"
        no_params = tool_map["no_params"]
        td = no_params.to_tool_def()
        assert td["parameters"]["type"] == "object"
        assert td["parameters"].get("properties") is not None

    @pytest.mark.parametrize(
        "wire_patch, ctx",
        [
            pytest.param(
                {"description": None},
                nullcontext(),
                id="missing-description",
            ),
            pytest.param(
                {"inputSchema": None},
                nullcontext(),
                id="missing-input-schema",
            ),
        ],
    )
    def test_tolerates_missing_optional_fields(self, mcp_wire_tools, wire_patch, ctx):
        """McpTool handles None/missing description and inputSchema gracefully."""
        wire = {**mcp_wire_tools[0], **wire_patch}
        with ctx:
            tool = _wire_to_mcp_tool(wire)
            td = tool.to_tool_def()
            assert td["name"] == wire["name"]
            assert isinstance(td["description"], str)
            assert td["parameters"]["type"] == "object"


# _to_sse_url


class TestToSseUrl:
    @pytest.mark.parametrize(
        "url, expected",
        [
            pytest.param(
                "https://example.com/mcp", "sse+ai://example.com/mcp", id="https"
            ),
            pytest.param(
                "http://localhost:8080/mcp",
                "psse+ai://localhost:8080/mcp",
                id="http",
            ),
            pytest.param(
                "sse://already.ok/mcp",
                "psse+ai://sse://already.ok/mcp",
                id="passthrough-no-match",
            ),
        ],
    )
    def test_convert(self, url, expected):
        assert _to_sse_url(url) == expected


@pytest.mark.parametrize(
    "raw_in, expected",
    [
        pytest.param("simple", "simple", id="passthrough"),
        pytest.param("mcp.data.gouv.fr", "mcp_data_gouv_fr", id="dots_to_underscore"),
        pytest.param(
            "server-filesystem", "server_filesystem", id="dashes_to_underscore"
        ),
        pytest.param("__weird__", "weird", id="strip_leading_trailing_underscores"),
        pytest.param("", "mcp", id="empty_falls_back_to_mcp"),
        pytest.param("///", "mcp", id="all_invalid_falls_back"),
        pytest.param("a.b/c-d:e", "a_b_c_d_e", id="mixed_separators"),
    ],
)
def test_sanitize_prefix(raw_in: str, expected: str):
    """`_sanitize_prefix` reduces arbitrary host/command strings to a
    function-name-safe identifier (matches the OpenAI/Gemini/Anthropic
    `[a-zA-Z0-9_-]` regex). Empty input falls back to ``"mcp"`` so the
    auto-prefix path always produces something usable."""
    assert _sanitize_prefix(raw_in) == expected


@pytest.mark.parametrize(
    "url, expected",
    [
        pytest.param(
            "https://mcp.data.gouv.fr/mcp", "mcp_data_gouv_fr", id="dotted_host"
        ),
        pytest.param("http://localhost:8080/mcp", "localhost", id="localhost"),
        pytest.param(
            "https://api.weather.example.com/v1/mcp",
            "api_weather_example_com",
            id="subdomain",
        ),
    ],
)
def test_streamable_auto_prefix(url, expected):
    """`McpStreamable.auto_prefix` derives a stable, readable namespace
    from the URL host so collision-driven auto-prefixing produces
    something the model can actually use in prompts."""
    assert McpStreamable(url=url).auto_prefix == expected


@pytest.mark.parametrize(
    "command, args, expected",
    [
        pytest.param(
            "npx",
            ["@modelcontextprotocol/server-filesystem", "/path"],
            "server_filesystem",
            id="strips_npm_scope",
        ),
        pytest.param("python", ["main.py"], "main", id="strips_py_extension"),
        pytest.param("node", ["index.js"], "index", id="strips_js_extension"),
        pytest.param("npx", [], "npx", id="empty_args_falls_back_to_command"),
        pytest.param(
            "/usr/bin/python", ["server.py"], "server", id="basename_strips_py"
        ),
        pytest.param(
            "node",
            ["/abs/path/to/server-foo.mjs"],
            "server_foo",
            id="basename_strips_mjs_and_dashes",
        ),
    ],
)
def test_stdio_auto_prefix(command, args, expected):
    """`McpStdio.auto_prefix` prefers `args[0]` (the script/package
    being launched) over the launcher binary, since `npx`/`python` are
    rarely meaningful identifiers on their own."""
    assert McpStdio(command=command, args=args).auto_prefix == expected


def test_streamable_label_is_url():
    """`McpStreamable.label` exposes the configured URL verbatim so
    callers can show the transport in notifications/logs without
    reaching into URL parsing or the sanitized `auto_prefix`."""
    url = "https://mcp.data.gouv.fr/mcp"
    assert McpStreamable(url=url).label == url


@pytest.mark.parametrize(
    "command, args, expected",
    [
        pytest.param(
            "npx",
            ["@modelcontextprotocol/server-filesystem", "/path"],
            "npx @modelcontextprotocol/server-filesystem /path",
            id="full_command_line",
        ),
        pytest.param("python", ["main.py"], "python main.py", id="single_arg"),
        pytest.param("npx", [], "npx", id="empty_args_is_command_only"),
    ],
)
def test_stdio_label(command, args, expected):
    """`McpStdio.label` returns the full command line as the caller
    configured it — unlike `auto_prefix`, nothing is stripped or
    sanitized, so the label is suitable for display."""
    assert McpStdio(command=command, args=args).label == expected


@pytest.mark.parametrize(
    "name_prefix, expected_names",
    [
        pytest.param(None, ["forecast", "alerts"], id="no_prefix_uses_wire_names"),
        pytest.param(
            "weather",
            ["weather__forecast", "weather__alerts"],
            id="explicit_prefix_applied",
        ),
    ],
)
def test_build_tools_applies_name_prefix(
    name_prefix: str | None, expected_names: list[str]
):
    """With `name_prefix=None`, tools keep their wire names. With an
    explicit prefix, every tool is renamed to `<prefix>__<wire>` while
    the handler stays bound to the underlying wire name so the
    tools/call dispatch still hits the right backend method.
    """

    async def fake_call(name, args):
        return {"called": name, "args": args}

    raw = [
        {"name": "forecast", "description": "Get forecast", "inputSchema": {}},
        {"name": "alerts", "description": "Get alerts", "inputSchema": {}},
    ]
    built = _build_tools(raw, fake_call, name_prefix=name_prefix)
    assert [t.name for t in built] == expected_names
    # Handler must always call the underlying wire name, not the prefixed one.
    result = asyncio.run(built[0].handler({"city": "Paris"}))
    assert result == {"called": "forecast", "args": {"city": "Paris"}}


@pytest.mark.parametrize(
    "result, expected",
    [
        pytest.param(
            {
                "content": [
                    {"type": "text", "text": "summary"},
                    {"type": "image", "data": "base64...", "mimeType": "image/png"},
                    {"type": "resource", "resource": {"uri": "file://x"}},
                ],
                "structuredContent": {"answer": 42},
            },
            nullcontext(),
            id="mixed-content",
        ),
        pytest.param(
            {"structuredContent": {"answer": 42}, "content": []},
            nullcontext(),
            id="structured-only",
        ),
        pytest.param(None, pytest.raises(RuntimeError), id="null"),
        pytest.param("not a dict", pytest.raises(RuntimeError), id="not-an-object"),
        pytest.param(
            {"resultType": "input_required"},
            pytest.raises(RuntimeError),
            id="unsupported-result",
        ),
    ],
)
async def test_call_result(result, expected):
    """Preserve structured and non-text blocks lost by the former text-only decoder."""
    client = McpStdio(command="test")
    client._rpc = AsyncMock(return_value=result)
    with expected:
        assert await client._call("search", {}) == result


@pytest.mark.parametrize(
    "local_type, sdk_type",
    [
        pytest.param(
            ProgressEvent, mcp_types.ProgressNotificationParams, id="ProgressEvent"
        ),
        pytest.param(
            _ToolCallParams, mcp_types.CallToolRequestParams, id="ToolCallParams"
        ),
        pytest.param(
            _JsonRpcNotification,
            mcp_types.JSONRPCNotification,
            id="JsonRpcNotification",
        ),
        pytest.param(_JsonRpcRequest, mcp_types.JSONRPCRequest, id="JsonRpcRequest"),
        pytest.param(_JsonRpcResult, mcp_types.JSONRPCResponse, id="JsonRpcResult"),
        pytest.param(
            _JsonRpcErrorReply, mcp_types.JSONRPCError, id="JsonRpcErrorReply"
        ),
        pytest.param(_JsonRpcError, mcp_types.ErrorData, id="JsonRpcError"),
    ],
)
def test_sdk_compat(local_type: type, sdk_type: type[BaseModel]):
    """Every key of our wire TypedDicts is a field of the mcp SDK model."""
    sdk_keys = {f.alias or name for name, f in sdk_type.model_fields.items()}
    assert set(get_type_hints(local_type)) <= sdk_keys


def _sdk_methods(union: object) -> set[str]:
    return {
        method
        for model in get_args(union)
        for method in get_args(model.model_fields["method"].annotation)
    }


@pytest.mark.parametrize(
    "local, sdk",
    [
        pytest.param(
            set(get_args(_RpcMethod.__value__)),
            _sdk_methods(mcp_types.ClientRequest),
            id="requests",
        ),
        pytest.param(
            set(_Notification),
            _sdk_methods(mcp_types.ClientNotification)
            | _sdk_methods(mcp_types.ServerNotification),
            id="notifications",
        ),
        pytest.param(
            {_PROTOCOL_VERSION}, {LATEST_HANDSHAKE_VERSION}, id="protocol-version"
        ),
    ],
)
def test_literal_sdk_compat(local: set[str], sdk: set[str]):
    assert local <= sdk


@pytest.mark.parametrize(
    "method",
    [
        pytest.param("sampling/createMessage", id="sampling"),
        pytest.param("elicitation/create", id="elicitation"),
        pytest.param("roots/list", id="roots"),
    ],
)
def test_reply_to_unsupported_server_request(method: str):
    reply = _reply_to({"jsonrpc": "2.0", "id": 7, "method": method})
    parsed = mcp_types.JSONRPCError.model_validate(reply)
    assert (parsed.id, parsed.error.code) == (7, mcp_types.METHOD_NOT_FOUND)


async def test_list_tools_follows_empty_opaque_cursor():
    """An empty nextCursor still identifies a second page."""

    async def page(method, params):
        if params is None:
            return {"tools": [], "nextCursor": ""}
        return (
            {"tools": [{"name": "second"}]} if params["cursor"] == "" else {"tools": []}
        )

    assert await _list_tools(page) == [{"name": "second"}]


@pytest.mark.parametrize(
    "schema, result, expected",
    [
        pytest.param(
            {"type": "integer"}, {"structuredContent": 5}, nullcontext(), id="valid"
        ),
        pytest.param(
            {"type": "integer"},
            {"structuredContent": "5"},
            pytest.raises(RuntimeError, match="Invalid structured"),
            id="wrong-type",
        ),
        pytest.param(
            {"type": "object"},
            {"content": []},
            pytest.raises(RuntimeError, match="did not return"),
            id="missing",
        ),
        pytest.param(
            {"type": "object"},
            {"content": [], "isError": True},
            nullcontext(),
            id="tool-error",
        ),
        pytest.param(
            {"$ref": "urn:missing"},
            {"structuredContent": {}},
            pytest.raises(RuntimeError, match="Invalid structured"),
            id="unknown-ref",
        ),
    ],
)
async def test_declared_output_schema(schema, result, expected):
    call = AsyncMock(return_value=result)
    (tool,) = _build_tools([{"name": "search", "outputSchema": schema}], call, "test")
    with expected:
        assert await tool.handler({}) == result


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param({"type": "unknown"}, id="invalid-type"),
        pytest.param("invalid", id="invalid-schema"),
    ],
)
async def test_invalid_validator_prevents_side_effects(schema):
    call = AsyncMock()
    (tool,) = _build_tools([{"name": "publish", "outputSchema": schema}], call)
    with pytest.raises(RuntimeError, match="Invalid output schema"):
        await tool.handler({})
    call.assert_not_awaited()


async def test_output_schema_without_jsonschema(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    result = {"structuredContent": {"value": 21}}
    call = AsyncMock(side_effect=[result, {"content": []}])
    (tool,) = _build_tools([{"name": "add", "outputSchema": {"type": "object"}}], call)
    assert await tool.handler({}) == result
    with pytest.raises(RuntimeError, match="did not return"):
        await tool.handler({})
    assert caplog.text.count("jsonschema") == 1


# McpStreamable — helpers


def _jsonrpc_result(result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": "1", "result": result}


def _discover_result(version: str = LATEST_MODERN_VERSION, **capabilities) -> dict:
    return _jsonrpc_result(
        {"supportedVersions": [version], "capabilities": capabilities}
    )


def _version_error(requested: str, supported: str) -> dict:
    error = {
        "code": -32022,
        "message": "Unsupported version",
        "data": {"requested": requested, "supported": [supported]},
    }
    return {"jsonrpc": "2.0", "id": "1", "error": error}


_TOOLS_RESULT = _jsonrpc_result(
    {
        "tools": [
            {
                "name": "search",
                "description": "Search for things",
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        ],
    }
)

_CALL_RESULT = _jsonrpc_result(
    {
        "content": [{"type": "text", "text": "found it"}],
    }
)


def _make_response(
    data: dict,
    status: int = 200,
    content_type: str = "application/json",
    session_id: str | None = "sess-123",
) -> AsyncMock:
    """Build a mock niquests.AsyncResponse returning JSON."""
    resp = AsyncMock()
    resp.status_code = status
    headers = {"content-type": content_type}
    if session_id:
        headers["MCP-Session-Id"] = session_id
    resp.headers = headers
    type(resp).content = PropertyMock(
        side_effect=AsyncMock(return_value=json.dumps(data).encode())
    )
    resp.raise_for_status = MagicMock(return_value=resp)
    return resp


def _make_sse_event(
    data: str,
    event_id: str = "",
    retry: int | None = None,
) -> MagicMock:
    """Make empty keep-alives fail if accidentally decoded as JSON."""
    ev = MagicMock()
    ev.id = event_id
    ev.retry = retry
    ev.data = data
    if data:
        ev.json = MagicMock(return_value=json.loads(data))
    else:
        ev.json = MagicMock(side_effect=ValueError("empty SSE data"))
    return ev


def _make_sse_response(
    events: Sequence[MagicMock | Exception],
    status: int = 200,
    session_id: str | None = "sess-123",
) -> AsyncMock:
    """Yield or raise each event once, then close the stream."""
    resp = _make_response({}, status, "text/event-stream", session_id)
    pending = iter(events)
    ext = MagicMock(closed=False)

    async def receive():
        event = next(pending, None)
        ext.closed = event is None
        if isinstance(event, Exception):
            raise event
        return event

    ext.next_payload = receive
    resp.extension = ext
    return resp


def _make_http_error(status: int) -> AsyncMock:
    resp = _make_sse_response([], status)
    resp.raise_for_status.side_effect = niquests.HTTPError(str(status), response=resp)
    return resp


def _mock_client(http: AsyncMock, *responses: AsyncMock, **options) -> McpStreamable:
    client = McpStreamable(url="https://example.com/mcp", **options)
    http.post = AsyncMock(side_effect=responses)
    client._http = http
    return client


def _legacy_replies(
    *,
    version: str = LATEST_HANDSHAKE_VERSION,
    session_id: str | None = "sess-123",
    tools: AsyncMock | None = None,
) -> tuple[AsyncMock, AsyncMock, AsyncMock]:
    """Build fresh replies for initialize, initialized and the initial tools/list."""
    init = _jsonrpc_result(
        {
            "protocolVersion": version,
            "capabilities": {},
            "serverInfo": {"name": "mock", "version": "0.1"},
        }
    )
    return (
        _make_response(init, session_id=session_id),
        _make_response({}, session_id=session_id),
        tools
        if tools is not None
        else _make_response(_TOOLS_RESULT, session_id=session_id),
    )


def _legacy_client(http: AsyncMock, *responses: AsyncMock, **options) -> McpStreamable:
    return _mock_client(http, *_legacy_replies(), *responses, mode="legacy", **options)


class TestMcpStreamable:
    @pytest.fixture
    def mock_http(self, monkeypatch):
        """Patch niquests.AsyncSession so no real HTTP calls are made."""
        ids = MagicMock()
        ids.uuid4.return_value.hex = "1"
        monkeypatch.setattr("padwan_ai.mcp.http.uuid", ids)
        session = AsyncMock(spec_set=["post", "get", "delete", "close"])
        session.close = AsyncMock()
        session.delete = AsyncMock()
        session.get = AsyncMock(
            return_value=_make_response({}, HTTPStatus.METHOD_NOT_ALLOWED)
        )
        return session

    @pytest.mark.parametrize(
        "json_response, suffix",
        [
            pytest.param(True, "", id="json"),
            pytest.param(False, "", id="sse"),
            pytest.param(False, "/", id="sse-absolute-slash-redirect"),
        ],
    )
    async def test_official_server(self, json_response: bool, suffix: str):
        """Cover #218's unawaited JSON body and rejected SSE notifications."""
        async with (
            asyncio.timeout(10),
            _serve_http(json_response) as url,
            McpStreamable(url=url + suffix, mode="legacy") as client,
        ):
            await client.ping()
            add = next(t for t in client.tools if t.name == "add")
            result = await add.handler({"a": 2, "b": 3})
            assert result["structuredContent"] == {"result": 5}
            ping_client = next(t for t in client.tools if t.name == "ping_client")
            async with asyncio.timeout(5):
                result = await ping_client.handler({})
            assert result["structuredContent"] == {"result": "pinged"}

    @pytest.mark.parametrize(
        "probe, status, expected",
        [
            pytest.param(
                {"error": {"code": -32601, "message": "unknown"}, "id": "1"},
                200,
                nullcontext(),
                id="method-not-found",
            ),
            pytest.param({}, 400, nullcontext(), id="legacy-http-rejection"),
            pytest.param(
                _discover_result(LATEST_HANDSHAKE_VERSION),
                200,
                nullcontext(),
                id="legacy-only",
            ),
            pytest.param(
                _version_error(LATEST_MODERN_VERSION, "2099-01-01"),
                400,
                pytest.raises(RuntimeError, match="-32022"),
                id="incompatible",
            ),
        ],
    )
    async def test_auto_negotiation(self, mock_http, probe, status, expected):
        client = _mock_client(
            mock_http,
            _make_response(probe, status=status, session_id=None),
            *_legacy_replies(),
        )
        with expected:
            async with client:
                assert client.protocol_version == LATEST_HANDSHAKE_VERSION
                assert client.tools[0].name == "search"
                assert (
                    "MCP-Protocol-Version"
                    not in mock_http.post.call_args_list[1].kwargs["headers"]
                )
        assert (
            mock_http.post.call_args_list[0].kwargs["json"]["method"]
            == "server/discover"
        )
        assert client.protocol_version is None

    @pytest.mark.parametrize(
        "legacy_first",
        [pytest.param(False, id="probe"), pytest.param(True, id="late-discovery")],
    )
    async def test_discovery_retries_mutual_version(self, mock_http, legacy_first):
        rejected = _version_error(LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION)
        client = _mock_client(
            mock_http,
            *([_make_response({}, status=400)] if legacy_first else []),
            _make_response(rejected, status=400),
            _make_response(_discover_result()),
            _make_response(_TOOLS_RESULT),
        )
        async with client:
            assert client.protocol_version == LATEST_MODERN_VERSION
        methods = [c.kwargs["json"]["method"] for c in mock_http.post.call_args_list]
        assert methods == [
            "server/discover",
            *(["initialize"] if legacy_first else []),
            "server/discover",
            "tools/list",
        ]

    @pytest.mark.parametrize(
        "target, code, expected",
        [
            pytest.param(
                "https://mcp.example:443/api", 308, nullcontext(), id="https-upgrade"
            ),
            pytest.param(
                "http://mcp.example:81/api",
                307,
                pytest.raises(RuntimeError),
                id="port-change",
            ),
            pytest.param(
                "http://other.example/api",
                307,
                pytest.raises(RuntimeError),
                id="host-change",
            ),
            pytest.param(
                "http://user@mcp.example/api",
                307,
                pytest.raises(RuntimeError),
                id="userinfo",
            ),
            pytest.param(
                "http://mcp.example/api",
                302,
                pytest.raises(RuntimeError),
                id="post-to-get",
            ),
        ],
    )
    async def test_redirect_policy(self, target, code, expected):
        client = McpStreamable(url="http://mcp.example/mcp")
        response = niquests.Response()
        response.status_code = code
        response.url = client._sse_url
        request = niquests.Request("POST", target).prepare()
        async with client._http:
            with expected:
                client._http.rebuild_method(request, response)
                assert request.url == _to_sse_url(target)

    @pytest.mark.parametrize(
        "slow",
        [
            pytest.param(False, id="ordinary"),
            pytest.param(True, id="initial-list-finishes-last"),
        ],
    )
    async def test_modern_subscription_refresh_and_cleanup(self, mock_http, slow):
        refreshed = asyncio.Event()
        changed = _make_sse_event('{"method":"notifications/tools/list_changed"}')
        subscription = _make_sse_response([])
        events = [changed]

        async def receive():
            if events:
                return events.pop()
            refreshed.set()
            await asyncio.Event().wait()

        async def slow_body():
            await refreshed.wait()
            return json.dumps(_TOOLS_RESULT).encode()

        initial = _make_response(_TOOLS_RESULT)
        if slow:
            type(initial).content = PropertyMock(side_effect=slow_body)
        subscription.extension.next_payload = receive
        client = _mock_client(
            mock_http,
            _make_response(_discover_result(tools={"listChanged": True})),
            initial,
            subscription,
            _make_response(_jsonrpc_result({"tools": []})),
        )
        async with asyncio.timeout(3), client:
            tools = client.tools
            await refreshed.wait()
            assert tools == []
        requests = [c.kwargs["json"] for c in mock_http.post.call_args_list]
        assert [r["method"] for r in requests] == [
            "server/discover",
            "tools/list",
            "subscriptions/listen",
            "tools/list",
        ]
        assert requests[2]["params"]["notifications"] == {"toolsListChanged": True}
        subscription.__aexit__.assert_awaited_once()
        mock_http.get.assert_not_awaited()
        mock_http.delete.assert_not_awaited()

    @pytest.mark.parametrize(
        "failure, reconnect",
        [
            pytest.param(_make_sse_response([]), True, id="unexpected-eof"),
            pytest.param(
                _make_sse_response([ProtocolError()]), True, id="broken-stream"
            ),
            pytest.param(niquests.ConnectionError(), True, id="connection-refused"),
            pytest.param(
                _make_http_error(HTTPStatus.SERVICE_UNAVAILABLE), True, id="unavailable"
            ),
            pytest.param(_make_response(_jsonrpc_result({})), False, id="clean-end"),
            pytest.param(_make_http_error(HTTPStatus.UNAUTHORIZED), False, id="auth"),
            pytest.param(niquests.exceptions.SSLError(), False, id="tls"),
        ],
    )
    async def test_subscription_recovery(
        self, mock_http, monkeypatch, failure, reconnect
    ):
        delay = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", delay)
        ack = _make_sse_event(
            '{"method":"notifications/subscriptions/acknowledged",'
            '"params":{"notifications":{"toolsListChanged":true}}}'
        )
        end = _make_sse_event(json.dumps(_jsonrpc_result({})))
        client = _mock_client(
            mock_http,
            failure,
            _make_sse_response([ack, end]),
            _make_response(_TOOLS_RESULT),
        )
        client._protocol_version = LATEST_MODERN_VERSION
        await client._subscribe()
        methods = [c.kwargs["json"]["method"] for c in mock_http.post.call_args_list]
        expected = ["subscriptions/listen"]
        if reconnect:
            expected.extend(["subscriptions/listen", "tools/list"])
            assert [tool.name for tool in client.tools] == ["search"]
        assert methods == expected
        assert delay.await_count == int(reconnect)
        mock_http.get.assert_not_awaited()

    async def test_subscription_retry_limit(self, mock_http, monkeypatch):
        delay = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", delay)
        client = _mock_client(mock_http)
        client._protocol_version = LATEST_MODERN_VERSION
        mock_http.post.side_effect = niquests.ConnectionError()
        await client._subscribe()
        assert mock_http.post.await_count == 6
        assert [c.args[0] for c in delay.await_args_list] == [1, 2, 4, 8, 16]

    async def test_exit_cancels_subscription_backoff(self, mock_http, monkeypatch):
        waiting = asyncio.Event()

        async def pause(seconds):
            waiting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "sleep", pause)
        client = _mock_client(
            mock_http,
            _make_response(_discover_result(tools={"listChanged": True})),
            _make_response(_TOOLS_RESULT),
            _make_sse_response([]),
        )
        async with asyncio.timeout(3), client:
            await waiting.wait()
            subscription = client._subscription
        assert subscription is not None and subscription.cancelled()
        assert mock_http.post.await_count == 3

    @pytest.mark.parametrize(
        "nested",
        [pytest.param(False, id="initial"), pytest.param(True, id="nested-change")],
    )
    async def test_stateless_header_mapping(self, mock_http, nested):
        definitions = _jsonrpc_result(
            {
                "tools": [
                    {
                        "name": "echo",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "string", "x-mcp-header": "Location"}
                            },
                        },
                    },
                    {
                        "name": "invalid",
                        "inputSchema": {"type": "object", "x-mcp-header": "Bad"},
                    },
                ]
            }
        )
        replies = [_make_response(definitions), _make_response(_CALL_RESULT)]
        if nested:
            change = _make_sse_event('{"method":"notifications/tools/list_changed"}')
            stale = _make_sse_event(json.dumps(_TOOLS_RESULT))
            replies.insert(0, _make_sse_response([change, stale]))
        client = _mock_client(
            mock_http, _make_response(_discover_result(tools={})), *replies
        )
        async with asyncio.timeout(3), client:
            assert [t.name for t in client.tools] == ["echo"]
            await client.tools[0].handler({"x": "Paris"})
            headers = mock_http.post.call_args.kwargs["headers"]
            assert headers["Mcp-Param-Location"] == "Paris"
            assert headers["Mcp-Name"] == "echo"
            assert headers["Mcp-Method"] == "tools/call"
            assert "MCP-Session-Id" not in headers
        mock_http.get.assert_not_awaited()
        mock_http.delete.assert_not_awaited()

    @pytest.mark.parametrize(
        "modern, interruptions, gets, expected",
        [
            pytest.param(False, [], 1, nullcontext(), id="legacy-resume"),
            pytest.param(
                True,
                [],
                0,
                pytest.raises(RuntimeError, match="ended"),
                id="modern-no-replay",
            ),
            pytest.param(
                False,
                [niquests.ConnectionError(), OSError(), ProtocolError()],
                4,
                nullcontext(),
                id="transient-get-errors",
            ),
            pytest.param(
                False,
                [niquests.ConnectionError("down")] * 5,
                5,
                pytest.raises(RuntimeError, match="ended"),
                id="retries-exhausted",
            ),
            pytest.param(
                False,
                [_make_http_error(HTTPStatus.BAD_REQUEST)],
                1,
                pytest.raises(niquests.HTTPError),
                id="http-error-is-terminal",
            ),
            pytest.param(
                False,
                [_make_sse_response([_make_sse_event("", event_id="")])],
                1,
                pytest.raises(RuntimeError, match="ended"),
                id="empty-id-resets-cursor",
            ),
        ],
    )
    async def test_interrupted_post_has_own_cursor(
        self, mock_http, modern, interruptions, gets, expected
    ):
        partial = _make_sse_response([_make_sse_event("", event_id="post", retry=0)])
        done = _make_sse_response(
            [_make_sse_event(json.dumps(_CALL_RESULT), event_id="done")]
        )
        client = _mock_client(mock_http, partial)
        mock_http.get.side_effect = [*interruptions, done]
        client._protocol_version = (
            LATEST_MODERN_VERSION if modern else LATEST_HANDSHAKE_VERSION
        )
        client._listener.last_event_id = "listener"
        with expected:
            assert await client._call("search", {}) == _CALL_RESULT["result"]
        assert client._listener.last_event_id == "listener"
        cursors = [
            c.kwargs["headers"]["Last-Event-ID"] for c in mock_http.get.call_args_list
        ]
        assert cursors == ["post"] * gets
        mock_http.post.assert_awaited_once()

    async def test_resume_stops_when_session_changes(self, mock_http):
        partial = _make_sse_response([_make_sse_event("", event_id="post", retry=0)])
        client = _mock_client(mock_http, partial)
        client._protocol_version = LATEST_HANDSHAKE_VERSION

        async def replace_session(*_args, **_kwargs):
            client._listener = _SseCursor()
            raise niquests.ConnectionError("down")

        mock_http.get.side_effect = replace_session
        with pytest.raises(RuntimeError, match="ended"):
            await client._call("search", {})
        mock_http.get.assert_awaited_once()
        mock_http.post.assert_awaited_once()

    async def test_call_tool(self, mock_http):
        client = _legacy_client(mock_http, _make_response(_CALL_RESULT))
        async with client:
            assert len(client.tools) == 1
            tool = client.tools[0]
            assert tool.name == "search"
            td = tool.to_tool_def()
            assert td["parameters"]["properties"]["query"]["type"] == "string"
            result = await tool.handler({"query": "test"})
            assert result["content"][0]["text"] == "found it"

    @pytest.mark.parametrize(
        "session_id",
        [
            pytest.param("abc-123", id="session_id_captured"),
            pytest.param(None, id="no_session_id"),
        ],
    )
    async def test_session_id_state(self, mock_http, session_id):
        client = _mock_client(
            mock_http, *_legacy_replies(session_id=session_id), mode="legacy"
        )
        async with client:
            assert client._session_id == session_id
            headers = client._headers()
            assert headers["MCP-Protocol-Version"] == "2025-11-25"
            if session_id is None:
                assert "MCP-Session-Id" not in headers
            else:
                assert headers["MCP-Session-Id"] == session_id

    @pytest.mark.parametrize(
        "server_version",
        [
            pytest.param("2025-11-25", id="same"),
            pytest.param("2025-06-18", id="older"),
        ],
    )
    async def test_protocol_version_header(self, mock_http, server_version):
        client = _mock_client(
            mock_http, *_legacy_replies(version=server_version), mode="legacy"
        )
        async with client:
            pass
        sent = [
            c.kwargs["headers"].get("MCP-Protocol-Version")
            for c in mock_http.post.call_args_list
        ]
        # none on initialize, then the version the server negotiated
        assert sent == [None, server_version, server_version]

    @pytest.mark.parametrize(
        "error_resp, expected_match",
        [
            pytest.param(
                _make_response({"id": "other", "result": {}}),
                "ID does not match",
                id="wrong-json-id",
            ),
            pytest.param(
                _make_sse_response(
                    [_make_sse_event(json.dumps({"id": "other", "result": {}}))]
                ),
                "ID does not match",
                id="wrong-sse-id",
            ),
            pytest.param(
                _make_response(
                    {
                        "jsonrpc": "2.0",
                        "id": "1",
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                ),
                "MCP error -32600",
                id="jsonrpc_error",
            ),
            pytest.param(
                _make_response(
                    {"id": None, "error": {"code": -32602, "message": "invalid"}},
                    status=HTTPStatus.BAD_REQUEST,
                ),
                "MCP error -32602",
                id="http-jsonrpc-error",
            ),
            pytest.param(
                _make_response({}, status=HTTPStatus.ACCEPTED),
                "No response",
                id="accepted-without-reply",
            ),
            pytest.param(
                _make_response({}, status=HTTPStatus.UNAUTHORIZED),
                "requires authorization",
                id="unauthorized",
            ),
        ],
    )
    async def test_rpc_failures_raise(self, mock_http, error_resp, expected_match):
        client = _legacy_client(mock_http, error_resp)
        async with client:
            with pytest.raises(RuntimeError, match=expected_match):
                await client._rpc(cast("_RpcMethod", "bad/method"))

    @pytest.mark.parametrize(
        "again, expected",
        [
            pytest.param(False, nullcontext(), id="reinitialize"),
            pytest.param(True, pytest.raises(niquests.HTTPError), id="retry-once"),
        ],
    )
    async def test_404_reinitializes(self, mock_http, again, expected):
        expired = _make_http_error(HTTPStatus.NOT_FOUND)
        init, ready, tools = _legacy_replies()
        init.__aenter__.side_effect = expired.__aexit__.assert_awaited_once
        retry = _make_http_error(HTTPStatus.NOT_FOUND) if again else tools
        client = _legacy_client(mock_http, expired, init, ready, retry)
        async with client:
            with expected:
                assert "tools" in await client._rpc("tools/list")

    @pytest.mark.parametrize(
        "token, has_auth",
        [
            pytest.param("sk-abc123", True, id="with-token"),
            pytest.param(None, False, id="without-token"),
        ],
    )
    async def test_bearer_token(self, mock_http, token, has_auth):
        client = _legacy_client(mock_http, token=token)
        async with client:
            headers = client._headers()
            if has_auth:
                assert headers["Authorization"] == "Bearer sk-abc123"
            else:
                assert "Authorization" not in headers

    def test_repr_hides_token(self):
        token = "sk-mcp-dummy-0001"
        transport = McpStreamable(url="https://example.com/mcp", token=token)
        assert token not in repr(transport)

    @pytest.mark.parametrize(
        "frame, resumed_from",
        [
            pytest.param(b"data: \n\n", "42", id="keepalive"),
            pytest.param(b"id:\ndata: \n\n", None, id="reset"),
        ],
    )
    async def test_listen_tracks_last_event_id(self, mock_http, frame, resumed_from):
        async def stream():
            yield frame

        resumed = _make_sse_response([])
        ext = _SseExtension()
        ext._response = MagicMock()
        ext._stream = stream()
        resumed.extension = ext
        mock_http.get.side_effect = [
            _make_sse_response([_make_sse_event("", event_id="42", retry=0)]),
            resumed,
            mock_http.get.return_value,
        ]
        client = _mock_client(mock_http, mode="legacy")
        await client._listen()
        cursors = [
            c.kwargs["headers"].get("Last-Event-ID")
            for c in mock_http.get.call_args_list
        ]
        assert cursors == [None, "42", resumed_from]
        assert mock_http.get.call_args.kwargs["timeout"].read_timeout is None

    async def test_interleaved_sse_resumptions(self, mock_http):
        listener = _make_sse_response([_make_sse_event("", event_id="get", retry=0)])
        partial = _make_sse_response([_make_sse_event("", event_id="post", retry=0)])
        client = _mock_client(mock_http, partial, mode="legacy")
        client._protocol_version = LATEST_HANDSHAKE_VERSION
        result = _make_sse_response([_make_sse_event(json.dumps(_CALL_RESULT))])
        stop = _make_response({}, status=HTTPStatus.METHOD_NOT_ALLOWED)
        streams = {None: listener, "post": result, "get": stop}

        async def resume(url, headers, **kwargs):
            return streams[headers.get("Last-Event-ID")]

        mock_http.get.side_effect = resume
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            group.create_task(client._listen())
            call = group.create_task(client._call("search", {}))
        assert call.result() == _CALL_RESULT["result"]
        assert mock_http.get.await_count == 3
        for response in streams.values():
            response.__aexit__.assert_awaited_once()
        mock_http.post.assert_awaited_once()

    async def test_listen_respects_retry_field(self, mock_http):
        """_listen updates _retry_ms from SSE retry field."""
        sse_event = _make_sse_event('{"method":"ping"}', retry=5000)
        get_resp = _make_sse_response([sse_event])
        mock_http.get.side_effect = [get_resp, mock_http.get.return_value]
        client = _legacy_client(mock_http)
        client._listener.retry_ms = 0
        async with client:
            await asyncio.sleep(0.05)
            assert client._listener.retry_ms == 5000

    async def test_listen_skips_sse_keepalives(self, mock_http, caplog):
        """An empty SSE keep-alive must not produce a malformed JSON warning."""
        keepalive = _make_sse_event("")
        real = _make_sse_event('{"method":"ping"}')
        get_resp = _make_sse_response([keepalive, real])
        mock_http.get.side_effect = [get_resp, mock_http.get.return_value]
        client = _legacy_client(mock_http)
        client._listener.retry_ms = 0
        with caplog.at_level("WARNING", logger="padwan_ai"):
            async with client:
                await asyncio.sleep(0.05)
        keepalive.json.assert_not_called()
        assert not any(
            "malformed SSE event" in rec.message for rec in caplog.records
        ), [rec.message for rec in caplog.records]

    async def test_read_sse_response_skips_keepalives(self, mock_http):
        """An empty SSE frame before a tools/list reply must not break discovery."""
        keepalive = _make_sse_event("")
        rpc_reply = _make_sse_event(json.dumps(_TOOLS_RESULT))
        tools = _make_sse_response([keepalive, rpc_reply])
        client = _mock_client(mock_http, *_legacy_replies(tools=tools), mode="legacy")
        async with client:
            assert client.tools[0].name == "search"
        keepalive.json.assert_not_called()

    async def test_listen_stops_after_max_retries(self, mock_http, caplog):
        """_listen gives up after _MAX_LISTEN_RETRIES consecutive failures."""
        mock_http.get = AsyncMock(side_effect=ConnectionError("down"))
        client = _mock_client(mock_http, mode="legacy")
        client._listener.retry_ms = 0
        # Run _listen directly (not via __aenter__)
        await client._listen()
        assert mock_http.get.call_count == 5  # _MAX_LISTEN_RETRIES
        assert "listener stopped" in caplog.text

    @pytest.mark.parametrize(
        "with_callback",
        [pytest.param(True, id="callback"), pytest.param(False, id="no-callback")],
    )
    async def test_call_requests_and_dispatches_progress(
        self, mock_http, with_callback
    ):
        progress = _make_sse_event(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {"progressToken": "t", "progress": 1},
                }
            )
        )
        events: list[ProgressEvent] = []
        client = _legacy_client(
            mock_http,
            _make_sse_response([progress, _make_sse_event(json.dumps(_CALL_RESULT))]),
            on_progress=events.append if with_callback else None,
        )
        async with client:
            await client.tools[0].handler({"query": "q"})
        params = mock_http.post.call_args_list[3].kwargs["json"]["params"]
        assert ("_meta" in params) is with_callback
        if with_callback:
            assert params["_meta"]["progressToken"]
            assert events == [{"progressToken": "t", "progress": 1}]

    @pytest.mark.parametrize(
        "resume, cancel_error",
        [
            pytest.param(False, None, id="cancel-sent"),
            pytest.param(False, ConnectionError("down"), id="cancel-send-fails"),
            pytest.param(True, None, id="during-get-backoff"),
        ],
    )
    async def test_cancelled_call_sends_cancel_notification(
        self, mock_http, resume, cancel_error
    ):
        started = asyncio.Event()
        client = _mock_client(mock_http, mode="legacy")
        client._protocol_version = LATEST_HANDSHAKE_VERSION

        async def post(*args, json, **kwargs):
            if json["method"] == "notifications/cancelled":
                if cancel_error:
                    raise cancel_error
                return _make_response({})
            if resume:
                return _make_sse_response(
                    [_make_sse_event("", event_id="post", retry=0)]
                )
            started.set()
            await asyncio.Event().wait()

        async def disconnected(*args, **kwargs):
            started.set()
            raise niquests.ConnectionError()

        mock_http.post.side_effect = post
        mock_http.get.side_effect = disconnected
        async with asyncio.timeout(3):
            task = asyncio.create_task(client._call("search", {"query": "q"}))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert mock_http.get.await_count == int(resume)
        call, cancel = [c.kwargs["json"] for c in mock_http.post.call_args_list]
        assert cancel["method"] == "notifications/cancelled"
        assert cancel["params"]["requestId"] == call["id"]

    @pytest.mark.parametrize(
        "reason, expected_params",
        [
            pytest.param(
                "timeout",
                {"requestId": "req-42", "reason": "timeout"},
                id="with-reason",
            ),
            pytest.param(
                None,
                {"requestId": "req-42"},
                id="without-reason",
            ),
        ],
    )
    async def test_cancel(self, mock_http, reason, expected_params):
        client = _legacy_client(mock_http, _make_response({}))
        async with client:
            await client.cancel("req-42", reason=reason)
        body = mock_http.post.call_args_list[3].kwargs["json"]
        assert body["method"] == "notifications/cancelled"
        assert body["params"] == expected_params
        assert "id" not in body  # notification, not request

    @pytest.mark.parametrize(
        "bad_page",
        [
            pytest.param({"nextCursor": "again", "tools": []}, id="cycle"),
            pytest.param({"nextCursor": 1, "tools": []}, id="invalid-cursor"),
            pytest.param({}, id="missing-tools"),
        ],
    )
    async def test_failed_page_keeps_previous_catalog(self, mock_http, bad_page):
        client = _legacy_client(
            mock_http,
            _make_response(
                _jsonrpc_result({"tools": [{"name": "new"}], "nextCursor": "again"})
            ),
            _make_response(_jsonrpc_result(bad_page)),
        )
        async with client:
            with pytest.raises(RuntimeError, match="tools/list"):
                await client._refresh_tools()
            assert [tool.name for tool in client.tools] == ["search"]

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(_make_response(_jsonrpc_result({})), id="invalid-page"),
            pytest.param(niquests.ConnectionError("down"), id="connection-error"),
        ],
    )
    async def test_failed_refresh_keeps_pending_call(self, mock_http, caplog, failure):
        changed = _make_sse_event('{"method":"notifications/tools/list_changed"}')
        reply = _make_sse_event(json.dumps(_CALL_RESULT))
        client = _legacy_client(
            mock_http, _make_sse_response([changed, reply]), failure
        )
        async with client:
            result = await client.tools[0].handler({"query": "q"})
            assert result == _CALL_RESULT["result"]
            assert [tool.name for tool in client.tools] == ["search"]
        assert "tool refresh failed" in caplog.text

    async def test_refresh_tools_mutates_in_place(self, mock_http):
        """AgentSession must see refreshed tools through its original list reference."""
        new_tools_result = _jsonrpc_result(
            {
                "tools": [
                    {
                        "name": "new_tool",
                        "description": "Added after a list_changed notification",
                        "inputSchema": {"type": "object", "properties": {}},
                    },
                ],
            }
        )
        client = _legacy_client(mock_http, _make_response(new_tools_result))
        async with client:
            tools_ref = client.tools  # reference captured before refresh
            assert [t.name for t in tools_ref] == ["search"]
            await client._refresh_tools()
            assert tools_ref is client.tools  # same list object
            assert [t.name for t in tools_ref] == ["new_tool"]

    async def test_ping(self, mock_http):
        client = _legacy_client(mock_http, _make_response(_jsonrpc_result({})))
        async with client:
            await client.ping()
        body = mock_http.post.call_args_list[3].kwargs["json"]
        assert body["method"] == "ping"

    async def test_reentry_after_exit(self, mock_http):
        """Closing a session must allow the same client to reconnect."""
        client = _legacy_client(mock_http, *_legacy_replies())
        async with client:
            assert client.is_open
        assert not client.is_open
        assert client._bg_task is None
        assert client._session_id is None
        client._http = mock_http
        async with client:
            assert client.is_open
        assert not client.is_open

    async def test_aenter_cleans_up_on_failed_refresh_tools(self, mock_http):
        """A failed first tools/list must release the negotiated session."""
        broken_tools_resp = _make_response(
            {
                "jsonrpc": "2.0",
                "id": "1",
                "error": {"code": -32000, "message": "tools listing broken"},
            }
        )
        client = _mock_client(
            mock_http,
            *_legacy_replies(tools=broken_tools_resp),
            mode="legacy",
        )
        original_http = client._http

        with pytest.raises(RuntimeError, match="tools listing broken"):
            await client.__aenter__()

        assert client._bg_task is None
        assert client._session_id is None
        assert client._listener.last_event_id is None
        assert not client.is_open
        assert client._http is not original_http

    @pytest.mark.parametrize(
        "on_auth, extra_responses, expected, check_token",
        [
            pytest.param(
                lambda _t: "new-token",
                [_make_response(_jsonrpc_result({"tools": []}))],
                nullcontext(),
                "new-token",
                id="sync-callback-retries",
            ),
            pytest.param(
                None,
                [],
                pytest.raises(RuntimeError, match="requires authorization"),
                None,
                id="no-callback-raises",
            ),
            pytest.param(
                lambda _t: (_ for _ in ()).throw(ValueError("cancelled")),
                [],
                pytest.raises(ValueError, match="cancelled"),
                None,
                id="callback-raises-propagates",
            ),
            pytest.param(
                lambda _t: "token",
                [_make_response({}, status=HTTPStatus.UNAUTHORIZED)],
                pytest.raises(RuntimeError, match="requires authorization"),
                None,
                id="double-401-retries-only-once",
            ),
        ],
    )
    async def test_401_recovery(
        self, mock_http, on_auth, extra_responses, expected, check_token
    ):
        client = _legacy_client(
            mock_http,
            _make_response({}, status=HTTPStatus.UNAUTHORIZED),
            *extra_responses,
            on_auth=on_auth,
        )
        async with client:
            with expected:
                await client._rpc("tools/list")
            if check_token is not None:
                assert client.token == check_token

    async def test_401_async_on_auth(self, mock_http):
        expired = _make_http_error(HTTPStatus.UNAUTHORIZED)

        async def _async_auth(_transport):
            expired.__aexit__.assert_awaited_once()
            return "async-token"

        client = _legacy_client(
            mock_http,
            expired,
            _make_response(_jsonrpc_result({"tools": []})),
            on_auth=_async_auth,
        )
        async with client:
            await client._rpc("tools/list")
            assert client.token == "async-token"


# McpStdio


_STDIO_SERVER_SCRIPT = """\
import asyncio
from mcp.server.mcpserver import Context, MCPServer

server = MCPServer("test-stdio")

@server.tool()
def greet(name: str) -> str:
    \"\"\"Greet someone by name.\"\"\"
    return f"Hello, {name}!"

@server.tool()
def add(a: int, b: int) -> int:
    \"\"\"Add two numbers.\"\"\"
    return a + b

@server.tool()
async def slow(seconds: float) -> str:
    \"\"\"Sleep for `seconds` seconds, then return.\"\"\"
    await asyncio.sleep(seconds)
    return "woke up"

@server.tool()
async def ping_client(ctx: Context) -> str:
    \"\"\"Ping the client, then return.\"\"\"
    await ctx.session.send_ping()
    return "pinged"

if __name__ == "__main__":
    server.run(transport="stdio")
"""


# A stdio server that also writes a lot to stderr — used to verify the
# drain task keeps the pipe clear. Without the drain, a server writing
# more than ~64KB to stderr before responding would block forever.
_STDIO_NOISY_SERVER_SCRIPT = """\
import sys
from mcp.server.mcpserver import MCPServer

# Write enough bytes to overflow the default 64KB stderr pipe buffer
# before the MCP initialization handshake runs.
sys.stderr.write("x" * 200_000 + "\\n")
sys.stderr.flush()

server = MCPServer("noisy-stdio")

@server.tool()
def ping() -> str:
    \"\"\"Simple ping tool.\"\"\"
    return "pong"

if __name__ == "__main__":
    server.run(transport="stdio")
"""


_STDIO_PROGRESS_SERVER_SCRIPT = """\
from mcp.server.mcpserver import Context, MCPServer

server = MCPServer("progress-stdio")

@server.tool()
async def work(ctx: Context) -> str:
    \"\"\"Report progress, then return.\"\"\"
    await ctx.report_progress(1, 2, "half")
    return "done"

if __name__ == "__main__":
    server.run(transport="stdio")
"""


class TestMcpStdio:
    async def test_progress_reaches_callback(self):
        """Regression: no progressToken was sent, so servers never reported progress."""
        events: list[ProgressEvent] = []
        async with McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_PROGRESS_SERVER_SCRIPT],
            on_progress=events.append,
        ) as client:
            await client.tools[0].handler({})
        assert len(events) == 1
        assert events[0].get("progress") == 1
        assert events[0].get("total") == 2

    async def test_cancelled_rpc_sends_cancel_notification(self):
        client = McpStdio(command="anything")
        sent: list[dict] = []

        async def fake_send(msg):
            sent.append(dict(msg))

        client._send = fake_send
        task = asyncio.create_task(client._rpc("tools/call", {"name": "x"}))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [m["method"] for m in sent] == ["tools/call", "notifications/cancelled"]
        assert sent[1]["params"]["requestId"] == sent[0]["id"]
        assert not client._pending

    def test_repr_hides_env(self):
        secret = "sk-stdio-dummy-0001"
        transport = McpStdio(command="mcp-server", env={"MCP_SECRET": secret})
        assert secret not in repr(transport)

    async def test_list_tools_and_tool_defs(self):
        async with McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_SERVER_SCRIPT],
        ) as client:
            names = {t.name for t in client.tools}
            assert names == {"greet", "add", "slow", "ping_client"}
            for tool in client.tools:
                td = tool.to_tool_def()
                assert td["name"] == tool.name
                assert td["parameters"]["type"] == "object"

    @pytest.mark.parametrize(
        "tool_name, args, expected_text",
        [
            pytest.param(
                "greet",
                {"name": "World"},
                "Hello, World!",
                id="greet_tool",
            ),
            pytest.param("add", {"a": 3, "b": 4}, "7", id="add_tool"),
            pytest.param("ping_client", {}, "pinged", id="server_pings_client"),
        ],
    )
    async def test_call_tool_returns_content(
        self,
        tool_name: str,
        args: dict[str, int | str],
        expected_text: str,
    ) -> None:
        async with McpStdio(
            mode="legacy",
            command=sys.executable,
            args=["-c", _STDIO_SERVER_SCRIPT],
        ) as client:
            tool = next(t for t in client.tools if t.name == tool_name)
            async with asyncio.timeout(5):
                result = await tool.handler(args)
            assert any(expected_text in c["text"] for c in result["content"])

    async def test_cancelled_rpc_does_not_kill_reader(self):
        """Cancelling one in-flight RPC must not wedge the whole session.

        Regression: the cancelled future used to stay in `_pending`; when
        the late response arrived, the reader's `fut.set_result()` raised
        `InvalidStateError` and crashed the reader task, so subsequent
        tool calls would hang forever.
        """
        async with McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_SERVER_SCRIPT],
        ) as client:
            slow = next(t for t in client.tools if t.name == "slow")
            greet = next(t for t in client.tools if t.name == "greet")

            # Kick off a slow call and cancel it after a short delay.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(slow.handler({"seconds": 5}), timeout=0.2)

            # Give the late response a chance to arrive on the reader.
            await asyncio.sleep(0.1)

            # Reader must still be alive and able to service new calls.
            assert client._reader_task is not None
            assert not client._reader_task.done()
            result = await greet.handler({"name": "alive"})
            assert any("Hello, alive!" in c["text"] for c in result["content"])

    async def test_noisy_stderr_does_not_block_init(self):
        """A server that floods stderr must not deadlock on the pipe buffer.

        Regression: stderr was piped but never read, so any server writing
        more than ~64KB to stderr would block at its next write, wedging
        the MCP init handshake forever.
        """
        async with McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_NOISY_SERVER_SCRIPT],
        ) as client:
            assert any(t.name == "ping" for t in client.tools)
            ping_tool = next(t for t in client.tools if t.name == "ping")
            result = await ping_tool.handler({})
            assert any("pong" in c["text"] for c in result["content"])

    async def test_refresh_tools_mutates_in_place(self):
        """Stdio transport also refreshes its tool list in place."""
        async with McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_SERVER_SCRIPT],
        ) as client:
            tools_ref = client.tools  # reference captured before refresh
            original_names = {t.name for t in tools_ref}

            # Swap in a fake result to force a difference we can observe.
            async def fake_refresh() -> None:
                client._tools[:] = _build_tools(
                    [
                        {
                            "name": "refreshed_tool",
                            "description": "Added after refresh",
                            "inputSchema": {"type": "object", "properties": {}},
                        },
                    ],
                    client._call,
                )

            await fake_refresh()
            assert tools_ref is client.tools  # same list object
            assert [t.name for t in tools_ref] == ["refreshed_tool"]
            assert original_names != {"refreshed_tool"}

    async def test_reentry_after_exit(self):
        """Regression: `__aexit__` left `_process` populated, so `is_open`
        stayed True after the first exit. Re-using the same instance in a
        second `async with` raised "already open", and passing the
        post-exit instance into `AgentSession` (which checks `is_open`)
        made the session skip re-initialization and then issue tool calls
        against a dead subprocess.
        """
        client = McpStdio(
            command=sys.executable,
            args=["-c", _STDIO_SERVER_SCRIPT],
        )
        async with client:
            assert client.is_open
            assert {t.name for t in client.tools} == {
                "greet",
                "add",
                "slow",
                "ping_client",
            }
        assert not client.is_open
        assert client._process is None
        assert client._reader_task is None
        assert client._stderr_task is None
        # Same instance must be re-enterable end-to-end (new subprocess,
        # fresh reader, working tool call).
        async with client:
            assert client.is_open
            greet = next(t for t in client.tools if t.name == "greet")
            result = await greet.handler({"name": "again"})
            assert any("Hello, again!" in c["text"] for c in result["content"])
        assert not client.is_open

    async def test_aexit_reaps_process_after_sigkill(self):
        """Regression: after `kill()`, `__aexit__` used to clear `_process`
        without awaiting `wait()`. POSIX requires the parent to call
        `wait()` to reap the zombie — without it, every wedged child
        becomes a defunct process the parent never collects, and
        recycling stdio transports leaks them. We mock the process so
        the SIGKILL path runs deterministically: `wait()` raises
        `TimeoutError` directly (so `asyncio.wait_for` re-raises it
        immediately, no real 2 s sleeps) until `kill()` is called.
        """
        wait_calls = {"count": 0}
        kill_called = {"value": False}

        async def fake_wait():
            wait_calls["count"] += 1
            if not kill_called["value"]:
                # `wait_for` propagates exceptions from the inner coro,
                # so raising TimeoutError here looks identical to the
                # real timeout firing — but instantly.
                raise asyncio.TimeoutError()
            return 0

        proc = MagicMock()
        proc.wait = fake_wait
        proc.terminate = MagicMock()
        proc.kill = MagicMock(side_effect=lambda: kill_called.update(value=True))

        client = McpStdio(command="anything", args=[])
        client._process = proc
        # Pretend the reader/stderr tasks were never created so
        # __aexit__'s task-cleanup branches no-op.
        client._reader_task = None
        client._stderr_task = None

        await client.__aexit__()

        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        # Three wait_for(wait()) calls: clean exit, post-terminate,
        # post-kill. The third one MUST happen — it's the regression.
        assert wait_calls["count"] == 3
        # And state must be reset just like a normal exit.
        assert client._process is None

    async def test_aenter_cleans_up_on_failed_initialize(self):
        """Regression: a server that crashes during the MCP handshake used
        to leave the child process and the reader/stderr tasks running.
        `__aexit__` would never run because `__aenter__` was raising,
        so `_process`/`_reader_task`/`_stderr_task` stayed populated and
        `is_open` stayed True on a transport that never actually
        initialized — leaking subprocesses across retries.
        """
        # Server that exits immediately so `_initialize` cannot complete.
        bad_script = "import sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n"
        client = McpStdio(command=sys.executable, args=["-c", bad_script])

        with pytest.raises(Exception):
            await client.__aenter__()

        # State must be fully reset just like a clean `__aexit__` leaves it.
        assert not client.is_open
        assert client._process is None
        assert client._reader_task is None
        assert client._stderr_task is None
