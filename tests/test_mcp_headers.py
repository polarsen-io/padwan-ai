from contextlib import nullcontext
from typing import Any

import pytest
from mcp.shared.inbound import (
    encode_header_value,
    find_invalid_x_mcp_header,
    mcp_param_headers,
    x_mcp_header_map,
)

from padwan_ai._mcp_headers import HeaderMap, header_map, header_value, param_headers


def _object(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


_ROUTE = {"type": "string", "x-mcp-header": "Route"}


@pytest.mark.parametrize(
    "schema, valid",
    [
        pytest.param(
            _object(location=_object(region=_ROUTE)), True, id="nested-property"
        ),
        pytest.param(
            {**_object(region={"type": "string"}), "default": _ROUTE},
            True,
            id="instance-data",
        ),
        pytest.param(_ROUTE, False, id="root-annotation"),
        pytest.param(
            _object(a=_ROUTE, b=_object(c={**_ROUTE, "x-mcp-header": "route"})),
            False,
            id="case-insensitive-duplicate",
        ),
        pytest.param(
            _object(region={**_ROUTE, "x-mcp-header": "bad\r\nname"}),
            False,
            id="invalid-token",
        ),
        pytest.param(
            _object(region={**_ROUTE, "x-mcp-header": ""}), False, id="empty-token"
        ),
        pytest.param(
            _object(region={**_ROUTE, "x-mcp-header": None}),
            False,
            id="non-string-token",
        ),
        pytest.param(
            _object(region={**_ROUTE, "type": "number"}), False, id="number-schema"
        ),
        pytest.param(
            _object(region={**_ROUTE, "type": ["string", "null"]}),
            False,
            id="union-type",
        ),
        pytest.param(
            _object(region={"type": "array", "items": _ROUTE}), False, id="under-array"
        ),
        pytest.param(
            _object(region={"anyOf": [_ROUTE, {"type": "null"}]}),
            False,
            id="under-composition",
        ),
        pytest.param(
            {**_object(region={"$ref": "#/$defs/region"}), "$defs": {"region": _ROUTE}},
            False,
            id="under-definition",
        ),
    ],
)
def test_header_map_matches_sdk(schema: dict[str, Any], valid: bool):
    assert (find_invalid_x_mcp_header(schema) is None) is valid
    with nullcontext() if valid else pytest.raises(ValueError, match="x-mcp-header"):
        assert header_map(schema) == x_mcp_header_map(schema)


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"location": {"region": "us west"}}, id="string"),
        pytest.param({"location": {"region": False}}, id="boolean"),
        pytest.param(
            {"location": {"region": -(2**53 - 1)}}, id="safe-integer-boundary"
        ),
        pytest.param({"location": {"region": 42.0}}, id="integer-valued-float"),
        pytest.param({"location": {"region": None}}, id="null"),
        pytest.param({"location.region": "other"}, id="exact-path-missing"),
        pytest.param({"location": {"region": []}}, id="non-scalar"),
    ],
)
def test_param_headers_match_sdk(arguments: dict[str, Any]):
    mapping: HeaderMap = {("location", "region"): "Route"}
    assert param_headers(mapping, arguments) == mcp_param_headers(mapping, arguments)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(2**53, id="out-of-range-integer"),
        pytest.param(1.5, id="fraction"),
    ],
)
def test_param_headers_omit_numbers_outside_the_spec(value: int | float):
    assert param_headers({("value",): "Route"}, {"value": value}) == {}


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("a tool", id="plain-ascii"),
        pytest.param("", id="empty"),
        pytest.param("été", id="utf8"),
        pytest.param(" a ", id="padding"),
        pytest.param("a\r\nb", id="line-break"),
        pytest.param("a\tb", id="tab"),
        pytest.param("=?base64?literal?=", id="sentinel"),
    ],
)
def test_header_value_matches_sdk(value: str):
    assert header_value(value) == encode_header_value(value)
