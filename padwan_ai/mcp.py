import asyncio
import contextlib
import enum
import functools
import inspect
import os.path
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from importlib.metadata import version as _pkg_version
from typing import (
    Any,
    Literal,
    NotRequired,
    Protocol,
    Self,
    TypedDict,
    runtime_checkable,
)
from urllib.parse import urlparse

import niquests
from urllib3 import Timeout
from urllib3.exceptions import ProtocolError

from ._base import _SseExtension, to_sse_url as _to_sse_url
from ._json import (
    dumps as _json_dumps,
    dumps_bytes as _json_dumps_bytes,
    loads as _json_loads,
    loads_body as _json_loads_body,
)
from ._mcp_headers import HeaderMap, header_map, header_value, param_headers
from ._mcp_stdio import read_lines, server_environment
from .logs import log
from .models import ToolDefinition

__version__ = _pkg_version("padwan-ai")

__all__ = (
    "McpStdio",
    "McpStreamable",
    "McpTool",
    "McpTransport",
    "OnAuth",
    "ProgressEvent",
)

type OnAuth = Callable[["McpStreamable"], str | Awaitable[str]]

_JSONRPC = "2.0"
_METHOD_NOT_FOUND = -32601
_PROTOCOL_VERSION = "2025-11-25"
_HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", _PROTOCOL_VERSION)
_MODERN_VERSION = "2026-07-28"
# spec: every client POST, notifications included, accepts both reply formats
_ACCEPT_POST = "application/json, text/event-stream"
_MAX_LISTEN_RETRIES = 5
_DEFAULT_RETRY_MS = 3_000
# no read timeout: the notification stream idles by design
_LISTEN_TIMEOUT = Timeout(connect=30, read=None)
_CANCEL_TIMEOUT_S = 1.0


class _Notification(enum.StrEnum):
    TOOLS_CHANGED = "notifications/tools/list_changed"
    PROGRESS = "notifications/progress"
    INITIALIZED = "notifications/initialized"
    CANCELLED = "notifications/cancelled"


type _RpcMethod = Literal[
    "server/discover",
    "subscriptions/listen",
    "initialize",
    "tools/list",
    "tools/call",
    "ping",
]


class ProgressEvent(TypedDict):
    """Progress notification from an MCP server."""

    progressToken: str | int
    progress: float
    total: NotRequired[float]
    message: NotRequired[str]


class _JsonRpcNotification(TypedDict):
    jsonrpc: str
    method: str
    params: NotRequired[Mapping[str, Any]]


class _JsonRpcRequest(_JsonRpcNotification):
    id: str


class _JsonRpcError(TypedDict):
    code: int
    message: str


class _JsonRpcResult(TypedDict):
    jsonrpc: str
    id: str | int
    result: dict[str, Any]


class _JsonRpcErrorReply(TypedDict):
    jsonrpc: str
    id: str | int
    error: _JsonRpcError


type _JsonRpcReply = _JsonRpcResult | _JsonRpcErrorReply
type _JsonRpcOutgoing = _JsonRpcNotification | _JsonRpcRequest | _JsonRpcReply


class _RequestMeta(TypedDict):
    progressToken: str


class _ToolCallParams(TypedDict):
    name: str
    arguments: dict[str, Any]
    _meta: NotRequired[_RequestMeta]


@dataclass
class McpTool:
    """A single MCP-compatible tool with name, schema, and async handler."""

    name: str
    description: str
    input_schema: dict[str, Any]
    """JSON Schema describing the tool's expected parameters. Corresponds to
    the ``inputSchema`` field in the MCP wire protocol (camelCase on the wire,
    snake_case here)."""
    handler: Callable[[dict[str, Any]], Any] = field(
        repr=False, default=lambda args: args
    )
    """Async callable invoked when the LLM requests this tool. Receives the
    parsed arguments dict and should return the tool result. Defaults to an
    identity function (pass-through), useful when only the schema matters."""

    output_schema: dict[str, Any] | None = field(default=None, kw_only=True)
    """Schema for structured content returned by a discovered tool."""

    def to_tool_def(self) -> ToolDefinition:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.input_schema,
        }


@runtime_checkable
class McpTransport(Protocol):
    """Structural interface satisfied by `McpStreamable` and `McpStdio`.

    An MCP transport exposes a `tools` property (a list refreshed in place
    on `notifications/tools/list_changed`), an `is_open` property so callers
    can detect an already-entered instance, and is usable as an async
    context manager so its session can be initialized on entry and torn
    down on exit.

    `name_prefix` lets the caller pin a stable, human-readable namespace
    for tools coming from this transport (e.g. ``"weather"`` produces
    ``weather__forecast``). When ``None``, `auto_prefix` exposes a
    fallback derived from the transport's identity (URL host for
    streamable, ``args[0]``/command basename for stdio) — `AgentSession`
    only applies it when an actual collision is detected, so
    single-transport setups keep clean bare names.

    `label` is a human-readable identifier for display purposes
    (notifications, logs, UI). Unlike `auto_prefix`, it is not
    regex-sanitized and preserves the original form the caller
    configured — a full URL for streamable, a full command line for
    stdio.
    """

    name_prefix: str | None

    @property
    def tools(self) -> list[McpTool]: ...
    @property
    def is_open(self) -> bool: ...
    @property
    def auto_prefix(self) -> str: ...
    @property
    def label(self) -> str: ...
    async def __aenter__(self) -> "McpTransport": ...
    async def __aexit__(self, *args: object) -> None: ...
    async def ping(self) -> None: ...


