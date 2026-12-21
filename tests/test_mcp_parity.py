import asyncio
import sys
from contextlib import AsyncExitStack
from typing import Literal, TypedDict

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION

from padwan_ai.mcp import McpStdio, McpStreamable
from tests.test_mcp import _STDIO_SERVER_SCRIPT, _serve_http


class _ClientOptions(TypedDict, total=False):
    mode: Literal["legacy"]


@pytest.mark.parametrize(
    "json_response",
    [
        pytest.param(True, id="http-json"),
        pytest.param(False, id="http-sse"),
        pytest.param(None, id="stdio"),
    ],
)
@pytest.mark.parametrize(
    "options, expected_version",
    [
        pytest.param({}, LATEST_MODERN_VERSION, id="default-auto"),
        pytest.param({"mode": "legacy"}, LATEST_HANDSHAKE_VERSION, id="legacy"),
    ],
)
async def test_matches_official_client(
    json_response: bool | None, options: _ClientOptions, expected_version: str
):
    async with asyncio.timeout(15), AsyncExitStack() as stack:
        if json_response is None:
            args = ["-c", _STDIO_SERVER_SCRIPT]
            server = StdioServerParameters(command=sys.executable, args=args)
            padwan = McpStdio(command=sys.executable, args=args, **options)
        else:
            server = await stack.enter_async_context(_serve_http(json_response))
            padwan = McpStreamable(url=server, **options)

        async with Client(server, **options) as official:
            version = official.protocol_version
            tools = (await official.list_tools()).tools
            arguments = {"a": 17, "b": 4}
            expected_error = await official.call_tool("add", {"a": 17})
            expected_result = await official.call_tool("add", arguments)

        async with padwan:
            assert padwan.protocol_version == version == expected_version
            assert {tool.name: tool.to_tool_def() for tool in padwan.tools} == {
                tool.name: {
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.input_schema,
                }
                for tool in tools
            }
            assert {t.name: t.output_schema for t in padwan.tools} == {
                t.name: t.output_schema for t in tools
            }
            add = next(tool for tool in padwan.tools if tool.name == "add")
            error = await add.handler({"a": 17})
            assert error["isError"] == expected_error.is_error is True
            assert await add.handler(arguments) == expected_result.model_dump(
                mode="json", by_alias=True, exclude_unset=True
            )
