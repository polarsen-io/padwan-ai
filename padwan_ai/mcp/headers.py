import re
from base64 import b64encode
from collections.abc import Mapping
from typing import Any

type HeaderMap = dict[tuple[str, ...], str]

_ANNOTATION = "x-mcp-header"
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_PRINTABLE_ASCII = re.compile(r"[\x20-\x7e]*")
_SENTINEL = re.compile(r"=\?base64\?.*\?=")
_MAX_SAFE_INT = (1 << 53) - 1

# Only schema-bearing keywords may contain annotations.
_SCHEMA_CHILD = {
    "items",
    "contains",
    "unevaluatedItems",
    "additionalProperties",
    "propertyNames",
    "unevaluatedProperties",
    "not",
    "if",
    "then",
    "else",
    "contentSchema",
}
_SCHEMA_LIST = {"allOf", "anyOf", "oneOf", "prefixItems"}
_SCHEMA_MAP = {"patternProperties", "dependentSchemas", "$defs", "definitions"}


def header_map(schema: dict[str, Any]) -> HeaderMap:
    """Map statically reachable property paths to validated parameter header tokens."""
    result: HeaderMap = {}
    seen: set[str] = set()
    pending: list[tuple[tuple[str, ...] | None, Any]] = [((), schema)]
    while pending:
        path, node = pending.pop()
        if not isinstance(node, dict):
            continue
        if _ANNOTATION in node:
            if not path:
                raise ValueError(f"{_ANNOTATION} must be reachable through properties")
            name = node[_ANNOTATION]
            where = ".".join(path)
            if not isinstance(name, str) or not _TOKEN.fullmatch(name):
                raise ValueError(
                    f"{_ANNOTATION} on {where!r} must be an HTTP field-name token"
                )
            if node.get("type") not in ("string", "integer", "boolean"):
                raise ValueError(
                    f"{_ANNOTATION} on {where!r} requires a string, integer, or boolean type"
                )
            if name.lower() in seen:
                raise ValueError(f"{_ANNOTATION} on {where!r} duplicates {name!r}")
            seen.add(name.lower())
            result[path] = name
        for key, child in node.items():
            if key == "properties" and isinstance(child, dict):
                pending.extend(
                    ((None if path is None else (*path, name)), sub)
                    for name, sub in child.items()
                )
            elif key in _SCHEMA_CHILD:
                pending.append((None, child))
            elif key in _SCHEMA_LIST and isinstance(child, list):
                pending.extend((None, sub) for sub in child)
            elif key in _SCHEMA_MAP and isinstance(child, dict):
                pending.extend((None, sub) for sub in child.values())
    return result


def header_value(value: str) -> str:
    """Encode a string that cannot round-trip verbatim in an HTTP header."""
    if (
        _PRINTABLE_ASCII.fullmatch(value)
        and value == value.strip()
        and not _SENTINEL.fullmatch(value)
    ):
        return value
    encoded = b64encode(value.encode("utf-8")).decode("ascii")
    return f"=?base64?{encoded}?="


def param_headers(mapping: HeaderMap, arguments: Mapping[str, Any]) -> dict[str, str]:
    """Mirror present, representable argument values into their parameter headers."""
    headers: dict[str, str] = {}
    for path, name in mapping.items():
        value: Any = arguments
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, str):
            rendered = value
        elif (
            isinstance(value, int | float)
            and abs(value) <= _MAX_SAFE_INT
            and value == int(value)
        ):
            rendered = str(value)
        else:
            continue
        headers[f"Mcp-Param-{name}"] = header_value(rendered)
    return headers
