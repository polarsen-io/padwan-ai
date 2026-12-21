import asyncio
import contextlib
import functools
import inspect
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Literal, Self
from urllib.parse import urlparse

import niquests
from urllib3 import Timeout
from urllib3.exceptions import ProtocolError

from .._base import _SseExtension, to_sse_url as _to_sse_url
from .._json import (
    dumps_bytes as _json_dumps_bytes,
    loads as _json_loads,
    loads_body as _json_loads_body,
)
from ..logs import log
from .client import (
    _MODERN_VERSION,
    __version__,
    _cancel_on_abort,
    _cancel_task,
    _is_request,
    _McpClient,
    _reply_to,
    _rpc_result,
    _RpcError,
    _sanitize_prefix,
)
from .headers import HeaderMap, header_value, param_headers
from .types import (
    McpTool,
    ProgressEvent,
    _JsonRpcNotification,
    _JsonRpcOutgoing,
    _JsonRpcReply,
    _Notification,
    _RpcMethod,
)

type OnAuth = Callable[["McpStreamable"], str | Awaitable[str]]

# Notifications also accept both reply formats.
_ACCEPT_POST = "application/json, text/event-stream"
_MAX_LISTEN_RETRIES = 5
_DEFAULT_RETRY_MS = 3_000
_SUBSCRIPTION_STABLE_S = 60.0
# no read timeout: the notification stream idles by design
_LISTEN_TIMEOUT = Timeout(connect=30, read=None)


def _is_transient(exc: Exception) -> bool:
    """Distinguish a dropped connection from permanent Niquests errors."""
    if isinstance(exc, niquests.HTTPError):
        return exc.response is not None and exc.response.status_code in (
            HTTPStatus.BAD_GATEWAY,
            HTTPStatus.SERVICE_UNAVAILABLE,
            HTTPStatus.GATEWAY_TIMEOUT,
        )
    if isinstance(exc, (niquests.exceptions.SSLError, niquests.exceptions.ProxyError)):
        return False
    if isinstance(exc, niquests.RequestException):
        return isinstance(
            exc, (niquests.ConnectionError, niquests.exceptions.ChunkedEncodingError)
        )
    return isinstance(exc, (OSError, ProtocolError))


@dataclass
class _SseCursor:
    """Track resumption metadata for a single SSE stream."""

    last_event_id: str | None = None
    retry_ms: int = _DEFAULT_RETRY_MS

    async def messages(
        self, response: niquests.AsyncResponse
    ) -> AsyncGenerator[dict[str, Any]]:
        ext = response.extension
        if ext is None:
            raise RuntimeError("SSE extension not available on response")
        if self.last_event_id and isinstance(ext, _SseExtension):
            ext.resume_from(self.last_event_id)
        while not ext.closed:
            try:
                event = await ext.next_payload()
            except (OSError, ProtocolError) as exc:
                if not self.last_event_id or not _is_transient(exc):
                    raise
                return
            if event is None:
                return
            self.last_event_id = event.id or None
            if event.retry is not None and event.retry >= 0:
                self.retry_ms = event.retry
            if not event.data:
                continue
            try:
                data = _json_loads(event.data)
            except ValueError:
                log.warning("MCP: ignoring malformed SSE event")
                continue
            if isinstance(data, dict):
                yield data


def _http_url(url: str) -> str:
    """Compare SSE and HTTP origins using the underlying transport scheme."""
    scheme, _, rest = url.partition("://")
    if scheme in ("http", "https"):
        return url
    protocol, _, implementation = scheme.partition("+")
    if (
        protocol not in _SseExtension.supported_schemes()
        or implementation != _SseExtension.implementation()
    ):
        raise RuntimeError("Unsupported MCP redirect scheme")
    return f"{_SseExtension.scheme_to_http_scheme(protocol)}://{rest}"


