<p align="center">
  <img src="https://raw.githubusercontent.com/polarsen-io/padwan-ai/master/docs/static/logo-hood.png" alt="Padwan AI" width="120">
</p>

<h1 align="center">Padwan AI</h1>

<p align="center">
  Lightweight async client for OpenAI, Gemini, Mistral, Grok, Anthropic, ElevenLabs (experimental), Gradium (experimental), TypeSafe (JEV, experimental), and any OpenAI-compatible API.<br>
  One dependency (<a href="https://github.com/jawah/niquests">niquests</a>), TypedDict everywhere, HTTP/2 and HTTP/3 out of the box.
</p>

<p align="center">
  <a href="https://pypi.org/project/padwan-ai/"><img src="https://img.shields.io/pypi/v/padwan-ai" alt="PyPI version"></a>
  <a href="https://pypi.org/project/padwan-ai/"><img src="https://img.shields.io/pypi/pyversions/padwan-ai" alt="Python versions"></a>
  <a href="https://github.com/polarsen-io/padwan-ai/actions/workflows/ci.yml"><img src="https://github.com/polarsen-io/padwan-ai/actions/workflows/ci.yml/badge.svg?branch=master" alt="CI"></a>
</p>

<p align="center">
  <a href="https://polarsen-io.github.io/padwan-ai">Documentation</a> ·
  <a href="https://pypi.org/project/padwan-ai/">PyPI</a> ·
  <a href="https://github.com/polarsen-io/padwan-ai/blob/master/CHANGELOG.md">Changelog</a>
</p>

## Install

```bash
pip install padwan-ai
```

Extras: `[realtime]` for voice sessions, `[otel]` for OpenTelemetry, `[langfuse]` for the Langfuse adapter.

## Quickstart

Requires Python 3.13+. The provider is picked from the model name; only the matching `*_API_KEY` env var is needed
(`OPENAI_API_KEY` here). Behind a gateway? Set `PADWAN_BASE_URL` and `PADWAN_API_KEY` instead and every model routes
through it ([gateway mode](docs/clients/openai-compatible.md#unified-gateway-via-environment)).

```python
import asyncio

from padwan_ai import LLMClient


async def main() -> None:
    async with LLMClient(model="gpt-5.5") as client:
        response, usage = await client.complete_chat(
            [{"role": "user", "content": "Hello!"}]
        )
        print(response["content"])


asyncio.run(main())
```

The examples below skip the `asyncio.run(main())` wrapper; paste them into `python -m asyncio` or a notebook, or wrap
them the same way.

### Streaming

```python
from padwan_ai import ConversationState, LLMClient

state = ConversationState(system="You are a concise assistant.")
state.add_user_message("What's Python?")

async with LLMClient(model="gemini-3.5-flash") as client:
    chunks: list[str] = []
    async for text in client.stream_chat(state.messages):
        print(text, end="", flush=True)
        chunks.append(text)
    state.add_assistant_message("".join(chunks))
```

### Agent with tools

`AgentSession` runs the tool loop: call the model, dispatch tool calls, feed results back, repeat until a final answer. Tools come from typed Python functions or from MCP servers.

`@tool` validates plain types out of the box. Constraints and `Struct`/`BaseModel` types use `msgspec` or `pydantic`;
with both installed, pick one with `@tool(validator="msgspec")` or `PADWAN_TOOL_VALIDATOR=msgspec`.

```python
from padwan_ai import AgentSession, LLMClient, McpStdio
from padwan_ai.tools import tool


@tool
async def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


async with AgentSession(
    client=LLMClient(model="claude-sonnet-5"),
    mcp_tools=[add, McpStdio(command="uvx", args=["mcp-server-time"])],
    system="Use tools when helpful.",
) as session:
    print(await session.send("What is 2 + 3, and what time is it in Paris?"))
```

Typed final answers (`AgentOutput`), approval hooks, parallel tool execution and snapshot persistence are covered in the [agents guide](docs/agents.md).

### One-shot from the shell

```bash
uvx padwan-ai "Hello!" -m gpt-5.4-mini
```

For an interactive chat TUI use [`padwan-cli`](https://github.com/polarsen-io/padwan-cli).

## Providers

| Provider | Chat + streaming | Batch | Realtime voice | Transcription | TTS | Embeddings |
|----------|:-:|:-:|:-:|:-:|:-:|:-:|
| OpenAI | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ |
| Gemini | ✅ | ✅ | ✅ | ➖ | ✅ | ✅ |
| Anthropic | ✅ | ❌ | ➖ | ➖ | ➖ | ➖ |
| Mistral | ✅ | ❌ | ❌ | ✅ | ❌ | ✅ |
| Grok | ✅ | ✅ | ✅ | ➖ | ❌ | ➖ |
| Voyage AI | ➖ | ➖ | ➖ | ➖ | ➖ | ✅ |
| ElevenLabs (experimental) | ➖ | ➖ | ✅ | ✅ | ✅ | ➖ |
| Gradium (experimental) | ➖ | ➖ | ✅ | ✅ | ✅ | ➖ |
| OpenAI-compatible (`base_url=`) | ✅ | depends on the server | depends on the server | depends on the server | ❌ | depends on the server |

- ❌ = the provider offers it, not implemented yet.
- ➖ = the provider has no such API.
- Realtime: Gradium's is speech-to-speech translation, not a voice-agent session; ElevenLabs and Gradium also stream TTS and STT over WebSocket.

Thinking tokens stream separately through an `on_thought` callback on every client that exposes them. Per-provider details, multimodal input (images, audio, files) and embeddings: [docs/clients](docs/clients/), [docs/multimodal.md](docs/multimodal.md).

**TypeSafe (JEV, experimental)** structured evaluations (Noul, Choice, Score questions) use the standalone [`TypeSafeClient`](docs/clients/typesafe.md).

## More

- [**MCP**](docs/mcp.md) supports Streamable HTTP and stdio with automatic discovery and a legacy fallback. Install `jsonschema` for tools that declare an output schema.
- **Realtime voice**: `RealtimeClient` speech-to-speech over WebSocket for OpenAI, Gemini Live and Grok Voice. [docs/clients/openai.md](docs/clients/openai.md)
- **Text-to-speech**: `GeminiClient.generate_speech` for Gemini TTS models, single voice or scripted two-speaker dialogue. [docs/clients/gemini.md](docs/clients/gemini.md#text-to-speech)
- **Observability**: opt-in OpenTelemetry GenAI spans and metrics with `otel.instrument()`, or a one-call Langfuse adapter. Ships a Grafana dashboard. [docs/observability.md](docs/observability.md)
- **Gateway mode**: route every model through one OpenAI-compatible endpoint with `PADWAN_BASE_URL` and `PADWAN_API_KEY`. [docs/clients/openai-compatible.md](docs/clients/openai-compatible.md)
- **Testing agents**: `padwan_ai.testing.ScriptedClient` replays scripted responses, no API key needed. [docs/agents.md](docs/agents.md)

## Development

```bash
uv sync --all-extras --all-groups
just ci          # ruff + ty + pytest
just e2e         # live provider tests, keys from .env (see env.template)
just e2e --full  # same, plus a local vLLM server (Docker + NVIDIA GPU)
just docs        # serve the docs site locally
```
