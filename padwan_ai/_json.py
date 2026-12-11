from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from json import dumps, loads

    def dumps_bytes(obj: Any) -> bytes: ...
else:
    try:
        import meteorjson as _orjson

        loads = _orjson.loads
        dumps_bytes = _orjson.dumps

        def dumps(obj: Any) -> str:
            return _orjson.dumps(obj).decode()
    except ImportError:
        import json as _json
        from json import dumps, loads

        def dumps_bytes(obj: Any) -> bytes:
            return _json.dumps(obj, allow_nan=False).encode()


def loads_body(body: bytes | None) -> Any:
    """Parse a response body; niquests' `Response.json()` would use orjson whenever it is installed."""
    return loads(body or b"")


__all__ = ("dumps", "dumps_bytes", "loads", "loads_body")
