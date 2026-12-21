import asyncio
import os
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Self

from .._json import dumps as _json_dumps, loads as _json_loads
from ..logs import log
from .client import (
    _JSONRPC,
    __version__,
    _cancel_on_abort,
    _cancel_task,
    _is_request,
    _McpClient,
    _reply_to,
    _rpc_result,
    _sanitize_prefix,
)
from .types import (
    McpTool,
    ProgressEvent,
    _JsonRpcNotification,
    _JsonRpcOutgoing,
    _Notification,
    _RpcMethod,
)

_READ_SIZE = 64 * 1024
_INHERITED_ENV = (
    (
        "APPDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "USERNAME",
        "USERPROFILE",
    )
    if sys.platform == "win32"
    else ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
)


async def read_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """Yield lines without delimiters, including an unterminated final line."""
    pending = bytearray()
    while chunk := await stream.read(_READ_SIZE):
        *lines, remainder = chunk.split(b"\n")
        for line in lines:
            if pending:
                pending.extend(line)
                line = bytes(pending)
                pending.clear()
            yield line
        pending.extend(remainder)
    if pending:
        yield bytes(pending)


def server_environment(env: dict[str, str] | None) -> dict[str, str]:
    """Overlay explicit server variables on the SDK's inherited allowlist."""
    inherited = {
        name: value
        for name in _INHERITED_ENV
        if (value := os.environ.get(name)) is not None and not value.startswith("()")
    }
    if env is not None:
        inherited.update(env)
    return inherited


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
