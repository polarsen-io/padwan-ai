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
    SUBSCRIPTION_ACK = "notifications/subscriptions/acknowledged"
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
    """The inputSchema field from the wire definition."""
    handler: Callable[[dict[str, Any]], Any] = field(
        repr=False, default=lambda args: args
    )
    """Invoke the tool with parsed arguments. Schema-only tools echo the input."""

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
    """An async context manager whose tool list updates in place."""

    name_prefix: str | None

    @property
    def tools(self) -> list[McpTool]: ...
    @property
    def is_open(self) -> bool: ...
    @property
    def auto_prefix(self) -> str:
        """Fallback namespace for tool name collisions when name_prefix is unset."""
        ...

    @property
    def label(self) -> str:
        """Original URL or command line for display."""
        ...

    async def __aenter__(self) -> "McpTransport": ...
    async def __aexit__(self, *args: object) -> None: ...
    async def ping(self) -> None: ...