class _McpSession(niquests.AsyncSession):
    """Apply MCP redirect rules to every request, including listener and cleanup."""

    def __init__(self) -> None:
        super().__init__(
            json_encoder=_json_dumps_bytes, timeout=Timeout(connect=30, read=300)
        )

    def should_strip_auth(self, old_url: str, new_url: str) -> bool:
        return super().should_strip_auth(_http_url(old_url), _http_url(new_url))

    def rebuild_method(
        self, prepared_request: niquests.PreparedRequest, response: niquests.Response
    ) -> None:
        method = prepared_request.method
        super().rebuild_method(prepared_request, response)
        source, target = response.url, prepared_request.url
        if not source or not target or prepared_request.method != method:
            raise RuntimeError("MCP redirect would change the request method")
        userinfo = urlparse(target).netloc.rpartition("@")[0]
        if self.should_strip_auth(source, target) or (
            userinfo and userinfo != urlparse(source).netloc.rpartition("@")[0]
        ):
            raise RuntimeError("MCP redirect would change the origin or credentials")
        # Absolute HTTP redirects would otherwise lose the SSE extension.
        if _http_url(source) != source:
            prepared_request.url = _to_sse_url(_http_url(target))


@dataclass
class McpStreamable(_McpClient):
    """Streamable HTTP client with discovery and legacy session support."""

    url: str
    token: str | None = field(default=None, repr=False)
    on_progress: Callable[[ProgressEvent], Any] | None = None
    on_auth: OnAuth | None = None
    """Return a fresh bearer token on HTTP 401, or raise to abort the retry."""
    client_name: str = "padwan-ai"
    client_version: str = __version__
    name_prefix: str | None = None
    """Prefix tool names explicitly, or let AgentSession resolve collisions."""
    mode: Literal["auto", "legacy"] = field(default="auto", kw_only=True)
    _otel_mcp_session_start: float | None = field(
        init=False, default=None, repr=False, compare=False
    )
    _tools: list[McpTool] = field(init=False, default_factory=list)
    _http: niquests.AsyncSession = field(init=False, default_factory=_McpSession)
    _param_headers: dict[str, HeaderMap] = field(
        init=False, default_factory=dict, repr=False
    )
    _session_id: str | None = field(init=False, default=None)
    _bg_task: asyncio.Task[None] | None = field(init=False, default=None)
    _listener: _SseCursor = field(init=False, default_factory=_SseCursor)

    @functools.cached_property
    def _sse_url(self) -> str:
        return _to_sse_url(self.url)

    @property
    def is_open(self) -> bool:
        """True once negotiation has completed."""
        return self._protocol_version is not None

    @property
    def auto_prefix(self) -> str:
        """Use the URL host to disambiguate tool names."""
        host = urlparse(self.url).hostname or "mcp"
        return _sanitize_prefix(host)

    @property
    def label(self) -> str:
        """Human-readable identifier for display; returns the configured URL."""
        return self.url

    async def __aenter__(self) -> Self:
        if self.is_open:
            raise RuntimeError(
                "McpStreamable is already open; re-entering is not supported"
            )
        try:
            await self._initialize()
            await self._refresh_tools()
            if not self._modern:
                self._bg_task = asyncio.create_task(self._listen())
        except BaseException:
            # Failed context entry skips __aexit__ and can leave a session open.
            try:
                await self.__aexit__(None, None, None)
            except Exception:
                log.exception("MCP cleanup after failed startup raised")
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        try:
            await self._stop_subscription()
            await self._stop_listener()

            if self._session_id:
                await self._http.delete(self.url, headers=self._headers())
        except Exception:
            log.warning("MCP session cleanup failed", exc_info=True)
            raise
        finally:
            await self._http.close()
            # A subsequent context entry starts a new session.
            self._param_headers.clear()
            self._session_id = None
            self._protocol_version = None
            self._listener = _SseCursor()
            self._http = _McpSession()

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": accept}
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        if self._session_id:
            headers["MCP-Session-Id"] = self._session_id
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _post(self, payload: _JsonRpcOutgoing) -> niquests.AsyncResponse:
        headers = self._headers(accept=_ACCEPT_POST)
        method = payload.get("method")
        if isinstance(method, str) and (self._modern or method == "server/discover"):
            headers["MCP-Protocol-Version"] = _MODERN_VERSION
            headers["Mcp-Method"] = method
            if method == "tools/call":
                name = payload.get("params", {}).get("name")
                if not isinstance(name, str):
                    raise ValueError("Missing MCP tool name")
                headers["Mcp-Name"] = header_value(name)
                if mapping := self._param_headers.get(name):
                    arguments = payload.get("params", {}).get("arguments", {})
                    headers.update(param_headers(mapping, arguments))
        return await self._http.post(
            self._sse_url,
            json=payload,
            headers=headers,
            stream=True,
            timeout=_LISTEN_TIMEOUT
            if payload.get("method") == "subscriptions/listen"
            else None,
        )

    async def _listen_for_changes(self) -> None:
        """Reopen dropped HTTP subscriptions with bounded backoff."""
        clock = asyncio.get_running_loop().time
        failures = 0
        while True:
            opened = clock()
            try:
                await super()._listen_for_changes()
                return
            except Exception as exc:
                if clock() - opened >= _SUBSCRIPTION_STABLE_S:
                    failures = 0
                if failures >= _MAX_LISTEN_RETRIES or not _is_transient(exc):
                    raise
            await asyncio.sleep(2**failures)
            failures += 1

    async def _on_server_message(
        self, msg: dict[str, Any], *, subscription: bool = False
    ) -> None:
        """Answer a server request, or act on a server notification."""
        method = msg.get("method")
        if _is_request(msg):
            if self._modern:
                return
            try:
                await self._send(_reply_to(msg))
            except Exception:
                log.warning("MCP: failed to answer server %s", method, exc_info=True)
        elif method == _Notification.TOOLS_CHANGED or (
            subscription and method == _Notification.SUBSCRIPTION_ACK
        ):
            if method == _Notification.SUBSCRIPTION_ACK and not msg.get(
                "params", {}
            ).get("notifications", {}).get("toolsListChanged"):
                log.warning("MCP server declined tool change notifications")
                return
            try:
                await self._refresh_tools()
            except Exception as exc:
                if subscription and _is_transient(exc):
                    raise
                log.warning("MCP tool refresh failed", exc_info=True)
        elif method == _Notification.PROGRESS and msg.get("params"):
            if self.on_progress is not None:
                self.on_progress(msg["params"])

    async def _rpc(
        self,
        method: _RpcMethod,
        params: Mapping[str, Any] | None = None,
        *,
        _reinit: bool = True,
        _reauth: bool = True,
    ) -> Any:
        """Retry once per failure type for expired credentials or a missing session."""
        req_id = uuid.uuid4().hex
        payload = self._request(req_id, method, params)
        async with _cancel_on_abort(self.cancel, req_id, method):
            r = await self._post(payload)
        # Release the rejected stream before recovering, which sends new requests.
        async with r:
            unauthorized = r.status_code == HTTPStatus.UNAUTHORIZED
            expired = (
                r.status_code == HTTPStatus.NOT_FOUND
                and bool(self._session_id)
                and _reinit
            )
            if not unauthorized and not expired:
                return await self._read_response(r, req_id, method)
        if expired:
            was_listening = self._bg_task is not None
            await self._stop_listener()
            self._session_id = None
            self._protocol_version = None
            self._listener = _SseCursor()
            await self._initialize_legacy()
            if was_listening:
                self._bg_task = asyncio.create_task(self._listen())
            return await self._rpc(method, params, _reinit=False, _reauth=_reauth)
        if self.on_auth is None or not _reauth:
            raise RuntimeError("MCP server requires authorization (HTTP 401)")
        token = self.on_auth(self)
        if inspect.isawaitable(token):
            token = await token
        self.token = token
        return await self._rpc(method, params, _reinit=_reinit, _reauth=False)

    async def _read_response(
        self, response: niquests.AsyncResponse, request_id: str, method: _RpcMethod
    ) -> Any:
        ct = response.headers.get("content-type", "").lower()
        status = response.status_code
        if status == HTTPStatus.ACCEPTED:
            raise _RpcError({"code": -32600, "message": "No response to MCP request"})
        if status is not None and status >= HTTPStatus.BAD_REQUEST:
            if "application/json" in ct:
                with contextlib.suppress(ValueError):
                    body = _json_loads_body(await response.content)
                    if isinstance(body, dict) and isinstance(body.get("error"), dict):
                        raise _RpcError(body["error"])
            if (
                method == "server/discover"
                and status < HTTPStatus.INTERNAL_SERVER_ERROR
            ):
                raise _RpcError({"code": status, "message": "Discovery rejected"})
        response.raise_for_status()
        if method == "initialize":
            self._session_id = response.headers.get("MCP-Session-Id")
        async with _cancel_on_abort(self.cancel, request_id, method):
            if "text/event-stream" in ct:
                return await self._read_sse_response(response, request_id, method)
            data: dict[str, Any] = _json_loads_body(await response.content)
        return _rpc_result(data, request_id)

    async def _read_sse_response(
        self, response: niquests.AsyncResponse, request_id: str, method: _RpcMethod
    ) -> Any:
        """Resume only the interrupted legacy POST, never the notification listener."""
        cursor = _SseCursor()
        listener = self._listener
        subscription = method == "subscriptions/listen"
        error: Exception | None = None
        for attempt in range(_MAX_LISTEN_RETRIES + 1):
            if attempt:
                await asyncio.sleep(cursor.retry_ms / 1000)
                if self._listener is not listener or not cursor.last_event_id:
                    break
                headers = self._headers(accept="text/event-stream")
                headers["Last-Event-ID"] = cursor.last_event_id
                try:
                    response = await self._http.get(
                        self._sse_url, headers=headers, stream=True
                    )
                except (OSError, ProtocolError) as exc:
                    if not _is_transient(exc):
                        raise
                    error = exc
                    continue
                error = None
            async with response if attempt else contextlib.nullcontext(response):
                response.raise_for_status()
                async for data in cursor.messages(response):
                    if "result" in data or "error" in data:
                        return _rpc_result(data, request_id)
                    await self._on_server_message(data, subscription=subscription)
            if not cursor.last_event_id or self._modern or method == "server/discover":
                break
        if subscription:
            raise ConnectionError("MCP subscription stream ended unexpectedly")
        raise RuntimeError("SSE stream ended without a JSON-RPC response") from error

    async def _stop_listener(self) -> None:
        if self._bg_task is not asyncio.current_task():
            await _cancel_task(self._bg_task)
        self._bg_task = None

    async def _listen(self, max_retries: int = _MAX_LISTEN_RETRIES) -> None:
        """Listen for legacy server notifications until the session ends."""
        retries = 0
        cursor = self._listener
        while retries < max_retries and cursor is self._listener:
            try:
                headers = self._headers(accept="text/event-stream")
                if cursor.last_event_id:
                    headers["Last-Event-ID"] = cursor.last_event_id
                response = await self._http.get(
                    self._sse_url, headers=headers, stream=True, timeout=_LISTEN_TIMEOUT
                )
                async with response:
                    if response.status_code == HTTPStatus.METHOD_NOT_ALLOWED:
                        return
                    response.raise_for_status()
                    if response.extension is None:
                        return
                    async for msg in cursor.messages(response):
                        await self._on_server_message(msg)
                        if cursor is not self._listener:
                            return
                        retries = 0
            except Exception:
                log.warning("MCP GET listener error", exc_info=True)
            retries += 1
            if retries < max_retries:
                await asyncio.sleep(cursor.retry_ms / 1000)
        if cursor is self._listener:
            log.warning("MCP GET listener stopped after %d failures", max_retries)

    async def cancel(self, request_id: str, reason: str | None = None) -> None:
        # Modern HTTP signals cancellation by closing the request stream.
        if not self._modern:
            await super().cancel(request_id, reason)

    async def _send(self, msg: _JsonRpcNotification | _JsonRpcReply) -> None:
        """POST a message the server answers with 202 and no body."""
        r = await self._post(msg)
        async with r:
            r.raise_for_status()
