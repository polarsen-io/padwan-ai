---
icon: simple/modelcontextprotocol
---

# Model Context Protocol (MCP)

`McpStreamable` connects over HTTP and `McpStdio` starts a local process. Both discover tools, follow every page of `tools/list` and refresh the same list in place when the server reports changes.

By default, both clients try `server/discover` for [MCP 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning). An older server can fall back to the [legacy handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle). Pass `mode="legacy"` to start with `initialize` directly. Read `mcp.protocol_version` inside the context to see which revision was selected.

## Quick start

When a tool declares an `outputSchema` (available as `tool.output_schema`), successful responses must include `structuredContent`. Tool errors (`isError: true`) pass through unchanged.

Install `jsonschema` (`uv add jsonschema`) to check the schema before sending the call and validate the returned content against it. Invalid schemas or results raise `RuntimeError`. Without the package, Padwan logs a warning on first use of each tool with an output schema and still checks for `structuredContent`.

```python
from padwan_ai import McpStreamable, McpStdio

# Streamable HTTP — remote MCP server (with optional bearer token)
async with McpStreamable(url="https://mcp.example.com/mcp", token="sk-...") as mcp:
    print(mcp.protocol_version)
    for tool in mcp.tools:
        print(tool.name, tool.description)
    result = await mcp.tools[0].handler({"query": "test"})

# Stdio — local subprocess
async with McpStdio(command="uvx", args=["my-mcp-server"]) as mcp:
    tool = next(t for t in mcp.tools if t.name == "search")
    result = await tool.handler({"query": "hello"})
```

## Feature comparison

| Feature | `McpStreamable` | `McpStdio` |
|---------|-----------------|------------|
| Tool discovery | ✅ | ✅ |
| Tool calls | ✅ | ✅ |
| Session management | Legacy HTTP | Process lifetime |
| SSE streaming | ✅ | — |
| Resumption with `Last-Event-ID` | Legacy HTTP | — |
| Bearer token auth | ✅ (`token`, `on_auth` refresh) | — |
| Progress notifications | ✅ (`on_progress`) | ✅ (`on_progress`) |
| Ping | ✅ | ✅ |
| Answers legacy server pings | ✅ | ✅ |
| Paginated `tools/list` | ✅ | ✅ |
| Request cancellation | Cancel the waiting task | Cancel the waiting task |

## Constructor parameters

### `McpStreamable`

