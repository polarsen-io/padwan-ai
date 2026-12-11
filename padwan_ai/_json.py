from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from json import dumps, loads
else:
    try:
        import meteorjson

        loads = meteorjson.loads

        def dumps(obj: Any) -> str:
            return meteorjson.dumps(obj).decode()
    except ImportError:
        from json import dumps, loads

__all__ = ("dumps", "loads")
