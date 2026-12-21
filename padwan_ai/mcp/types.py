import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import (
    Any,
    Literal,
    NotRequired,
    Protocol,
    TypedDict,
    runtime_checkable,
)

from ..models import ToolDefinition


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