| Parameter | Default | Description |
|---|---|---|
| `mode` | `"auto"` | Use discovery with legacy fallback, or set `"legacy"` to skip discovery. |
| `url` | required | MCP server endpoint. |
| `token` | `None` | Bearer token, sent as `Authorization: Bearer <token>`. |
| `on_progress` | `None` | Callback for `notifications/progress`. Also makes `tools/call` send `_meta.progressToken`. |
| `on_auth` | `None` | Callback to refresh `token` on HTTP 401 — see [Token refresh on 401](#token-refresh-on-401). |
| `client_name` / `client_version` | `"padwan-ai"` / package version | Sent in request metadata or the legacy handshake. |
| `name_prefix` | `None` | Namespace for this transport's tools used by `AgentSession` to avoid name collisions. |

### `McpStdio`

| Parameter | Default | Description |
|---|---|---|
| `mode` | `"auto"` | Use discovery with legacy fallback, or set `"legacy"` to skip discovery. |
| `command` | required | Executable to spawn. |
| `args` | `[]` | Arguments passed to `command`. |
| `env` | `None` | Variables to add to or override in the [inherited environment](#subprocess-environment). |
| `cwd` | `None` | Working directory for the subprocess. |
| `on_progress` | `None` | Same as `McpStreamable.on_progress`. |
| `client_name` / `client_version` | same defaults | Same as `McpStreamable`. |
| `name_prefix` | `None` | Same as `McpStreamable`. |

## Streamable HTTP

The client allows redirects that preserve the HTTP method and origin, including a same-host upgrade from HTTP to HTTPS on the default ports. It rejects redirects that introduce new credentials. Ordinary requests have a 30-second connect timeout and a five-minute read timeout. The background listener and tool subscription can idle indefinitely.

### Discovery and per-request metadata

With `2026-07-28`, each POST carries the protocol version, client info and capabilities in `params._meta`. HTTP headers identify the version and method. Tool calls also send `Mcp-Name` and mirror arguments marked with `x-mcp-header` in `Mcp-Param-*` headers. Both transports skip tools with invalid header annotations during modern discovery.

When the server advertises `tools.listChanged`, the client opens a [tool subscription](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/subscriptions). A dropped connection triggers up to five retries with delays of 1, 2, 4, 8 and 16 seconds. The client refreshes its tools when the server acknowledges the subscription, so it picks up changes made while disconnected. A final response ends the subscription. Closing the client cancels pending retries.

There is no separate GET listener or session DELETE. A call to `ping()` uses `server/discover` to check liveness.

### Legacy HTTP channels

The legacy client offers `2025-11-25` in `initialize`. It accepts that revision, `2025-06-18`, `2025-03-26` or `2024-11-05` and rejects unknown revisions. Subsequent requests carry the negotiated `MCP-Protocol-Version`.

```mermaid
flowchart LR
    subgraph client["McpStreamable client"]
        Caller["User code<br/>tool.handler"]
        RPC["_rpc<br/>foreground POST"]
        Listen["_listen<br/>background GET task"]
        Tools["tools list<br/>(_tools)"]
    end

    subgraph server["MCP server"]
        Endpoint["/mcp"]
    end

    Caller -->|1 await| RPC
    RPC -->|2 POST JSON-RPC| Endpoint
    Endpoint -->|3 response JSON or SSE| RPC
    RPC -->|4 result| Caller

    Listen -.->|GET SSE persistent| Endpoint
    Endpoint -.->|server-pushed notifications| Listen
    Listen -.->|tools list_changed, refresh| Tools
    Listen -.->|progress, on_progress callback| Caller
```

A POST returns JSON or an SSE stream. A background GET receives notifications even between calls. Both streams can carry progress, tool changes and [requests from the server](#requests-from-the-server). The listener has no read timeout.

Setting `on_progress` makes `tools/call` send `_meta.progressToken` with the request, so a spec-compliant server knows to emit `notifications/progress` for that call. Without `on_progress`, no token is sent and no progress notifications arrive.

### Legacy HTTP lifecycle

```mermaid
sequenceDiagram
    participant App as User code
    participant Client as McpStreamable
    participant Listener as _listen task
    participant Server as MCP server

    Note over App,Server: aenter
    App->>Client: async with McpStreamable
    Client->>Server: POST initialize
    Server-->>Client: result plus MCP-Session-Id header
    Client->>Server: POST notifications/initialized
    Client->>Server: POST tools/list
    Server-->>Client: tool list
    Client->>Listener: spawn background task
    Listener->>Server: GET /mcp (Accept text/event-stream)
    Server-->>Listener: SSE stream open

    Note over App,Server: Operation
    App->>Client: await tool.handler(args)
    Client->>Server: POST tools/call
    Server-->>Client: result (JSON or SSE)
    Client-->>App: return result

    Server-->>Listener: notifications/progress
    Listener->>App: on_progress(event)

    Server-->>Listener: notifications/tools/list_changed
    Listener->>Server: POST tools/list (refresh)
    Server-->>Listener: updated tool list

    Note over App,Server: aexit
    App->>Client: exit context
    Client->>Listener: cancel task
    Client->>Server: close session
```

If a request gets HTTP 404 with an active session, the client initializes once more and retries the request. On exit it sends `DELETE` if the server issued a session ID.

### Token refresh on 401

Set `on_auth` to refresh a bearer token when a request returns HTTP 401. The client stores the token returned by the sync or async callback and retries once. Notifications, server replies and the legacy GET listener do not invoke the callback.

```python
async def refresh(transport: McpStreamable) -> str:
    return await oauth.fetch_token(...)


async with McpStreamable(url="...", token=initial_token, on_auth=refresh) as mcp:
    ...
```

Without `on_auth`, a 401 raises `RuntimeError`.

### Legacy reconnection with `Last-Event-ID`

Each SSE response has its own cursor. If a legacy tool call loses its stream after receiving an event ID, the client resumes it with GET and `Last-Event-ID` without repeating the POST. Transient connection failures during resumption count toward the five GET attempts. A keep-alive without an ID preserves the cursor. An empty `id:` clears it. The listener uses its own cursor. Modern HTTP never replays interrupted tool calls.

```mermaid
sequenceDiagram
    participant Listener as _listen task
    participant Server as MCP server

    Listener->>Server: GET /mcp (no Last-Event-ID)
    Server-->>Listener: event id="evt-1"
    Note over Listener: _last_event_id = "evt-1"
    Server-->>Listener: event id="evt-2"
    Note over Listener: _last_event_id = "evt-2"
    Server--xListener: connection drops

    Note over Listener: retries < max_retries<br/>sleep(_retry_ms)

    Listener->>Server: GET /mcp<br/>Last-Event-ID: evt-2
    Server-->>Listener: event id="evt-3"<br/>(resumes after evt-2)
```

The listener stops on HTTP 405 or after five consecutive failures. It respects the server’s `retry` delay in milliseconds and defaults to three seconds. Ordinary calls remain available if the listener stops.

## `McpStdio` — single-pipe architecture

### Subprocess environment

The child now inherits only the Python SDK’s platform allowlist. On Unix this includes `HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM` and `USER`. Windows has its own [SDK allowlist](https://github.com/modelcontextprotocol/python-sdk/blob/v2.3.0/src/mcp/client/stdio.py#L40-L90). Pass any required credentials explicitly, for example `env={"MY_API_KEY": token}`. These entries override inherited values.

### Message routing

A single reader assembles newline-delimited JSON across chunks, including responses larger than 64 KiB. It routes server requests before matching replies by ID. When the reader stops, pending calls fail and subsequent calls raise immediately.

```mermaid
flowchart LR
    subgraph client["McpStdio parent process"]
        Caller["User code<br/>tool.handler"]
        RPC["_rpc<br/>writes to stdin"]
        Reader["_reader task<br/>reads stdout"]
        Pending["_pending<br/>id to Future map"]
        OnProg["on_progress callback"]
    end

    subgraph child["MCP server subprocess"]
        Stdin["stdin"]
        Stdout["stdout"]
    end

    Caller -->|await| RPC
    RPC -->|register Future by id| Pending
    RPC -->|write JSON line| Stdin
    Stdout -->|read line| Reader
    Reader -->|match id, resolve Future| Pending
    Pending -->|future result| Caller
    Reader -->|notification without id| OnProg
```

## Requests from the server

Both transports answer legacy `ping` requests with an empty result. The client advertises no sampling, elicitation or roots support. Unsupported legacy requests receive a JSON-RPC method-not-found error.

## Cancellation

Cancel the `asyncio.Task` awaiting `tool.handler(...)`. Modern HTTP closes the response stream. Stdio and legacy HTTP also send a best-effort `notifications/cancelled` message for that request before propagating `CancelledError`. The low-level `cancel(request_id)` method only sends that notification on transports that support it.

## See also

- [Streamable HTTP 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)
- [Legacy transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
- [Legacy lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)
- [MDN — Server-sent events: `Last-Event-ID`](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events#reconnection_and_last_event_id)
