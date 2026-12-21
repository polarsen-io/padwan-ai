import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

import pytest

from padwan_ai import (
    AgentOutput,
    AgentSession,
    ChatMessage,
    ChatStream,
    CompactionError,
    ConversationSnapshot,
    ConversationState,
    ElideToolResults,
    McpTool,
    OutputError,
    OutputFailure,
    StopReason,
    ToolCall,
    ToolCallFunction,
    ToolDefinition,
    UsageToken,
)
from padwan_ai.agent import ToolErrorHandler, _extract_text
from padwan_ai.conversation import ToolResultMessage
from padwan_ai.testing import ScriptedClient, Step

if TYPE_CHECKING:
    from padwan_ai.agent import Answer

# Fakes


@dataclass
class FakeChatStream(ChatStream):
    """Scripted ChatStream — yields preset chunks, exposes preset usage and tool_calls."""

    chunks: list[str] = field(default_factory=list)
    tool_calls: list[ToolCall] | None = None
    usage: UsageToken | None = None

    async def __aiter__(self) -> AsyncIterator[str]:
        for c in self.chunks:
            yield c


@dataclass
class FakeClient:
    """Returns scripted FakeChatStream responses in order, recording each call."""

    responses: list[FakeChatStream]
    calls: list[tuple[list[ChatMessage], list[ToolDefinition]]] = field(
        default_factory=list
    )
    aenter_count: int = 0
    aexit_count: int = 0
    # Track state so AgentSession can detect whether the fake is "open"
    _is_open: bool = False

    @property
    def is_open(self) -> bool:
        return self._is_open

    def stream_chat(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDefinition] | None = None,
        extra_params: dict[str, Any] | None = None,
    ) -> ChatStream:
        self.calls.append((list(messages), list(tools or [])))
        return self.responses.pop(0)

    async def __aenter__(self) -> "FakeClient":
        self.aenter_count += 1
        self._is_open = True
        return self

    async def __aexit__(self, *_: object) -> None:
        self.aexit_count += 1
        self._is_open = False


def make_session(
    responses: list[FakeChatStream],
    *,
    mcp_tools: Sequence[McpTool] = (),
    **kwargs: Any,
) -> tuple[AgentSession, FakeClient]:
    client = FakeClient(responses=list(responses))
    # Pass mcp_tools through by reference so tests can mutate the same list
    # the session reads each round.
    session = AgentSession(
        client=client,
        mcp_tools=mcp_tools,
        **kwargs,
    )
    return session, client


def make_tool_call(
    name: str, args: dict[str, Any], call_id: str = "call_1"
) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=ToolCallFunction(name=name, arguments=json.dumps(args)),
    )


class FakeStore:
    """In-memory ConversationStore used by every persistence test."""

    def __init__(self) -> None:
        self.storage: dict[str, ConversationSnapshot] = {}

    def save(self, session_id: str, snapshot: ConversationSnapshot) -> None:
        self.storage[session_id] = snapshot

    def load(self, session_id: str) -> ConversationSnapshot:
        return self.storage[session_id]


# Basic loop behaviour


@pytest.mark.parametrize(
    "chunks, expected, stop_reason",
    [
        pytest.param(["Hello", " world"], "Hello world", "answer", id="text_response"),
        pytest.param([], "(no response)", "empty", id="empty_response"),
    ],
)
async def test_single_round_response(
    chunks: list[str], expected: str, stop_reason: StopReason
) -> None:
    session, client = make_session([FakeChatStream(chunks=chunks)])
    assert session.stop_reason is None
    out = await session.send("hi")
    assert out == expected
    assert session.stop_reason == stop_reason
    assert len(client.calls) == 1
    assert session.messages[-1] == {"role": "assistant", "content": expected}


async def test_tool_call_round_trip() -> None:
    async def get_weather(args: dict[str, Any]) -> str:
        return f"Sunny in {args['city']}"

    weather = McpTool(
        name="get_weather",
        description="weather",
        input_schema={"type": "object", "properties": {"city": {"type": "string"}}},
        handler=get_weather,
    )
    session, client = make_session(
        [
            FakeChatStream(
                chunks=[],
                tool_calls=[make_tool_call("get_weather", {"city": "Paris"})],
            ),
            FakeChatStream(chunks=["The weather in Paris is sunny."]),
        ],
        mcp_tools=[weather],
    )
    out = await session.send("weather in Paris?")
    assert out == "The weather in Paris is sunny."
    assert len(client.calls) == 2
    # Second call to the LLM should include the tool result
    second_messages = client.calls[1][0]
    tool_msgs = [m for m in second_messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"] == "Sunny in Paris"


# Error / unknown tool handling


@pytest.mark.parametrize(
    "scenario, level",
    [
        pytest.param("unknown", logging.INFO, id="unknown_tool"),
        pytest.param("raise_default", logging.INFO, id="handler_raises_default_error"),
        pytest.param(
            "raise_default", logging.DEBUG, id="handler_raises_traceback_on_debug"
        ),
        pytest.param(
            "raise_override", logging.INFO, id="handler_raises_with_on_tool_error"
        ),
    ],
)
async def test_tool_failure_modes(
    caplog: pytest.LogCaptureFixture, scenario: str, level: int
) -> None:
    seen_errors: list[tuple[str, Exception]] = []

    async def boom(_args: dict[str, Any]) -> str:
        raise RuntimeError("kaboom")

    tools: list[McpTool] = []
    if scenario != "unknown":
        tools.append(
            McpTool(
                name="boom",
                description="",
                input_schema={"type": "object", "properties": {}},
                handler=boom,
            )
        )

    def custom_error(tool: McpTool, args: dict[str, Any], exc: Exception) -> str:
        seen_errors.append((tool.name, exc))
        return "custom error message"

    on_tool_error: ToolErrorHandler | None = (
        custom_error if scenario == "raise_override" else None
    )

    name = "missing" if scenario == "unknown" else "boom"
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[make_tool_call(name, {})]),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=tools,
        on_tool_error=on_tool_error,
    )
    with caplog.at_level(level, logger="padwan_ai"):
        out = await session.send("go")
    assert out == "done"
    # one WARNING per raising tool; the traceback only on DEBUG
    raised = [
        r for r in caplog.records if r.getMessage() == "Tool 'boom' raised: kaboom"
    ]
    expected = (
        [] if scenario == "unknown" else [(logging.WARNING, level == logging.DEBUG)]
    )
    assert [(r.levelno, bool(r.exc_info)) for r in raised] == expected

    second_messages = client.calls[1][0]
    tool_msg = next(m for m in second_messages if m.get("role") == "tool")
    content = cast(str, tool_msg["content"])

    if scenario == "unknown":
        assert json.loads(content) == {"error": "Unknown tool: missing"}
    elif scenario == "raise_default":
        assert json.loads(content) == {"error": "kaboom"}
    else:
        assert content == "custom error message"
        assert seen_errors == [("boom", seen_errors[0][1])]
        assert isinstance(seen_errors[0][1], RuntimeError)