# Shared helpers


def _sanitize_prefix(s: str) -> str:
    """Make a string safe for use as a function-name prefix.

    Provider function-name regexes (OpenAI, Gemini, Anthropic) only allow
    `[a-zA-Z0-9_-]`. Replace anything else with underscore, collapse runs,
    and never return empty (fall back to ``"mcp"``).
    """
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", s).strip("_")
    return cleaned or "mcp"


type _ToolResult = dict[str, Any]
type _ToolCaller = Callable[[str, dict[str, Any]], Awaitable[_ToolResult]]


def _output_validator(
    name: str, schema: dict[str, Any]
) -> Callable[[_ToolResult], None]:
    try:
        from jsonschema.exceptions import SchemaError, ValidationError
        from jsonschema.validators import validator_for
        from referencing import Registry
        from referencing.exceptions import Unresolvable
    except ImportError as exc:
        raise RuntimeError(
            f"Install jsonschema to validate the output of MCP tool {name!r}"
        ) from exc

    if not isinstance(schema, dict):
        raise RuntimeError(f"Invalid output schema for MCP tool {name!r}")
    try:
        cls = validator_for(schema)
        cls.check_schema(schema)
    except (SchemaError, TypeError) as exc:
        raise RuntimeError(f"Invalid output schema for MCP tool {name!r}") from exc
    # A server-provided schema must never fetch remote references.
    validator = cls(schema, registry=Registry())

    def validate(result: _ToolResult) -> None:
        if result.get("isError"):
            return
        if "structuredContent" not in result:
            raise RuntimeError(f"MCP tool {name!r} did not return structured content")
        try:
            validator.validate(result["structuredContent"])
        except (ValidationError, Unresolvable) as exc:
            raise RuntimeError(
                f"Invalid structured content from MCP tool {name!r}"
            ) from exc

    return validate


def _tool_handler(
    name: str, schema: dict[str, Any] | None, call: _ToolCaller
) -> Callable[[dict[str, Any]], Awaitable[_ToolResult]]:
    validate: Callable[[_ToolResult], None] | None = None

    async def invoke(arguments: dict[str, Any]) -> _ToolResult:
        nonlocal validate
        if schema is not None and validate is None:
            validate = _output_validator(name, schema)
        result = await call(name, arguments)
        if validate is not None:
            validate(result)
        return result

    return invoke


def _build_tools(
    raw_tools: list[dict[str, Any]],
    call_fn: _ToolCaller,
    name_prefix: str | None = None,
) -> list[McpTool]:
    """Build McpTool list from a tools/list result.

    When `name_prefix` is not ``None``, every tool's public name becomes
    ``f"{name_prefix}__{wire_name}"`` while the handler stays bound to
    the underlying wire name. Lets a caller expose a transport's tools
    under a stable namespace without confusing the dispatch path.
    """
    return [
        McpTool(
            name=(
                f"{name_prefix}__{t['name']}" if name_prefix is not None else t["name"]
            ),
            description=t.get("description") or "",
            input_schema=t.get("inputSchema") or {"type": "object", "properties": {}},
            output_schema=t.get("outputSchema"),
            handler=_tool_handler(t["name"], t.get("outputSchema"), call_fn),
        )
        for t in raw_tools
    ]


@dataclass
class _SseCursor:
    """Track resumption metadata for a single SSE stream."""

    last_event_id: str | None = None
    retry_ms: int = _DEFAULT_RETRY_MS

    async def messages(
        self, response: niquests.AsyncResponse
    ) -> AsyncGenerator[dict[str, Any]]:
        ext = response.extension
        if ext is None:
            raise RuntimeError("SSE extension not available on response")
        while not ext.closed:
            try:
                event = await ext.next_payload()
            except (OSError, ProtocolError):
                if not self.last_event_id:
                    raise
                return
            if event is None:
                return
            self.last_event_id = event.id or None
            if event.retry is not None and event.retry >= 0:
                self.retry_ms = event.retry
            if not event.data:
                continue
            try:
                data = _json_loads(event.data)
            except ValueError:
                log.warning("MCP: ignoring malformed SSE event")
                continue
            if isinstance(data, dict):
                yield data


