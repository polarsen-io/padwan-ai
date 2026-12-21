from typing import get_args

import pytest

from padwan_ai.conversation import ChatMessage
from padwan_ai.errors import LLMError
from padwan_ai.mistral.client import MISTRAL_MODELS, MistralAudioModel, MistralClient


def test_mistral_model_literals_include_stable_drift_additions() -> None:
    assert {
        "mistral-5-0-flash",
        "mistral-5-0-nano",
        "mistral-5-flash",
        "mistral-5-nano",
    } <= MISTRAL_MODELS
    assert {
        "voxtral-mini-transcribe-3-1",
        "voxtral-mini-transcribe-realtime-3-1",
        "voxtral-mini-tts-3-1",
        "voxtral-small-transcribe-3-1",
    } <= set(get_args(MistralAudioModel))


def test_prepare_messages_converts_audio_parts():
    client = MistralClient(api_key="k")
    messages: list[ChatMessage] = [
        {"role": "system", "content": "be brief"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "transcribe this"},
                {
                    "type": "input_audio",
                    "input_audio": {"data": "UklGRg==", "format": "wav"},
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ],
        },
    ]

    prepared = client._prepare_messages(messages)

    assert prepared[0] is messages[0]
    assert prepared[1]["content"] == [
        {"type": "text", "text": "transcribe this"},
        {"type": "input_audio", "input_audio": "UklGRg=="},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="no-source"),
        pytest.param({"file": b"audio", "file_id": "id"}, id="two-sources"),
        pytest.param({"file": b"audio", "file_url": "http://x"}, id="file-and-url"),
    ],
)
async def test_transcribe_source_validation(kwargs: dict):
    client = MistralClient(api_key="k")
    async with client:
        with pytest.raises(LLMError, match="exactly one"):
            await client.transcribe(**kwargs)