# Round limit


async def test_max_tool_rounds_limits_llm_calls() -> None:
    async def looper(_args: dict[str, Any]) -> str:
        return "still working"

    tool = McpTool(
        name="loop",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=looper,
    )
    # The LLM keeps calling the tool — we cap it at 1 LLM call
    responses = [
        FakeChatStream(
            chunks=[],
            tool_calls=[make_tool_call("loop", {}, call_id=f"c{i}")],
        )
        for i in range(5)
    ]
    session, client = make_session(responses, mcp_tools=[tool], max_tool_rounds=1)
    out = await session.send("go")
    assert "reached tool call limit of 1 rounds" in out
    assert session.stop_reason == "round_limit"
    assert len(client.calls) == 1


def test_invalid_max_tool_rounds_rejected() -> None:
    with pytest.raises(ValueError, match="max_tool_rounds"):
        AgentSession(client=FakeClient([]), max_tool_rounds=0)


# Context truncation


@pytest.mark.parametrize(
    "max_tool_result_chars, expected_truncated",
    [
        pytest.param(100, True, id="limit_truncates"),
        pytest.param(None, False, id="none_disables"),
    ],
)
async def test_tool_result_context_truncation(
    max_tool_result_chars: int | None, expected_truncated: bool
) -> None:
    huge = "x" * 50_000

    async def big(_args: dict[str, Any]) -> str:
        return huge

    tool = McpTool(
        name="big",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=big,
    )
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[make_tool_call("big", {})]),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=[tool],
        max_tool_result_chars=max_tool_result_chars,
    )
    await session.send("go")

    # Stored history always keeps the full result
    stored = cast(
        ToolResultMessage,
        next(m for m in session.messages if m.get("role") == "tool"),
    )
    assert len(stored["content"]) == 50_000

    second_messages = client.calls[1][0]
    sent = cast(
        ToolResultMessage,
        next(m for m in second_messages if m.get("role") == "tool"),
    )
    if expected_truncated:
        assert len(sent["content"]) <= 200
        assert sent["content"].endswith("[truncated]")
    else:
        assert len(sent["content"]) == 50_000


# Hooks


@contextmanager
def _noop_cm(_: Any = None):
    yield


async def test_on_tool_callback_receives_name_and_args() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def handler(args: dict[str, Any]) -> str:
        return "ok"

    tool = McpTool(
        name="t",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler,
    )
    session, _ = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[make_tool_call("t", {"k": 1})]),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=[tool],
        on_tool=lambda tc: _noop_cm(calls.append((tc.name, tc.args))),
    )
    await session.send("go")
    assert calls == [("t", {"k": 1})]


def _sync_deny(_t: McpTool, _a: dict[str, Any]) -> bool:
    return False


async def _async_deny(_t: McpTool, _a: dict[str, Any]) -> bool:
    return False


@pytest.mark.parametrize(
    "hook",
    [
        pytest.param(_sync_deny, id="sync_hook"),
        pytest.param(_async_deny, id="async_hook"),
    ],
)
async def test_approve_tool_denied_skips_handler(hook: Any) -> None:
    invoked = False

    async def handler(_args: dict[str, Any]) -> str:
        nonlocal invoked
        invoked = True
        return "should not run"

    tool = McpTool(
        name="t",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler,
    )
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[make_tool_call("t", {})]),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=[tool],
        approve_tool=hook,
    )
    await session.send("go")
    assert invoked is False
    second_messages = client.calls[1][0]
    tool_msg = cast(
        ToolResultMessage,
        next(m for m in second_messages if m.get("role") == "tool"),
    )
    content = json.loads(tool_msg["content"])
    assert "denied" in content["error"]


# Parallel vs sequential execution


@pytest.mark.parametrize(
    "execution, expected_max_concurrent",
    [
        pytest.param("parallel", 2, id="parallel"),
        pytest.param("sequential", 1, id="sequential"),
    ],
)
async def test_execution_policy_controls_concurrency(
    execution: str, expected_max_concurrent: int
) -> None:
    state = {"current": 0, "max": 0}

    async def handler(_args: dict[str, Any]) -> str:
        state["current"] += 1
        state["max"] = max(state["max"], state["current"])
        await asyncio.sleep(0.02)
        state["current"] -= 1
        return "ok"

    tool = McpTool(
        name="t",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler,
    )
    session, _ = make_session(
        [
            FakeChatStream(
                chunks=[],
                tool_calls=[
                    make_tool_call("t", {}, call_id="a"),
                    make_tool_call("t", {}, call_id="b"),
                ],
            ),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=[tool],
        execution=execution,
    )
    await session.send("go")
    assert state["max"] == expected_max_concurrent


# Per-round tool refresh


async def test_per_round_tool_refresh_picks_up_new_tools() -> None:
    async def handler_a(_args: dict[str, Any]) -> str:
        return "a"

    async def handler_b(_args: dict[str, Any]) -> str:
        return "b"

    tool_a = McpTool(
        name="a",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler_a,
    )
    tool_b = McpTool(
        name="b",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler_b,
    )

    tools: list[McpTool] = [tool_a]

    # When the model calls `a`, mutate the registry to add `b` before round 2.
    @contextmanager
    def maybe_add_b(tc):
        if tc.name == "a" and tool_b not in tools:
            tools.append(tool_b)
        yield

    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[make_tool_call("a", {})]),
            FakeChatStream(
                chunks=[], tool_calls=[make_tool_call("b", {}, call_id="c2")]
            ),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=tools,
        on_tool=maybe_add_b,
    )

    await session.send("go")

    # First call should expose only `a`; second call should expose both
    first_tool_names = [t["name"] for t in client.calls[0][1]]
    second_tool_names = [t["name"] for t in client.calls[1][1]]
    assert first_tool_names == ["a"]
    assert sorted(second_tool_names) == ["a", "b"]