def _mcp_headers(
    accept: str = "application/json",
    session_id: str | None = None,
    token: str | None = None,
    protocol_version: str | None = None,
) -> dict[str, str]:
    """Build MCP HTTP headers with optional session ID, bearer token and protocol version."""
    h = {"Content-Type": "application/json", "Accept": accept}
    if protocol_version:
        h["MCP-Protocol-Version"] = protocol_version
    if session_id:
        h["MCP-Session-Id"] = session_id
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _call_params(
    name: str, args: dict[str, Any], *, with_progress: bool
) -> _ToolCallParams:
    """Build `tools/call` params, optionally requesting progress notifications."""
    params: _ToolCallParams = {"name": name, "arguments": args}
    if with_progress:
        params["_meta"] = {"progressToken": uuid.uuid4().hex}
    return params


def _is_request(msg: Mapping[str, Any]) -> bool:
    """True for a request from the server, which needs a reply."""
    return "method" in msg and "id" in msg


def _reply_to(request: Mapping[str, Any]) -> _JsonRpcReply:
    """Acknowledge pings and reject unsupported server requests."""
    # we declare no client capabilities, so ping is the only request a server may send
    if request["method"] == "ping":
        return {"jsonrpc": _JSONRPC, "id": request["id"], "result": {}}
    return {
        "jsonrpc": _JSONRPC,
        "id": request["id"],
        "error": {
            "code": _METHOD_NOT_FOUND,
            "message": f"Method not found: {request['method']}",
        },
    }


async def _list_tools(
    rpc: Callable[[_RpcMethod, Mapping[str, Any] | None], Awaitable[Any]],
) -> list[dict[str, Any]]:
    """Fetch every page of `tools/list`."""
    tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    params: dict[str, Any] | None = None
    while True:
        result = await rpc("tools/list", params)
        page = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(page, list) or not all(
            isinstance(tool, dict) and isinstance(tool.get("name"), str)
            for tool in page
        ):
            raise RuntimeError("Invalid MCP tools/list response")
        tools.extend(page)
        cursor = result.get("nextCursor")
        if cursor is None:
            return tools
        if not isinstance(cursor, str) or cursor in seen:
            raise RuntimeError("Invalid or repeated MCP tools/list cursor")
        seen.add(cursor)
        params = {"cursor": cursor}


@contextlib.asynccontextmanager
async def _cancel_on_abort(
    cancel: Callable[[str, str | None], Awaitable[None]],
    request_id: str,
    method: _RpcMethod,
) -> AsyncGenerator[None]:
    """On task cancel, send `notifications/cancelled` (best-effort, 1s cap), then re-raise."""
    try:
        yield
    except asyncio.CancelledError:
        # spec: initialize must not be cancelled
        if method in ("initialize", "server/discover"):
            raise
        try:
            await asyncio.wait_for(
                cancel(request_id, "client cancelled"), _CANCEL_TIMEOUT_S
            )
        except Exception:
            log.warning("MCP: failed to send cancellation for %s", request_id)
        raise


async def _cancel_task(task: asyncio.Task[None] | None) -> None:
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class _RpcError(RuntimeError):
    def __init__(self, error: Mapping[str, Any]) -> None:
        self.code = error.get("code")
        self.data = error.get("data")
        super().__init__(f"MCP error {self.code}: {error.get('message')}")

    @property
    def supported_versions(self) -> list[str] | None:
        if (
            self.code == -32022
            and isinstance(self.data, dict)
            and isinstance(self.data.get("requested"), str)
        ):
            versions = self.data.get("supported")
            if isinstance(versions, list) and all(isinstance(v, str) for v in versions):
                return versions
        return None


def _rpc_result(data: dict[str, Any], request_id: str) -> Any:
    if not isinstance(data, dict) or data.get("id") != request_id:
        raise RuntimeError("MCP response ID does not match the request")
    if "error" in data:
        if not isinstance(data["error"], dict):
            raise RuntimeError("Invalid MCP response error")
        raise _RpcError(data["error"])
    if "result" not in data:
        raise RuntimeError("Missing MCP response result")
    return data["result"]


