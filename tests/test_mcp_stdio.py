import asyncio
import sys

import pytest

from padwan_ai.mcp import McpStdio

_SDK_SERVER = """\
import os
import sys

from mcp.server.mcpserver import MCPServer

server = MCPServer("stdio-compatibility")

@server.tool()
def size(length: int) -> str:
    return "x" * length

@server.tool()
def environment() -> dict[str, str | None]:
    return {
        "allowed": os.environ.get("USERNAME" if sys.platform == "win32" else "LOGNAME"),
        "explicit": os.environ.get("PADWAN_MCP_TEST_EXPLICIT"),
        "private": os.environ.get("PADWAN_MCP_TEST_PRIVATE"),
    }

server.run(transport="stdio")
"""

_LEGACY_SERVER = """\
import json
import os
import sys

for line in sys.stdin:
    request = json.loads(line)
    match request["method"]:
        case "server/discover":
            error = {"code": -32601, "message": "Method not found"}
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": error}), flush=True)
            continue
        case "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "close-stdout", "version": "1"},
            }
        case "tools/list":
            if request.get("params", {}).get("cursor") == "page-2":
                result = {"tools": [{"name": "second", "inputSchema": {"type": "object"}}]}
            else:
                first = {"name": "first", "description": "x" * 75_000, "inputSchema": {"type": "object"}}
                result = {"tools": [first], "nextCursor": "page-2"}
        case "tools/call":
            ping = {"jsonrpc": "2.0", "method": "ping", "id": request["id"]}
            print(json.dumps(ping), flush=True)
            reply = json.loads(sys.stdin.readline())
            if reply != {"jsonrpc": "2.0", "id": request["id"], "result": {}}:
                raise RuntimeError("Missing ping reply")
            result = {"content": [{"type": "text", "text": request["params"]["name"]}]}
        case "ping":
            os.close(sys.stdout.fileno())
            sys.stdin.read()
            break
        case _:
            continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


async def test_stdio_large_reply_keeps_connection_usable() -> None:
    """A reply above asyncio's default line limit used to stop the reader."""
    async with (
        asyncio.timeout(10),
        McpStdio(command=sys.executable, args=["-c", _SDK_SERVER]) as client,
    ):
        size = next(tool for tool in client.tools if tool.name == "size")
        for length in (75_000, 3):
            result = await size.handler({"length": length})
            assert result["content"][0]["text"] == "x" * length


@pytest.mark.parametrize(
    "env, expected_explicit",
    [
        pytest.param(None, None, id="default-allowlist"),
        pytest.param(
            {"PADWAN_MCP_TEST_EXPLICIT": "passed"},
            "passed",
            id="explicit-variables-overlay-allowlist",
        ),
    ],
)
async def test_stdio_child_environment(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str] | None,
    expected_explicit: str | None,
) -> None:
    allowed = "USERNAME" if sys.platform == "win32" else "LOGNAME"
    monkeypatch.setenv(allowed, "inherited")
    monkeypatch.setenv("PADWAN_MCP_TEST_EXPLICIT", "parent")
    monkeypatch.setenv("PADWAN_MCP_TEST_PRIVATE", "parent-only")
    async with (
        asyncio.timeout(10),
        McpStdio(command=sys.executable, args=["-c", _SDK_SERVER], env=env) as client,
    ):
        environment = next(tool for tool in client.tools if tool.name == "environment")
        result = await environment.handler({})
        assert result["structuredContent"] == {
            "allowed": "inherited",
            "explicit": expected_explicit,
            "private": None,
        }


async def test_legacy_server_reuses_pending_id_after_large_catalog() -> None:
    async with (
        asyncio.timeout(5),
        McpStdio(command=sys.executable, args=["-c", _LEGACY_SERVER]) as client,
    ):
        assert [t.name for t in client.tools] == ["first", "second"]
        assert len(client.tools[0].description) == 75_000
        result = await client.tools[1].handler({})
        assert result["content"][0]["text"] == "second"


async def test_stdio_rpc_fails_after_stdout_closes() -> None:
    """The next call used to hang after a subprocess closed stdout."""
    async with (
        asyncio.timeout(10),
        McpStdio(
            command=sys.executable, args=["-c", _LEGACY_SERVER], mode="legacy"
        ) as client,
    ):
        with pytest.raises(RuntimeError):
            await client.ping()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(client.ping(), timeout=1)