# Snapshot and store


def test_conversation_state_snapshot_round_trip() -> None:
    state = ConversationState(system="be helpful")
    state.add_user_message("hi")
    state.add_assistant_message("hello")
    state.accumulate_usage({"total": 12, "input": 7, "output": 5})

    snap = state.snapshot()
    restored = ConversationState.from_snapshot(snap)

    assert restored.system == "be helpful"
    assert restored.messages == state.messages
    assert restored.total_usage == {"total": 12, "input": 7, "output": 5}
    # The system message is not double-inserted
    assert sum(1 for m in restored.messages if m.get("role") == "system") == 1


@pytest.mark.parametrize(
    "source_chunks, source_system, load_system, expected_system",
    [
        pytest.param(
            ["hello"],
            "be helpful",
            None,
            "be helpful",
            id="round_trips_state",
        ),
        pytest.param(
            ["x"],
            "original",
            "overridden — should be ignored",
            "original",
            id="ignores_system_kwarg",
        ),
    ],
)
@pytest.mark.parametrize(
    "via", [pytest.param("store", id="store"), pytest.param("snapshot", id="snapshot")]
)
async def test_load_restores_state_from_store(
    via: str,
    source_chunks: list[str],
    source_system: str,
    load_system: str | None,
    expected_system: str,
) -> None:
    store = FakeStore()
    session, _ = make_session(
        [FakeChatStream(chunks=source_chunks)],
        store=store,
        session_id="abc",
        system=source_system,
    )
    await session.send("hi")
    session.save()

    client2 = FakeClient(responses=[FakeChatStream(chunks=["y"])])
    if via == "store":
        session2 = AgentSession.load(
            client=client2,
            store=store,
            session_id="abc",
            system=load_system,
        )
    else:
        session2 = AgentSession(client=client2, system=load_system)
        session2.restore(session.snapshot())
    assert session2.messages == session.messages
    assert session2.total_usage == session.total_usage
    assert session2.system == expected_system


@pytest.mark.parametrize(
    "session_id_arg, expected_id_check",
    [
        # `session_id=None` → fresh id is generated; just check it's non-empty.
        pytest.param(None, lambda sid: bool(sid), id="none_generates_fresh_id"),
        # `session_id="..."` but missing in store → fresh session, id pinned.
        pytest.param(
            "not-yet-saved",
            lambda sid: sid == "not-yet-saved",
            id="unknown_id_pins_to_caller_value",
        ),
    ],
)
async def test_load_starts_fresh_when_no_snapshot(
    session_id_arg: str | None,
    expected_id_check: Any,
) -> None:
    """`AgentSession.load()` is a get-or-create entry point.

    Either `session_id=None` or a `session_id` that has no snapshot in the
    store should produce an empty session that's still wired up to the
    store, so the first `save()` lands under the right id. The previous
    behaviour required callers to probe the store themselves before
    deciding whether to construct or restore.
    """
    store = FakeStore()
    fake = FakeClient(responses=[FakeChatStream(chunks=["hi"])])
    session = AgentSession.load(
        client=fake,
        store=store,
        session_id=session_id_arg,
    )
    assert session.messages == []
    assert expected_id_check(session.session_id)
    assert session.store is store
    await session.send("hi")
    session.save()
    assert session.session_id in store.storage


async def test_load_rejects_both_model_and_client() -> None:
    """Regression: load() silently dropped `client=` when `model=` was also set.

    That broke callers mid-migration who kept their custom client while
    adding model= — their client would be swapped for a fresh `LLMClient`
    with default auth, turning tests into real network calls.
    """
    store = FakeStore()
    fake = FakeClient(responses=[FakeChatStream(chunks=["y"])])
    with pytest.raises(ValueError, match="exactly one of model= or client="):
        AgentSession.load(
            client=fake,
            model="gpt-4o",
            store=store,
            session_id="abc",
        )


@dataclass
class _FakeTransport:
    """Minimal McpTransport stand-in for collision/prefix tests.

    Holds a static list of tools and exposes the `name_prefix` /
    `auto_prefix` / `is_open` / `tools` surface that AgentSession
    consults. Doesn't open/close anything.
    """

    _tools: list[McpTool]
    name_prefix: str | None = None
    auto_prefix_value: str = "transport"
    label_value: str = "fake-transport"

    @property
    def tools(self) -> list[McpTool]:
        return self._tools

    @property
    def is_open(self) -> bool:
        return True

    @property
    def auto_prefix(self) -> str:
        return self.auto_prefix_value

    @property
    def label(self) -> str:
        return self.label_value

    async def __aenter__(self) -> "_FakeTransport":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def ping(self) -> None:
        pass


def _make_local_tool(name: str, payload: str) -> McpTool:
    async def handler(_args: dict[str, Any]) -> str:
        return payload

    return McpTool(
        name=name,
        description=name,
        input_schema={"type": "object", "properties": {}},
        handler=handler,
    )