class _McpClient(ABC):
    """Tool discovery and protocol negotiation shared by both transports."""

    mode: Literal["auto", "legacy"]
    client_name: str
    client_version: str
    name_prefix: str | None
    on_progress: Callable[[ProgressEvent], Any] | None
    _tools: list[McpTool]
    _param_headers: dict[str, HeaderMap]
    _protocol_version: str | None = None
    _subscription: asyncio.Task[None] | None = None

    @property
    def protocol_version(self) -> str | None:
        """Negotiated revision, or None outside a session."""
        return self._protocol_version

    @property
    def _modern(self) -> bool:
        return self._protocol_version == _MODERN_VERSION

    @abstractmethod
    async def _rpc(
        self, method: _RpcMethod, params: Mapping[str, Any] | None = None
    ) -> Any: ...

    @abstractmethod
    async def _notify(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> None: ...

    def _request(
        self, rid: str, method: _RpcMethod, params: Mapping[str, Any] | None
    ) -> _JsonRpcRequest:
        request: _JsonRpcRequest = {"jsonrpc": _JSONRPC, "id": rid, "method": method}
        if self._modern or method == "server/discover":
            values = dict(params or {})
            values["_meta"] = {
                **values.get("_meta", {}),
                "io.modelcontextprotocol/protocolVersion": _MODERN_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": self._client_info(),
            }
            request["params"] = values
        elif params is not None:
            request["params"] = params
        return request

    def _client_info(self) -> dict[str, str]:
        return {"name": self.client_name, "version": self.client_version}

    async def _discover(
        self, *, allow_retry: bool
    ) -> dict[str, Any] | Literal["retry"] | None:
        """Return modern capabilities, a retry directive or None for a legacy peer."""
        try:
            async with asyncio.timeout(10):
                result = await self._rpc("server/discover")
        except TimeoutError:
            return None
        except _RpcError as exc:
            versions = exc.supported_versions
            if versions is not None:
                if allow_retry and _MODERN_VERSION in versions:
                    return "retry"
                if not any(v in versions for v in _HANDSHAKE_VERSIONS):
                    raise
            return None
        if not isinstance(result, dict):
            return None
        versions = result.get("supportedVersions")
        capabilities = result.get("capabilities")
        if (
            isinstance(versions, list)
            and all(isinstance(v, str) for v in versions)
            and _MODERN_VERSION in versions
            and isinstance(capabilities, dict)
            and isinstance(capabilities.get("tools") or {}, dict)
        ):
            return capabilities
        return None

    async def _initialize(self) -> None:
        if self.mode == "legacy":
            await self._initialize_legacy()
            return
        if self.mode != "auto":
            raise ValueError("MCP mode must be 'auto' or 'legacy'")
        for allow_retry in (True, False):
            capabilities = await self._discover(allow_retry=allow_retry)
            if capabilities == "retry":
                continue
            if capabilities is not None:
                self._protocol_version = _MODERN_VERSION
                if (capabilities.get("tools") or {}).get("listChanged"):
                    self._subscription = asyncio.create_task(self._subscribe())
                return
            if await self._initialize_legacy(allow_retry=allow_retry):
                return

    async def _initialize_legacy(self, *, allow_retry: bool = False) -> bool:
        """Return False if a slow discovery already selected the modern protocol."""
        try:
            result = await self._rpc(
                "initialize",
                {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": self._client_info(),
                },
            )
        except _RpcError as exc:
            if allow_retry and _MODERN_VERSION in (exc.supported_versions or []):
                return False
            raise
        version = result.get("protocolVersion") if isinstance(result, dict) else None
        if version not in _HANDSHAKE_VERSIONS:
            raise RuntimeError(f"Unsupported MCP protocol version: {version!r}")
        self._protocol_version = version
        await self._notify(_Notification.INITIALIZED)
        return True

    async def _subscribe(self) -> None:
        try:
            await self._rpc(
                "subscriptions/listen", {"notifications": {"toolsListChanged": True}}
            )
        except Exception:
            log.warning("MCP tool subscription stopped", exc_info=True)

    async def _stop_subscription(self) -> None:
        await _cancel_task(self._subscription)
        self._subscription = None

    @property
    def tools(self) -> list[McpTool]:
        return self._tools

    async def _refresh_tools(self) -> None:
        accepted: list[dict[str, Any]] = []
        mappings: dict[str, HeaderMap] = {}
        for tool in await _list_tools(self._rpc):
            if self._modern:
                try:
                    mapping = header_map(tool.get("inputSchema") or {})
                except ValueError as exc:
                    log.warning("MCP: ignoring tool %s: %s", tool["name"], exc)
                    continue
                if mapping:
                    mappings[tool["name"]] = mapping
            accepted.append(tool)
        # Keep references held by AgentSession valid across refreshes.
        self._tools[:] = _build_tools(accepted, self._call, self.name_prefix)
        self._param_headers = mappings

    async def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await self._rpc(
            "tools/call",
            _call_params(name, args, with_progress=self.on_progress is not None),
        )
        if not isinstance(result, dict):
            raise RuntimeError(f"Invalid response from MCP tool {name!r}")
        if result.get("resultType", "complete") != "complete":
            raise RuntimeError(f"Unsupported MCP tool result: {result['resultType']}")
        return result

    async def ping(self) -> None:
        """Check liveness with discovery on stateless servers and ping on legacy ones."""
        await self._rpc("server/discover" if self._modern else "ping")

    async def cancel(self, request_id: str, reason: str | None = None) -> None:
        """Ask the server to cancel an outstanding request."""
        params: dict[str, Any] = {"requestId": request_id}
        if reason is not None:
            params["reason"] = reason
        await self._notify(_Notification.CANCELLED, params)


# Streamable HTTP


def _http_url(url: str) -> str:
    """Compare SSE and HTTP origins using the underlying transport scheme."""
    scheme, _, rest = url.partition("://")
    if scheme in ("http", "https"):
        return url
    protocol, _, implementation = scheme.partition("+")
    if (
        protocol not in _SseExtension.supported_schemes()
        or implementation != _SseExtension.implementation()
    ):
        raise RuntimeError("Unsupported MCP redirect scheme")
    return f"{_SseExtension.scheme_to_http_scheme(protocol)}://{rest}"


class _McpSession(niquests.AsyncSession):
    """Apply MCP redirect rules to every request, including listener and cleanup."""

    def __init__(self) -> None:
        super().__init__(
            json_encoder=_json_dumps_bytes, timeout=Timeout(connect=30, read=300)
        )

    def should_strip_auth(self, old_url: str, new_url: str) -> bool:
        return super().should_strip_auth(_http_url(old_url), _http_url(new_url))

    def rebuild_method(
        self, prepared_request: niquests.PreparedRequest, response: niquests.Response
    ) -> None:
        method = prepared_request.method
        super().rebuild_method(prepared_request, response)
        source, target = response.url, prepared_request.url
        if not source or not target or prepared_request.method != method:
            raise RuntimeError("MCP redirect would change the request method")
        userinfo = urlparse(target).netloc.rpartition("@")[0]
        if self.should_strip_auth(source, target) or (
            userinfo and userinfo != urlparse(source).netloc.rpartition("@")[0]
        ):
            raise RuntimeError("MCP redirect would change the origin or credentials")
        # Absolute HTTP redirects would otherwise lose the SSE extension.
        if _http_url(source) != source:
            prepared_request.url = _to_sse_url(_http_url(target))


@dataclass
class McpStreamable(_McpClient):
    """Streamable HTTP client with discovery and legacy session support."""

    url: str
    token: str | None = field(default=None, repr=False)
    on_progress: Callable[[ProgressEvent], Any] | None = None
    on_auth: OnAuth | None = None
    """Called on HTTP 401 to obtain a fresh token. Receives the transport
    instance; must return a bearer token string or raise to abort.
    When ``None`` (default), 401 raises ``RuntimeError``."""
    client_name: str = "padwan-ai"
    client_version: str = __version__
    name_prefix: str | None = None
    """Optional namespace for this transport's tools. When set, every
    discovered tool is renamed to ``f"{name_prefix}__{wire_name}"`` so
    multiple transports can coexist without colliding. Leave as ``None``
    to use bare wire names; `AgentSession` will fall back to `auto_prefix`
    if (and only if) it detects a collision at runtime."""
    mode: Literal["auto", "legacy"] = field(default="auto", kw_only=True)
    _otel_mcp_session_start: float | None = field(
        init=False, default=None, repr=False, compare=False
    )
    _tools: list[McpTool] = field(init=False, default_factory=list)
    _http: niquests.AsyncSession = field(init=False, default_factory=_McpSession)
    _param_headers: dict[str, HeaderMap] = field(
        init=False, default_factory=dict, repr=False
    )
    _session_id: str | None = field(init=False, default=None)
    _bg_task: asyncio.Task[None] | None = field(init=False, default=None)
    _listener: _SseCursor = field(init=False, default_factory=_SseCursor)

    @functools.cached_property
    def _sse_url(self) -> str:
        return _to_sse_url(self.url)

    @property
    def is_open(self) -> bool:
        """True once negotiation has completed."""
        return self._protocol_version is not None

    @property
    def auto_prefix(self) -> str:
        """Fallback prefix derived from the URL host (e.g.
        ``mcp.data.gouv.fr`` → ``mcp_data_gouv_fr``). Only used by
        `AgentSession` when a collision forces disambiguation."""
        host = urlparse(self.url).hostname or "mcp"
        return _sanitize_prefix(host)

    @property
    def label(self) -> str:
        """Human-readable identifier for display; returns the configured URL."""
        return self.url

    async def __aenter__(self) -> Self:
        if self.is_open:
            raise RuntimeError(
                "McpStreamable is already open; re-entering is not supported"
            )
        try:
            await self._initialize()
            await self._refresh_tools()
            if not self._modern:
                self._bg_task = asyncio.create_task(self._listen())
        except BaseException:
            # Failed context entry skips __aexit__ and can leave a session open.
            try:
                await self.__aexit__(None, None, None)
            except Exception:
                log.exception("MCP cleanup after failed startup raised")
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        try:
            await self._stop_subscription()
            await self._stop_listener()

            if self._session_id:
                await self._http.delete(self.url, headers=self._headers())
        except Exception:
            log.warning("MCP session cleanup failed", exc_info=True)
            raise
        finally:
            await self._http.close()
            # Reset state so the same instance can be re-entered in a
            # fresh `async with` block. `is_open` must flip back to False
            # so callers (e.g. AgentSession.__aenter__) treat this as a
            # brand-new transport on the next entry.
            self._param_headers.clear()
            self._session_id = None
            self._protocol_version = None
            self._listener = _SseCursor()
            self._http = _McpSession()

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        return _mcp_headers(
            accept, self._session_id, self.token, self._protocol_version
        )

    async def _post(self, payload: _JsonRpcOutgoing) -> niquests.AsyncResponse:
        headers = self._headers(accept=_ACCEPT_POST)
        method = payload.get("method")
        if isinstance(method, str) and (self._modern or method == "server/discover"):
            headers["MCP-Protocol-Version"] = _MODERN_VERSION
            headers["Mcp-Method"] = method
            if method == "tools/call":
                name = payload.get("params", {}).get("name")
                if not isinstance(name, str):
                    raise ValueError("Missing MCP tool name")
                headers["Mcp-Name"] = header_value(name)
                if mapping := self._param_headers.get(name):
                    arguments = payload.get("params", {}).get("arguments", {})
                    headers.update(param_headers(mapping, arguments))
        return await self._http.post(
            self._sse_url,
            json=payload,
            headers=headers,
            stream=True,
            timeout=_LISTEN_TIMEOUT
            if payload.get("method") == "subscriptions/listen"
            else None,
        )

    def _dispatch_progress(self, params: ProgressEvent) -> None:
        if self.on_progress is not None:
            self.on_progress(params)

    async def _on_server_message(self, msg: dict[str, Any]) -> None:
        """Answer a server request, or act on a server notification."""
        method = msg.get("method")
        if _is_request(msg):
            if self._modern:
                return
            try:
                await self._send(_reply_to(msg))
            except Exception:
                log.warning("MCP: failed to answer server %s", method, exc_info=True)
        elif method == _Notification.TOOLS_CHANGED:
            await self._refresh_tools()
        elif method == _Notification.PROGRESS and msg.get("params"):
            self._dispatch_progress(msg["params"])

    async def _rpc(
        self,
        method: _RpcMethod,
        params: Mapping[str, Any] | None = None,
        *,
        _reinit: bool = True,
        _reauth: bool = True,
    ) -> Any:
        """POST a JSON-RPC request and return the result.

        Handles both JSON and SSE response formats. On 401 with an
        ``on_auth`` callback, refreshes the token and retries once. On 404
        with an active session, re-initializes once and retries (per spec).
        """
        req_id = uuid.uuid4().hex
        payload = self._request(req_id, method, params)
        async with _cancel_on_abort(self.cancel, req_id, method):
            r = await self._post(payload)
        async with r:
            if r.status_code == HTTPStatus.UNAUTHORIZED:
                if self.on_auth is not None and _reauth:
                    token = self.on_auth(self)
                    if inspect.isawaitable(token):
                        token = await token
                    self.token = token
                    return await self._rpc(
                        method, params, _reinit=_reinit, _reauth=False
                    )
                raise RuntimeError("MCP server requires authorization (HTTP 401)")
            if r.status_code == HTTPStatus.NOT_FOUND and self._session_id and _reinit:
                was_listening = self._bg_task is not None
                await self._stop_listener()
                self._session_id = None
                self._protocol_version = None
                self._listener = _SseCursor()
                await self._initialize_legacy()
                if was_listening:
                    self._bg_task = asyncio.create_task(self._listen())

                return await self._rpc(method, params, _reinit=False, _reauth=_reauth)
            ct = r.headers.get("content-type", "").lower()
            if r.status_code == HTTPStatus.ACCEPTED:
                raise _RpcError(
                    {"code": -32600, "message": "No response to MCP request"}
                )
            if r.status_code is not None and r.status_code >= HTTPStatus.BAD_REQUEST:
                if "application/json" in ct:
                    with contextlib.suppress(ValueError):
                        body = _json_loads_body(await r.content)
                        if isinstance(body, dict) and isinstance(
                            body.get("error"), dict
                        ):
                            raise _RpcError(body["error"])
                if (
                    method == "server/discover"
                    and r.status_code < HTTPStatus.INTERNAL_SERVER_ERROR
                ):
                    raise _RpcError(
                        {"code": r.status_code, "message": "Discovery rejected"}
                    )
            r.raise_for_status()
            if method == "initialize":
                self._session_id = r.headers.get("MCP-Session-Id")
            async with _cancel_on_abort(self.cancel, req_id, method):
                if "text/event-stream" in ct:
                    return await self._read_sse_response(r, req_id, method)
                data: dict[str, Any] = _json_loads_body(await r.content)
        return _rpc_result(data, req_id)

    async def _read_sse_response(
        self, response: niquests.AsyncResponse, request_id: str, method: _RpcMethod
    ) -> Any:
        """Resume only the interrupted legacy POST, never the notification listener."""
        cursor = _SseCursor()
        listener = self._listener
        for attempt in range(_MAX_LISTEN_RETRIES + 1):
            if attempt:
                await asyncio.sleep(cursor.retry_ms / 1000)
                if self._listener is not listener or not cursor.last_event_id:
                    break
                headers = self._headers(accept="text/event-stream")
                headers["Last-Event-ID"] = cursor.last_event_id
                response = await self._http.get(
                    self._sse_url, headers=headers, stream=True
                )
            async with response if attempt else contextlib.nullcontext(response):
                response.raise_for_status()
                async for data in cursor.messages(response):
                    if "result" in data or "error" in data:
                        return _rpc_result(data, request_id)
                    await self._on_server_message(data)
            if not cursor.last_event_id or self._modern or method == "server/discover":
                break
        raise RuntimeError("SSE stream ended without a JSON-RPC response")

    async def _stop_listener(self) -> None:
        if self._bg_task is not asyncio.current_task():
            await _cancel_task(self._bg_task)
        self._bg_task = None

    async def _listen(self, max_retries: int = _MAX_LISTEN_RETRIES) -> None:
        """Listen for legacy server notifications until the session ends."""
        retries = 0
        cursor = self._listener
        while retries < max_retries and cursor is self._listener:
            try:
                headers = self._headers(accept="text/event-stream")
                if cursor.last_event_id:
                    headers["Last-Event-ID"] = cursor.last_event_id
                response = await self._http.get(
                    self._sse_url, headers=headers, stream=True, timeout=_LISTEN_TIMEOUT
                )
                async with response:
                    if response.status_code == HTTPStatus.METHOD_NOT_ALLOWED:
                        return
                    response.raise_for_status()
                    if response.extension is None:
                        return
                    async for msg in cursor.messages(response):
                        await self._on_server_message(msg)
                        if cursor is not self._listener:
                            return
                        retries = 0
            except Exception:
                log.warning("MCP GET listener error", exc_info=True)
            retries += 1
            if retries < max_retries:
                await asyncio.sleep(cursor.retry_ms / 1000)
        if cursor is self._listener:
            log.warning("MCP GET listener stopped after %d failures", max_retries)

    async def cancel(self, request_id: str, reason: str | None = None) -> None:
        # Modern HTTP signals cancellation by closing the request stream.
        if not self._modern:
            await super().cancel(request_id, reason)

    async def _notify(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> None:
        payload: _JsonRpcNotification = {"jsonrpc": _JSONRPC, "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def _send(self, msg: _JsonRpcNotification | _JsonRpcReply) -> None:
        """POST a message the server answers with 202 and no body."""
        r = await self._post(msg)
        async with r:
            r.raise_for_status()


# McpStdio — stdio transport


@dataclass
class McpStdio(_McpClient):
    """MCP client over a subprocess’s stdin and stdout."""

    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = field(default=None, repr=False)
    cwd: str | None = None
    on_progress: Callable[[ProgressEvent], Any] | None = None
    client_name: str = "padwan-ai"
    client_version: str = __version__
    name_prefix: str | None = None
    """Optional namespace for this transport's tools (see
    `McpStreamable.name_prefix`)."""

    mode: Literal["auto", "legacy"] = field(default="auto", kw_only=True)
    _otel_mcp_session_start: float | None = field(
        init=False, default=None, repr=False, compare=False
    )
    _tools: list[McpTool] = field(init=False, default_factory=list)
    _process: asyncio.subprocess.Process | None = field(init=False, default=None)
    _next_id: int = field(init=False, default=0)
    _pending: dict[str, asyncio.Future[Any]] = field(init=False, default_factory=dict)
    _reader_task: asyncio.Task[None] | None = field(init=False, default=None)
    _stderr_task: asyncio.Task[None] | None = field(init=False, default=None)
    _refresh_task: asyncio.Task[None] | None = field(init=False, default=None)
    _refresh_requested: bool = field(init=False, default=False)
    _loop: asyncio.AbstractEventLoop = field(init=False)

    @property
    def auto_prefix(self) -> str:
        """Fallback prefix derived from `args[0]` if present, otherwise
        from the command basename. The first arg is usually the actual
        server identity (script path, npm package name) — much more
        readable than ``"npx"`` or ``"python"``. Stripped of common
        suffixes (`.py`, `.js`) and namespace prefixes
        (e.g. ``@modelcontextprotocol/``)."""
        source = self.args[0] if self.args else self.command
        base = os.path.basename(source)
        # Drop common script extensions and npm scope prefixes so the
        # prefix doesn't carry packaging noise into prompts.
        for suffix in (".py", ".js", ".ts", ".mjs"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        if base.startswith("@") and "/" in base:
            base = base.split("/", 1)[1]
        return _sanitize_prefix(base)

    @property
    def label(self) -> str:
        """Human-readable identifier for display; returns the full
        command line (``command`` plus ``args``) as the caller
        configured it."""
        if not self.args:
            return self.command
        return f"{self.command} {' '.join(self.args)}"

    @property
    def is_open(self) -> bool:
        """True while the child process is running and the reader task is live."""
        return self._reader_task is not None and not self._reader_task.done()

    async def __aenter__(self) -> Self:
        if self._process is not None:
            raise RuntimeError("McpStdio is already open; re-entering is not supported")
        self._loop = asyncio.get_running_loop()
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.command,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=server_environment(self.env),
                cwd=self.cwd,
            )
            self._reader_task = asyncio.create_task(self._reader())
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            await self._initialize()
            await self._refresh_tools()
        except BaseException:
            # Failed context entry skips __aexit__ and can leave a child running.
            try:
                await self.__aexit__(None, None, None)
            except Exception:
                log.exception("MCP stdio cleanup after failed startup raised")
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._stop_subscription()
        await _cancel_task(self._reader_task)
        await _cancel_task(self._refresh_task)
        self._refresh_task = None
        self._refresh_requested = False
        await _cancel_task(self._stderr_task)
        await self._shutdown_process()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("MCP stdio connection closed"))
        self._pending.clear()
        # Reset state so the same instance can be re-entered in a fresh
        # `async with` block. `is_open` must flip back to False so callers
        # (e.g. AgentSession.__aenter__) treat this as a brand-new
        # transport on the next entry.
        self._process = None
        self._reader_task = None
        self._stderr_task = None
        self._next_id = 0
        self._protocol_version = None

    async def _shutdown_process(self) -> None:
        """Graceful close → SIGTERM → SIGKILL, with zombie reaping."""
        if self._process is None:
            return
        if self._process.stdin is not None:
            self._process.stdin.close()
        for signal in (None, "terminate", "kill"):
            if signal is not None:
                getattr(self._process, signal)()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=2.0)
                return
            except TimeoutError:
                continue
        log.warning("MCP stdio child did not exit after SIGKILL")

    async def _send(self, msg: _JsonRpcOutgoing) -> None:
        proc = self._process
        if not proc or not proc.stdin:
            raise RuntimeError("MCP stdio process not running")
        # Newline-Delimited JSON framing
        data = _json_dumps(msg).encode() + b"\n"
        proc.stdin.write(data)
        await proc.stdin.drain()

    async def _drain_stderr(self) -> None:
        """Background task that forwards the child process's stderr to logs.

        Stderr is piped so the parent can observe it, but if nothing reads
        from the pipe the buffer fills (typically ~64 KB) and the child
        blocks on its next stderr write — wedging the whole session.
        """
        try:
            stderr = self._process.stderr if self._process else None
            if stderr is None:
                return
            async for raw_line in read_lines(stderr):
                line = raw_line.decode(errors="replace").rstrip()
                if line:
                    log.debug("MCP stdio stderr: %s", line)
        except asyncio.CancelledError:
            log.debug("MCP stdio stderr drain cancelled")
        except Exception:
            log.warning("MCP stdio stderr drain failed", exc_info=True)

    async def _rpc(
        self, method: _RpcMethod, params: Mapping[str, Any] | None = None
    ) -> Any:
        if self._reader_task is not None and self._reader_task.done():
            raise RuntimeError("MCP stdio reader stopped")
        self._next_id += 1
        rid = str(self._next_id)
        payload = self._request(rid, method, params)
        fut: asyncio.Future[Any] = self._loop.create_future()
        self._pending[rid] = fut
        try:
            async with _cancel_on_abort(self.cancel, rid, method):
                await self._send(payload)
                return await fut
        finally:
            # Drop the entry on cancel/exception so a late response from the
            # server doesn't try to resolve a stale (possibly cancelled) future.
            self._pending.pop(rid, None)

    async def _notify(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> None:
        payload: _JsonRpcNotification = {"jsonrpc": _JSONRPC, "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

    async def _refresh_on_change(self) -> None:
        """Keep reading stdout while a refresh waits for its own replies."""
        while self._refresh_requested:
            self._refresh_requested = False
            try:
                await self._refresh_tools()
            except Exception:
                log.warning("MCP stdio tool refresh failed", exc_info=True)

    async def _reader(self) -> None:
        """Read stdout line-by-line and dispatch JSON-RPC messages."""
        try:
            stdout = self._process.stdout if self._process else None
            if stdout is None:
                return
            async for raw_line in read_lines(stdout):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg: dict[str, Any] = _json_loads(line)
                except ValueError:
                    log.warning("MCP stdio: ignoring malformed line: %s", line)
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                if _is_request(msg):
                    if not self._modern:
                        await self._send(_reply_to(msg))
                elif isinstance(msg_id, str) and msg_id in self._pending:
                    fut = self._pending.pop(msg_id)
                    if fut.done():
                        continue
                    try:
                        fut.set_result(_rpc_result(msg, msg_id))
                    except RuntimeError as exc:
                        fut.set_exception(exc)
                else:
                    method = msg.get("method")
                    if method == _Notification.TOOLS_CHANGED:
                        self._refresh_requested = True
                        if self._refresh_task is None or self._refresh_task.done():
                            self._refresh_task = asyncio.create_task(
                                self._refresh_on_change()
                            )
                    elif (
                        method == _Notification.PROGRESS
                        and msg.get("params")
                        and self.on_progress is not None
                    ):
                        self.on_progress(msg["params"])
        except asyncio.CancelledError:
            log.debug("MCP stdio reader cancelled")
        except Exception:
            log.error("MCP stdio reader failed", exc_info=True)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("MCP stdio reader stopped"))
