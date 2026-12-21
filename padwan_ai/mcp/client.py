import asyncio
import contextlib
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from importlib.metadata import version as _pkg_version
from typing import Any, Literal

from ..logs import log
from .headers import HeaderMap, header_map
from .types import (
    McpTool,
    ProgressEvent,
    _JsonRpcNotification,
    _JsonRpcReply,
    _JsonRpcRequest,
    _Notification,
    _RpcMethod,
    _ToolCallParams,
)

__version__ = _pkg_version("padwan-ai")

_JSONRPC = "2.0"
_METHOD_NOT_FOUND = -32601
_PROTOCOL_VERSION = "2025-11-25"
_HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", _PROTOCOL_VERSION)
_MODERN_VERSION = "2026-07-28"
_CANCEL_TIMEOUT_S = 1.0


def _sanitize_prefix(s: str) -> str:
    """Sanitize a tool prefix for providers that require ASCII function names."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", s).strip("_")
    return cleaned or "mcp"


type _ToolResult = dict[str, Any]
type _ToolCaller = Callable[[str, dict[str, Any]], Awaitable[_ToolResult]]


def _output_validator(
    name: str, schema: dict[str, Any]
) -> Callable[[_ToolResult], None]:
    if not isinstance(schema, dict):
        raise RuntimeError(f"Invalid output schema for MCP tool {name!r}")
    try:
        from jsonschema import exceptions, validators
    except ModuleNotFoundError as exc:
        if exc.name != "jsonschema":
            raise
        log.warning("Install jsonschema to validate the output of MCP tool %r", name)
        validator = None
    else:
        from referencing import Registry
        from referencing.exceptions import Unresolvable

        try:
            cls = validators.validator_for(schema)
            cls.check_schema(schema)
        except (exceptions.SchemaError, TypeError) as exc:
            raise RuntimeError(f"Invalid output schema for MCP tool {name!r}") from exc
        # A server-provided schema must never fetch remote references.
        validator = cls(schema, registry=Registry())

    def validate(result: _ToolResult) -> None:
        if result.get("isError"):
            return
        if "structuredContent" not in result:
            raise RuntimeError(f"MCP tool {name!r} did not return structured content")
        if validator is None:
            return
        try:
            validator.validate(result["structuredContent"])
        except (exceptions.ValidationError, Unresolvable) as exc:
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
    """Prefix public names while keeping handlers bound to their wire names."""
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
    _refresh_started: int = 0
    _refresh_applied: int = 0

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
    async def _send(self, msg: _JsonRpcNotification | _JsonRpcReply) -> None: ...

    async def _notify(
        self, method: str, params: Mapping[str, Any] | None = None
    ) -> None:
        payload: _JsonRpcNotification = {"jsonrpc": _JSONRPC, "method": method}
        if params is not None:
            payload["params"] = params
        await self._send(payload)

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
            await self._listen_for_changes()
        except Exception:
            log.warning("MCP tool subscription stopped", exc_info=True)

    async def _listen_for_changes(self) -> None:
        await self._rpc(
            "subscriptions/listen", {"notifications": {"toolsListChanged": True}}
        )

    async def _stop_subscription(self) -> None:
        await _cancel_task(self._subscription)
        self._subscription = None

    @property
    def tools(self) -> list[McpTool]:
        return self._tools

    async def _refresh_tools(self) -> None:
        self._refresh_started += 1
        revision = self._refresh_started
        raw_tools = await _list_tools(self._rpc)
        # A nested list change can finish before the request that triggered it.
        if revision < self._refresh_applied:
            return
        accepted: list[dict[str, Any]] = []
        mappings: dict[str, HeaderMap] = {}
        for tool in raw_tools:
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
        self._refresh_applied = revision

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