@pytest.mark.parametrize(
    "scenario, expected_names, expected_error",
    [
        pytest.param(
            "duplicate_local_tools",
            None,
            "Duplicate tool name 'search'",
            id="duplicate_local_tools_raise",
        ),
        pytest.param(
            "auto_prefix_transports",
            {"src_a__search", "src_a__filter", "src_b__search"},
            None,
            id="collision_auto_prefixes_transports",
        ),
        pytest.param(
            "skip_explicit_prefix",
            {"weather__search", "search"},
            None,
            id="collision_skips_transport_with_explicit_prefix",
        ),
        pytest.param(
            "duplicate_explicit_prefixes",
            None,
            "Duplicate tool name 'weather__search'",
            id="collision_with_two_explicit_prefixes_colliding_raises",
        ),
    ],
)
async def test_tool_name_collision_handling(
    scenario: str,
    expected_names: set[str] | None,
    expected_error: str | None,
) -> None:
    """Covers duplicate-name behaviour for local tools and transports."""
    if scenario == "duplicate_local_tools":
        mcp_tools: Sequence[McpTool] = [
            _make_local_tool("search", "a"),
            _make_local_tool("search", "b"),
        ]
    elif scenario == "auto_prefix_transports":
        transport_a = _FakeTransport(
            _tools=[
                _make_local_tool("search", "a-search"),
                _make_local_tool("filter", "a-filter"),
            ],
            auto_prefix_value="src_a",
        )
        transport_a.tools[0].output_schema = {"type": "string"}
        transport_b = _FakeTransport(
            _tools=[_make_local_tool("search", "b-search")],
            auto_prefix_value="src_b",
        )
        mcp_tools = cast(Sequence[McpTool], [transport_a, transport_b])
    elif scenario == "skip_explicit_prefix":
        transport_a = _FakeTransport(
            _tools=[_make_local_tool("weather__search", "a")],
            name_prefix="weather",
        )
        transport_b = _FakeTransport(
            _tools=[_make_local_tool("search", "b")],
            auto_prefix_value="src_b",
        )
        mcp_tools = cast(Sequence[McpTool], [transport_a, transport_b])
    else:
        transport_a = _FakeTransport(
            _tools=[_make_local_tool("weather__search", "a")],
            name_prefix="weather",
        )
        transport_b = _FakeTransport(
            _tools=[_make_local_tool("weather__search", "b")],
            name_prefix="weather",
        )
        mcp_tools = cast(Sequence[McpTool], [transport_a, transport_b])

    session, client = make_session(
        [FakeChatStream(chunks=["done" if expected_error is None else "unused"])],
        mcp_tools=mcp_tools,
    )

    if expected_error is not None:
        with pytest.raises(ValueError, match=expected_error):
            await session.send("hi")
        return

    await session.send("hi")
    advertised = {t["name"] for t in client.calls[0][1]}
    assert advertised == expected_names
    if scenario == "auto_prefix_transports":
        _, dispatch = session._build_round_dispatch()
        assert dispatch["src_a__search"].output_schema == {"type": "string"}


# `_extract_text` regression tests for tool result normalization


@pytest.mark.parametrize(
    "result, expected",
    [
        pytest.param("plain text", "plain text", id="plain-string"),
        pytest.param(
            {"content": [{"type": "text", "text": "only block"}]},
            "only block",
            id="single-text-block",
        ),
        pytest.param(
            {
                "content": [
                    {"type": "text", "text": "summary"},
                    {"type": "text", "text": "details"},
                ]
            },
            "summary\ndetails",
            id="multiple-text-blocks-concatenated",
        ),
        pytest.param(
            {
                "content": [
                    {"type": "image", "data": "base64..."},
                    {"type": "text", "text": "caption"},
                    {"type": "resource", "uri": "file://x"},
                    {"type": "text", "text": "footer"},
                ]
            },
            json.dumps(
                {
                    "content": [
                        {"type": "image", "data": "base64..."},
                        {"type": "text", "text": "caption"},
                        {"type": "resource", "uri": "file://x"},
                        {"type": "text", "text": "footer"},
                    ]
                }
            ),
            id="non-text-blocks-roundtrip-as-json",
        ),
        pytest.param(
            {"content": []},
            '{"content": []}',
            id="no-text-blocks-fallback-to-json",
        ),
        pytest.param(
            {"foo": "bar"},
            '{"foo": "bar"}',
            id="non-mcp-dict-fallback-to-json",
        ),
        pytest.param(
            {
                "content": [{"type": "text", "text": "summary"}],
                "structuredContent": {"answer": 42},
            },
            json.dumps(
                {
                    "content": [{"type": "text", "text": "summary"}],
                    "structuredContent": {"answer": 42},
                }
            ),
            id="text-with-structured-content-roundtrips-as-json",
        ),
        pytest.param(
            {
                "content": [{"type": "text", "text": "boom"}],
                "isError": True,
            },
            json.dumps(
                {
                    "content": [{"type": "text", "text": "boom"}],
                    "isError": True,
                }
            ),
            id="is-error-flag-preserved",
        ),
        pytest.param(
            {"structuredContent": {"answer": 42}},
            json.dumps({"structuredContent": {"answer": 42}}),
            id="structured-content-only",
        ),
    ],
)
def test_extract_text(result: Any, expected: str) -> None:
    """Regression: `_extract_text` used to return only the first text
    block from an MCP tool result. The first round of fixes started
    concatenating every text block — but still silently dropped
    `structuredContent`, `isError`, and non-text content blocks
    (image/resource), which made JSON-only MCP tools unusable
    end-to-end. The agent now JSON-encodes any dict that carries
    fields beyond pure text blocks so the model sees the full payload.
    """
    assert _extract_text(result) == expected


# Startup-failure rollback tests


@dataclass
class _FailingTransport:
    """Fake McpTransport that raises during `__aenter__` (after the first
    successful entry of an earlier resource).
    """

    fail_message: str = "boom: server unavailable"
    aenter_count: int = 0
    aexit_count: int = 0
    _is_open: bool = False

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def tools(self) -> list[McpTool]:
        return []

    async def __aenter__(self) -> "_FailingTransport":
        self.aenter_count += 1
        raise RuntimeError(self.fail_message)

    async def __aexit__(self, *_: object) -> None:
        self.aexit_count += 1
        self._is_open = False

    async def ping(self) -> None:
        pass


