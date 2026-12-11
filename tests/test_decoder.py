import json
from contextlib import asynccontextmanager
from dataclasses import dataclass

import niquests
import pytest

from padwan_ai import OpenAIClient
from padwan_ai.anthropic.client import _check_resp as anthropic_check_resp
from padwan_ai.elevenlabs.client import ElevenLabsClient
from padwan_ai.errors import LLMError, TooManyRequestsError
from padwan_ai.gemini.client import _check_resp as gemini_check_resp
from padwan_ai.mcp import McpStreamable
from padwan_ai.openai.client import _check_resp as openai_check_resp


@dataclass
class FakeModel:
    name: str
    value: int


def _fake_decoder(raw: bytes) -> FakeModel:
    data = json.loads(raw)
    return FakeModel(name=data["name"], value=data["value"])


def _make_real_resp(status_code: int, body: bytes) -> niquests.Response:
    resp = niquests.Response()
    resp.status_code = status_code
    resp._content = body
    return resp


class _NiquestsJson:
    """niquests' own JSON backend, orjson whenever it is installed: padwan must not reach it."""

    JSONDecodeError = json.JSONDecodeError

    @staticmethod
    def loads(*_args, **_kwargs):
        raise AssertionError("niquests' JSON backend was used")

    dumps = loads


@pytest.fixture
def niquests_json_unused(monkeypatch):
    monkeypatch.setattr("niquests.models._json", _NiquestsJson)


@pytest.fixture(
    params=[
        pytest.param(openai_check_resp, id="openai"),
        pytest.param(gemini_check_resp, id="gemini"),
        pytest.param(anthropic_check_resp, id="anthropic"),
    ]
)
def check_resp(request):
    return request.param


def test_no_decoder_returns_json(check_resp, niquests_json_unused):
    resp = _make_real_resp(200, b'{"key": "value"}')
    assert check_resp(resp) == {"key": "value"}


def test_decoder_returns_typed_object(check_resp):
    resp = _make_real_resp(200, b'{"name": "test", "value": 42}')
    assert check_resp(resp, decoder=_fake_decoder) == FakeModel(name="test", value=42)


def test_decoder_receives_raw_bytes(check_resp):
    received: list[bytes] = []

    def spy_decoder(raw: bytes) -> dict:
        received.append(raw)
        return json.loads(raw)

    resp = _make_real_resp(200, b'{"x": 1}')
    assert check_resp(resp, decoder=spy_decoder) == {"x": 1}
    assert received == [b'{"x": 1}']


def test_decoder_validation_error_propagates(check_resp):
    def decoder(raw: bytes) -> FakeModel:
        raise ValueError("value must be an int")

    resp = _make_real_resp(200, b'{"value": "nope"}')
    with pytest.raises(ValueError, match="value must be an int"):
        check_resp(resp, decoder=decoder)


def test_decoder_empty_body_raises(check_resp):
    resp = _make_real_resp(200, b"")
    with pytest.raises(LLMError, match="Empty response body"):
        check_resp(resp, decoder=_fake_decoder)


@pytest.mark.parametrize(
    "check_fn, status, json_data, headers, exc_type",
    [
        pytest.param(
            openai_check_resp,
            429,
            {},
            {"retry-after": "10"},
            TooManyRequestsError,
            id="openai-429",
        ),
        pytest.param(
            openai_check_resp,
            500,
            {"error": "internal"},
            None,
            LLMError,
            id="openai-500",
        ),
        pytest.param(
            gemini_check_resp,
            500,
            {"error": {"message": "fail"}},
            None,
            LLMError,
            id="gemini-500",
        ),
        pytest.param(
            anthropic_check_resp,
            500,
            {"error": {"message": "fail"}},
            None,
            LLMError,
            id="anthropic-500",
        ),
    ],
)
def test_http_errors_raise_with_decoder(
    check_fn, status, json_data, headers, exc_type, make_resp
):
    resp = make_resp(status, json_data, headers)
    with pytest.raises(exc_type):
        check_fn(resp, decoder=_fake_decoder)


@asynccontextmanager
async def _client_session(client):
    async with client:
        yield client.session


@asynccontextmanager
async def _mcp_session():
    mcp = McpStreamable(url="https://x/mcp")
    try:
        yield mcp._http
    finally:
        await mcp._http.close()


@pytest.mark.parametrize(
    "open_session, expected",
    [
        pytest.param(
            lambda: _client_session(OpenAIClient(api_key="k")),
            {"a": 1},
            id="llm-client",
        ),
        pytest.param(
            lambda: _client_session(
                OpenAIClient(api_key="k", json_encoder=lambda obj: b'{"custom": true}')
            ),
            {"custom": True},
            id="llm-client-custom-encoder",
        ),
        pytest.param(
            lambda: _client_session(ElevenLabsClient(api_key="k")),
            {"a": 1},
            id="standalone-client",
        ),
        pytest.param(_mcp_session, {"a": 1}, id="mcp"),
    ],
)
async def test_json_payloads_skip_niquests_backend(
    open_session, expected, niquests_json_unused
):
    async with open_session() as session:
        req = session.prepare_request(
            niquests.Request("POST", "https://x/", json={"a": 1})
        )
    assert json.loads(req.body) == expected
