__lazy_modules__ = frozenset(
    {
        "padwan_ai.mcp.client",
        "padwan_ai.mcp.http",
        "padwan_ai.mcp.stdio",
        "padwan_ai.mcp.types",
    }
)

from .client import __version__ as __version__
from .http import McpStreamable, OnAuth
from .stdio import McpStdio
from .types import McpTool, McpTransport, ProgressEvent

__all__ = (
    "McpStdio",
    "McpStreamable",
    "McpTool",
    "McpTransport",
    "OnAuth",
    "ProgressEvent",
)