async def test_aenter_unwinds_on_partial_failure() -> None:
    """Regression: if `client` opened successfully and then a transport
    fails to enter, `AgentSession.__aenter__` returned with the exit
    stack still owning the live client (and earlier transports), but
    `__aexit__` would never run because the constructor was raising.
    The leak left HTTP sessions and subprocesses alive across retries.
    """
    fake = FakeClient(responses=[FakeChatStream(chunks=["ignored"])])
    failing = _FailingTransport()

    with pytest.raises(RuntimeError, match="boom: server unavailable"):
        async with AgentSession(
            client=fake,
            mcp_tools=cast(Sequence[McpTool], [failing]),
        ):
            pytest.fail("AgentSession.__aenter__ should have raised")

    # The client we successfully opened must have been closed by the
    # rollback, not left dangling.
    assert fake.aenter_count == 1
    assert fake.aexit_count == 1
    assert fake.is_open is False
    # The failing transport's `__aenter__` was attempted exactly once.
    assert failing.aenter_count == 1


# on_mcp_connect


@dataclass
class _PingFailTransport(_FakeTransport):
    """Transport whose ping() raises."""

    async def ping(self) -> None:
        raise RuntimeError("ping failed")


@pytest.mark.parametrize(
    "transports, expected_count",
    [
        pytest.param(
            lambda: [
                _FakeTransport(_tools=[]),
                _FakeTransport(_tools=[]),
            ],
            2,
            id="fires-per-transport",
        ),
        pytest.param(
            lambda: [],
            0,
            id="none-is-silent",
        ),
    ],
)
@pytest.mark.parametrize(
    "is_async", [pytest.param(False, id="sync"), pytest.param(True, id="async")]
)
async def test_on_mcp_connect(transports, expected_count, is_async) -> None:
    connected: list[object] = []

    async def on_connect_async(t: object) -> None:
        connected.append(t)

    fake = FakeClient(responses=[FakeChatStream(chunks=["hi"])])
    async with AgentSession(
        client=fake,
        mcp_tools=cast(Sequence[McpTool], transports()),
        on_mcp_connect=on_connect_async if is_async else connected.append,
    ):
        pass
    assert len(connected) == expected_count


async def test_on_mcp_connect_ping_failure_unwinds() -> None:
    """If ping() fails, __aenter__ raises and the exit stack unwinds."""
    fake = FakeClient(responses=[FakeChatStream(chunks=["hi"])])
    failing = _PingFailTransport(_tools=[])
    with pytest.raises(RuntimeError, match="ping failed"):
        async with AgentSession(
            client=fake,
            mcp_tools=cast(Sequence[McpTool], [failing]),
        ):
            pytest.fail("should have raised")
    assert fake.aexit_count == 1


# Typed output


@pytest.fixture(params=["msgspec", "pydantic"])
def verdict(request: pytest.FixtureRequest) -> "type[Answer]":
    """The answer class, once per validator backend."""
    if request.param == "msgspec":
        import msgspec

        class Verdict(msgspec.Struct):
            decision: str
            article_id: int | None = None

        return Verdict
    import pydantic

    class Model(pydantic.BaseModel):
        decision: str
        article_id: int | None = None

    return Model


async def _search(_args: dict[str, Any]) -> dict[str, Any]:
    return {"refs": [{"id": 12, "name": "billing"}]}


SEARCH = McpTool(
    name="search",
    description="",
    input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
    handler=_search,
)


def _submit(args: dict[str, Any], call_id: str = "call_s") -> ToolCall:
    return make_tool_call("submit", args, call_id=call_id)


async def test_run_ends_on_a_valid_submit(verdict: "type[Answer]") -> None:
    session, client = make_session(
        [
            FakeChatStream(
                chunks=[], tool_calls=[make_tool_call("search", {"q": "x"})]
            ),
            FakeChatStream(
                chunks=[],
                tool_calls=[_submit({"decision": "match", "article_id": "12"})],
            ),
        ],
        mcp_tools=[SEARCH],
        output=AgentOutput(verdict),
    )
    async with session:
        answer = await session.run("triage this")
    assert answer == verdict(decision="match", article_id=12)  # "12" coerced
    assert session.stop_reason == "answer"
    assert len(client.calls) == 2  # no third round after submit
    # the model sees submit from round one, with the answer's schema and no title
    submit_def = next(t for t in client.calls[0][1] if t["name"] == "submit")
    assert submit_def["parameters"]["required"] == ["decision"]
    assert "title" not in submit_def["parameters"]
    assert session.messages[-1]["role"] == "tool"


async def test_an_invalid_submit_is_repaired_once(verdict: "type[Answer]") -> None:
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[_submit({"article_id": "nope"})]),
            FakeChatStream(
                chunks=[], tool_calls=[_submit({"decision": "review"}, "c2")]
            ),
        ],
        output=AgentOutput(verdict),
    )
    async with session:
        assert await session.run("go") == verdict(decision="review")
    tool_msg = next(m for m in client.calls[1][0] if m.get("role") == "tool")
    content = json.loads(cast(str, tool_msg["content"]))
    assert "call submit again" in content["error"]
    assert "article_id" in content["details"]


@pytest.mark.parametrize(
    "max_repairs, invalid_rounds",
    [
        pytest.param(1, 2, id="default_one_repair"),
        pytest.param(0, 1, id="no_repair"),
        pytest.param(2, 3, id="two_repairs"),
    ],
)
async def test_too_many_invalid_submits_fail_the_run(
    verdict: "type[Answer]", max_repairs: int, invalid_rounds: int
) -> None:
    responses = [
        FakeChatStream(chunks=[], tool_calls=[_submit({}, f"c{i}")])
        for i in range(invalid_rounds + 2)
    ]
    session, client = make_session(
        responses, output=AgentOutput(verdict, max_repairs=max_repairs)
    )
    async with session:
        with pytest.raises(OutputError, match="invalid submit answer") as exc:
            await session.run("go")
    assert exc.value.reason == "invalid_answer"
    assert exc.value.attempts == invalid_rounds
    assert session.stop_reason is None  # the failure is on the error
    assert len(client.calls) == invalid_rounds  # no round after the failure


@pytest.mark.parametrize(
    "responses, reason, match, details",
    [
        pytest.param(
            [FakeChatStream(chunks=["I think 12."])],
            "text_answer",
            "without calling submit",
            "I think 12.",
            id="text_answer",
        ),
        pytest.param(
            [
                FakeChatStream(
                    chunks=[], tool_calls=[make_tool_call("search", {}, f"c{i}")]
                )
                for i in range(3)
            ],
            "round_limit",
            "within 2 round",
            None,
            id="round_limit",
        ),
    ],
)
async def test_a_run_without_submit_fails(
    verdict: "type[Answer]",
    responses: list[FakeChatStream],
    reason: OutputFailure,
    match: str,
    details: str | None,
) -> None:
    session, _ = make_session(
        responses, mcp_tools=[SEARCH], output=AgentOutput(verdict), max_tool_rounds=2
    )
    async with session:
        with pytest.raises(OutputError, match=match) as exc:
            await session.run("go")
    assert exc.value.reason == reason
    assert exc.value.details == details
    assert session.stop_reason is None


async def test_the_output_tool_can_be_renamed(verdict: "type[Answer]") -> None:
    session, client = make_session(
        [
            FakeChatStream(
                chunks=[], tool_calls=[make_tool_call("answer", {"decision": "create"})]
            )
        ],
        output=AgentOutput(verdict, tool="answer"),
    )
    async with session:
        assert await session.run("go") == verdict(decision="create")
    assert [t["name"] for t in client.calls[0][1]] == ["answer"]


async def test_a_second_run_starts_from_a_clean_slate(verdict: "type[Answer]") -> None:
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[_submit({"decision": "a"})]),
            FakeChatStream(chunks=[], tool_calls=[_submit({"article_id": 1}, "c2")]),
            FakeChatStream(chunks=[], tool_calls=[_submit({"decision": "b"}, "c3")]),
        ],
        output=AgentOutput(verdict),
    )
    async with session:
        assert await session.run("first") == verdict(decision="a")
        assert await session.run("second") == verdict(
            decision="b"
        )  # one repair, afresh
    assert len(client.calls) == 3


@pytest.mark.parametrize(
    "execution", [pytest.param("sequential"), pytest.param("parallel")]
)
@pytest.mark.parametrize(
    "calls, expect",
    [
        pytest.param(
            [{}, {"decision": "late"}],
            "error",
            id="failure_then_valid_keeps_the_failure",
        ),
        pytest.param(
            [{"decision": "first"}, {"decision": "second"}],
            "first",
            id="two_valid_keeps_the_first",
        ),
        pytest.param(
            [{"decision": "first"}, {}],
            "first",
            id="valid_then_invalid_keeps_the_answer",
        ),
    ],
)
async def test_the_first_settled_submit_wins_within_a_round(
    verdict: "type[Answer]", execution: str, calls: list[dict[str, Any]], expect: str
) -> None:
    tool_calls = [_submit(args, f"c{i}") for i, args in enumerate(calls)]
    session, _ = make_session(
        [FakeChatStream(chunks=[], tool_calls=tool_calls)],
        output=AgentOutput(verdict, max_repairs=0),
        execution=execution,
    )
    async with session:
        if expect == "error":
            with pytest.raises(OutputError, match="after 1 attempt"):
                await session.run("go")
        else:
            assert await session.run("go") == verdict(decision=expect)
    ignored = [m for m in session.messages if m.get("role") == "tool"][-1]
    assert "already settled" in cast(str, ignored["content"])


async def test_a_submit_with_broken_json_is_a_repair_attempt(
    verdict: "type[Answer]",
) -> None:
    broken = ToolCall(
        id="c1",
        type="function",
        function=ToolCallFunction(name="submit", arguments="{"),
    )
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[broken]),
            FakeChatStream(chunks=[], tool_calls=[_submit({"decision": "ok"}, "c2")]),
        ],
        output=AgentOutput(verdict),
    )
    async with session:
        assert await session.run("go") == verdict(decision="ok")
    tool_msg = next(m for m in client.calls[1][0] if m.get("role") == "tool")
    content = json.loads(cast(str, tool_msg["content"]))
    assert "not valid JSON" in content["details"]


async def test_broken_json_is_an_error_for_any_tool() -> None:
    seen: list[dict[str, Any]] = []

    async def echo(args: dict[str, Any]) -> str:
        seen.append(args)
        return "ran"

    tool = McpTool(name="echo", description="", input_schema={}, handler=echo)
    broken = ToolCall(
        id="c1", type="function", function=ToolCallFunction(name="echo", arguments="{")
    )
    session, client = make_session(
        [
            FakeChatStream(chunks=[], tool_calls=[broken]),
            FakeChatStream(chunks=["done"]),
        ],
        mcp_tools=[tool],
    )
    assert await session.send("go") == "done"
    assert seen == []  # the handler never ran on guessed arguments
    tool_msg = next(m for m in client.calls[1][0] if m.get("role") == "tool")
    assert "not valid JSON" in cast(str, tool_msg["content"])


def test_invalid_max_repairs_rejected(verdict: "type[Answer]") -> None:
    with pytest.raises(ValueError, match="max_repairs"):
        AgentOutput(verdict, max_repairs=-1)


def test_run_without_output_is_a_programming_error() -> None:
    session, _ = make_session([])
    with pytest.raises(ValueError, match="output"):
        asyncio.run(session.run("go"))


def test_a_user_tool_named_like_the_output_tool_is_refused(
    verdict: "type[Answer]",
) -> None:
    clash = McpTool(name="submit", description="", input_schema={}, handler=_search)
    session, _ = make_session(
        [FakeChatStream(chunks=[], tool_calls=[_submit({"decision": "x"})])],
        mcp_tools=[clash],
        output=AgentOutput(verdict),
    )
    with pytest.raises(ValueError, match="Duplicate tool name 'submit'"):
        asyncio.run(session.run("go"))


async def test_load_builds_a_typed_session(verdict: "type[Answer]") -> None:
    client = FakeClient(
        [FakeChatStream(chunks=[], tool_calls=[_submit({"decision": "match"})])]
    )
    session = AgentSession.load(
        store=FakeStore(), client=client, output=AgentOutput(verdict, max_repairs=0)
    )
    async with session:
        assert await session.run("go") == verdict(decision="match")


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param("[]", id="empty-list"),
        pytest.param("5", id="integer"),
        pytest.param("null", id="null"),
    ],
)
async def test_non_object_arguments_never_reach_the_hook_or_handler(
    arguments: str,
) -> None:
    calls: list[str] = []

    def handler(_args: dict[str, Any]) -> str:
        calls.append("handler")
        return "ran"

    def allow(_tool: McpTool, _args: dict[str, Any]) -> bool:
        calls.append("hook")
        return True

    probe = McpTool(
        name="probe",
        description="",
        input_schema={"type": "object", "properties": {}},
        handler=handler,
    )
    raw = ToolCall(
        id="call_1",
        type="function",
        function=ToolCallFunction(name="probe", arguments=arguments),
    )
    session, _ = make_session(
        [FakeChatStream(tool_calls=[raw]), FakeChatStream(chunks=["done"])],
        mcp_tools=[probe],
        approve_tool=allow,
    )
    assert await session.send("go") == "done"
    assert calls == []
    results = [m for m in session.messages if m.get("role") == "tool"]
    assert len(results) == 1
    content = json.loads(cast("ToolResultMessage", results[0])["content"])
    assert "must be a JSON object" in content["error"]


# Deferred tool loading


def _named_tool(name: str, description: str, calls: list[str]) -> McpTool:
    def handler(_args: dict[str, Any]) -> str:
        calls.append(name)
        return f"{name} ok"

    return McpTool(
        name=name,
        description=description,
        input_schema={"type": "object"},
        handler=handler,
    )


def _registry(calls: list[str]) -> list[McpTool]:
    return [
        _named_tool("plan", "Track the plan.", calls),
        _named_tool("search", "Search the code base. Returns paths.", calls),
        _named_tool("read_file", "Read one file\nwith line numbers", calls),
    ]


@pytest.mark.parametrize(
    "tool_loading, steps, offered, called",
    [
        pytest.param(
            "eager",
            [Step(text="hi")],
            [["plan", "search", "read_file"]],
            [],
            id="eager-sends-everything",
        ),
        pytest.param(
            "deferred",
            [Step(text="hi")],
            [["plan", "load_tools"]],
            [],
            id="deferred-sends-the-catalog",
        ),
        pytest.param(
            "deferred",
            [
                Step(tool_calls=[("load_tools", {"names": ["read_file", "search"]})]),
                Step(tool_calls=[("read_file", {})]),
                Step(text="done"),
            ],
            [
                ["plan", "load_tools"],
                ["plan", "load_tools", "read_file", "search"],
                ["plan", "load_tools", "read_file", "search"],
            ],
            ["read_file"],
            id="load-then-call",
        ),
        pytest.param(
            "deferred",
            [
                Step(tool_calls=[("load_tools", {"names": ["serch"]})]),
                Step(text="done"),
            ],
            [["plan", "load_tools"], ["plan", "load_tools"]],
            [],
            id="unknown-name-loads-nothing",
        ),
        pytest.param(
            "deferred",
            [Step(tool_calls=[("search", {})]), Step(text="done")],
            [["plan", "load_tools"], ["plan", "load_tools"]],
            ["search"],
            id="unloaded-call-runs-but-loads-nothing",
        ),
    ],
)
async def test_deferred_tool_loading(
    tool_loading: Literal["eager", "deferred"],
    steps: list[Step],
    offered: list[list[str]],
    called: list[str],
) -> None:
    calls: list[str] = []
    client = ScriptedClient(steps)
    session = AgentSession(
        client=client,
        mcp_tools=_registry(calls),
        tool_loading=tool_loading,
        always_loaded=("plan",),
    )
    await session.send("go")
    assert [r.tool_names for r in client.requests] == offered
    assert calls == called


async def test_deferred_catalog_and_unknown_names() -> None:
    client = ScriptedClient(
        [Step(tool_calls=[("load_tools", {"names": ["serch"]})]), Step(text="done")]
    )
    session = AgentSession(
        client=client, mcp_tools=_registry([]), tool_loading="deferred"
    )
    await session.send("go")
    (loader,) = client.requests[0].tools
    assert loader["description"].endswith(
        "- plan: Track the plan\n- search: Search the code base\n- read_file: Read one file"
    )
    result = json.loads(cast(dict[str, Any], session.messages[-2])["content"])
    assert result == {"loaded": [], "unknown": {"serch": ["search"]}}


async def test_deferred_loads_survive_restore_and_registry_changes() -> None:
    store = FakeStore()
    tools = _registry([])
    first = AgentSession(
        client=ScriptedClient(
            [
                Step(tool_calls=[("load_tools", {"names": ["search", "read_file"]})]),
                Step(text="ok"),
            ]
        ),
        mcp_tools=tools,
        tool_loading="deferred",
        store=store,
        session_id="s",
    )
    await first.send("go")
    first.save()
    tools.pop()  # read_file leaves the registry
    client = ScriptedClient([Step(text="again")])
    restored = AgentSession.load(
        client=client,
        store=store,
        session_id="s",
        mcp_tools=tools,
        tool_loading="deferred",
    )
    await restored.send("again")
    assert client.requests[0].tool_names == ["load_tools", "search"]


def test_deferred_reserves_the_load_tools_name() -> None:
    clash = McpTool(name="load_tools", description="", input_schema={}, handler=_search)
    session = AgentSession(
        client=ScriptedClient([Step(text="x")]),
        mcp_tools=[clash],
        tool_loading="deferred",
    )
    with pytest.raises(ValueError, match="'load_tools' is reserved"):
        asyncio.run(session.send("go"))


async def test_deferred_keeps_the_output_tool(verdict: "type[Answer]") -> None:
    client = ScriptedClient([Step(tool_calls=[("submit", {"decision": "ship"})])])
    session = AgentSession(
        client=client,
        mcp_tools=[SEARCH],
        tool_loading="deferred",
        output=AgentOutput(verdict),
    )
    await session.run("go")
    assert client.requests[0].tool_names == ["submit", "load_tools"]


# History compaction

_BIG = "x" * 200


def _big_tool(name: str = "read_file") -> McpTool:
    return McpTool(
        name=name,
        description="",
        input_schema={"type": "object"},
        handler=lambda _: _BIG,
    )


def _seen_results(messages: Sequence[ChatMessage]) -> list[str]:
    """Each tool result sent, as "full", "stub" (of the original result) or its raw content."""
    names = {_BIG: "full", f"[elided: {len(_BIG)} chars of read_file result]": "stub"}
    contents = [m["content"] for m in messages if m["role"] == "tool"]
    return [names.get(c, c) for c in contents]


class _DropResults:
    async def compact(self, messages: Sequence[ChatMessage]) -> list[ChatMessage]:
        return [m for m in messages if m["role"] != "tool"]


_THREE_CALLS = [Step(tool_calls=[("read_file", {})])] * 3 + [Step(text="done")]


@pytest.mark.parametrize(
    "options, seen, expect",
    [
        pytest.param(
            {},
            [[], ["full"], ["full", "full"], ["full", "full", "full"]],
            nullcontext(),
            id="disabled",
        ),
        pytest.param(
            {"compact_after": 100},
            [[], ["full"], ["full", "full"], ["full", "full", "full"]],
            nullcontext(),
            id="under-budget",
        ),
        pytest.param(
            {"compact_after": 5, "keep_recent_rounds": 1},
            [[], ["full"], ["stub", "full"], ["stub", "stub", "full"]],
            nullcontext(),
            id="steps-past-the-kept-round",
        ),
        pytest.param(
            {"compact_after": 5, "keep_recent_rounds": 0},
            [[], ["stub"], ["stub", "stub"], ["stub", "stub", "stub"]],
            nullcontext(),
            id="keep-no-round",
        ),
        pytest.param(
            {
                "compact_after": 5,
                "keep_recent_rounds": 0,
                "compactor": ElideToolResults(keep={"read_file"}),
            },
            [[], ["full"], ["full", "full"], ["full", "full", "full"]],
            nullcontext(),
            id="kept-tool",
        ),
        pytest.param(
            {"compact_after": 5, "keep_recent_rounds": 0, "compactor": _DropResults()},
            [[]],
            pytest.raises(CompactionError, match="without a result"),
            id="unpaired-calls-rejected",
        ),
    ],
)
async def test_history_compaction(
    options: dict[str, Any],
    seen: list[list[str]],
    expect: AbstractContextManager[object],
) -> None:
    client = ScriptedClient(_THREE_CALLS)
    session = AgentSession(
        client=client, mcp_tools=[_big_tool()], max_tool_rounds=None, **options
    )
    with expect:
        await session.send("go")
    assert [_seen_results(r.messages) for r in client.requests] == seen
    assert set(_seen_results(session.messages)) <= {"full"}


@pytest.mark.parametrize(
    "via", [pytest.param("load", id="load"), pytest.param("restore", id="restore")]
)
async def test_compaction_survives_restore_and_clear(via: str) -> None:
    store = FakeStore()
    first = AgentSession(
        client=ScriptedClient(_THREE_CALLS),
        mcp_tools=[_big_tool()],
        compact_after=5,
        keep_recent_rounds=1,
        store=store,
        session_id="s",
    )
    await first.send("go")
    first.save()
    client = ScriptedClient([Step(text="again"), Step(text="fresh")])
    if via == "load":
        restored = AgentSession.load(
            client=client, store=store, session_id="s", mcp_tools=[_big_tool()]
        )
    else:
        restored = AgentSession(client=client, mcp_tools=[_big_tool()])
    async with restored:
        if via == "restore":
            restored.restore(first.snapshot())
        assert restored.snapshot() == first.snapshot()
        await restored.send("again")
        restored.clear()
        await restored.send("fresh")
    assert [_seen_results(r.messages) for r in client.requests] == [
        ["stub", "stub", "full"],
        [],
    ]
    assert "compacted" not in restored._state.snapshot()


@pytest.mark.parametrize(
    "script, tool_counts, last",
    [
        pytest.param(_THREE_CALLS, [1, 2, 3, 3], "done", id="tool-rounds-then-answer"),
        pytest.param([Step(text="")], [0], "(no response)", id="empty"),
    ],
)
@pytest.mark.parametrize(
    "is_async", [pytest.param(False, id="sync"), pytest.param(True, id="async")]
)
async def test_on_round(
    script: list[Step], tool_counts: list[int], last: str, is_async: bool
) -> None:
    seen: list[ConversationSnapshot] = []

    async def on_round_async(snap: ConversationSnapshot) -> None:
        seen.append(snap)

    session = AgentSession(
        client=ScriptedClient(script),
        mcp_tools=[_big_tool()],
        on_round=on_round_async if is_async else seen.append,
    )
    await session.send("go")
    assert [
        sum(m["role"] == "tool" for m in s["messages"]) for s in seen
    ] == tool_counts
    assert seen[-1] == session.snapshot()
    assert seen[-1]["messages"][-1] == {"role": "assistant", "content": last}
