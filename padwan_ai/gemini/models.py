from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

__all__ = (
    "CompletionBody",
    "Content",
    "FunctionCall",
    "FunctionCallPart",
    "FunctionCallingConfig",
    "FunctionDeclaration",
    "FunctionResponse",
    "FunctionResponsePart",
    "GeminiPart",
    "GeminiTool",
    "InlineData",
    "InlineDataPart",
    "Part",
    "StreamBody",
    "SystemInstruction",
    "GenerationConfig",
    "ThinkingConfig",
    "ToolConfig",
    # Batch types
    "BatchState",
    "BatchStats",
    "BatchJobMetadata",
    "BatchJobResponse",
    "ListBatchesResponse",
    "InlinedResponse",
    "BatchDestination",
    "BatchRequestPayload",
    # Live (realtime) types
    "AudioTranscriptionConfig",
    "AutomaticActivityDetection",
    "LiveGenerationConfig",
    "LiveSetup",
    "LiveSetupMessage",
    "MultiSpeakerVoiceConfig",
    "PrebuiltVoiceConfig",
    "RealtimeInputConfig",
    "SpeakerVoiceConfig",
    "SpeechConfig",
    "SpeechMetadata",
    "VoiceConfig",
)


# Batch job states (normalized from BATCH_STATE_* to JOB_STATE_*)
BatchState = Literal[
    "JOB_STATE_UNSPECIFIED",
    "JOB_STATE_PENDING",
    "JOB_STATE_QUEUED",
    "JOB_STATE_RUNNING",
    "JOB_STATE_SUCCEEDED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLING",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
]


class BatchStats(TypedDict, total=False):
    """Batch statistics from Gemini API."""

    pendingRequestCount: str
    requestCount: str
    successfulRequestCount: str
    failedRequestCount: str


class BatchJobMetadata(TypedDict, total=False):
    """Metadata for a batch job."""

    state: str
    displayName: str
    model: str
    createTime: str
    updateTime: str
    startTime: str
    endTime: str
    batchStats: BatchStats


class BatchJobResponse(TypedDict, total=False):
    """Response from batch job creation/get endpoints."""

    name: str
    metadata: BatchJobMetadata
    error: dict


class ListBatchesResponse(TypedDict, total=False):
    """Response from GET /batches."""

    operations: list[BatchJobResponse]
    nextPageToken: str


class InlinedResponse(TypedDict):
    """Single inlined response in batch results."""

    key: str
    response: dict  # GenerateContentResponseDict


class BatchDestination(TypedDict, total=False):
    """Destination for batch results."""

    file_name: str
    inlined_responses: list[InlinedResponse]


class BatchRequestPayload(TypedDict, total=False):
    """Payload for a single request in a batch."""

    contents: list[Content]
    generationConfig: NotRequired[GenerationConfig]
    systemInstruction: NotRequired[SystemInstruction]


# Embeddings


class EmbedContentRequest(TypedDict):
    """One entry of a `batchEmbedContents` call."""

    model: str
    content: Content
    taskType: NotRequired[str]
    title: NotRequired[str]
    outputDimensionality: NotRequired[int]


class BatchEmbedContentsBody(TypedDict):
    requests: list[EmbedContentRequest]


class ContentEmbedding(TypedDict):
    values: list[float]


class EmbedContentsResponse(TypedDict):
    """Response from `POST /models/{model}:batchEmbedContents`; vectors follow input order."""

    embeddings: list[ContentEmbedding]


# Content parts


class SpeechMetadata(TypedDict, total=False):
    speaker: str
    style: str


class Part(TypedDict):
    text: str
    speechMetadata: NotRequired[SpeechMetadata]


class InlineData(TypedDict):
    mimeType: str
    data: str


class InlineDataPart(TypedDict):
    inlineData: InlineData


class FunctionCall(TypedDict):
    name: str
    args: dict[str, Any]
    id: NotRequired[str]


class FunctionCallPart(TypedDict):
    functionCall: FunctionCall
    thoughtSignature: NotRequired[str]


class FunctionResponse(TypedDict):
    id: NotRequired[str]
    name: str
    response: dict[str, Any]


class FunctionResponsePart(TypedDict):
    functionResponse: FunctionResponse


GeminiPart = Part | InlineDataPart | FunctionCallPart | FunctionResponsePart


class Content(TypedDict):
    role: Literal["user", "model"]
    parts: list[GeminiPart]


class SystemInstruction(TypedDict):
    parts: list[Part]


class ThinkingConfig(TypedDict, total=False):
    includeThoughts: bool
    thinkingBudget: int
    thinkingLevel: Literal[
        "THINKING_LEVEL_UNSPECIFIED",
        "LOW",
        "MEDIUM",
        "HIGH",
    ]


class FunctionDeclaration(TypedDict):
    name: str
    description: str
    parameters: NotRequired[dict[str, Any]]
    # JSON Schema as-is; `parameters` is Gemini's OpenAPI subset. Mutually exclusive.
    parametersJsonSchema: NotRequired[dict[str, Any]]


class GeminiTool(TypedDict):
    function_declarations: list[FunctionDeclaration]


class FunctionCallingConfig(TypedDict, total=False):
    mode: Literal["AUTO", "ANY", "NONE"]
    allowed_function_names: list[str]


class ToolConfig(TypedDict, total=False):
    function_calling_config: FunctionCallingConfig


class GenerationConfig(TypedDict, total=False):
    responseMimeType: Literal["application/json"]
    responseSchema: dict[str, Any]
    temperature: float
    topP: float
    topK: int
    stopSequences: list[str]
    maxOutputTokens: int
    thinkingConfig: ThinkingConfig
    responseModalities: list[Literal["TEXT", "AUDIO"]]
    speechConfig: SpeechConfig


class StreamBody(TypedDict):
    model: NotRequired[str]
    contents: list[Content]
    temperature: NotRequired[float]
    systemInstruction: NotRequired[SystemInstruction]
    tools: NotRequired[list[GeminiTool]]
    toolConfig: NotRequired[ToolConfig]
    generationConfig: NotRequired[GenerationConfig]


class CompletionBody(TypedDict):
    model: NotRequired[str]
    contents: list[Content]
    systemInstruction: NotRequired[SystemInstruction]
    generationConfig: NotRequired[GenerationConfig]
    tools: NotRequired[list[GeminiTool]]
    toolConfig: NotRequired[ToolConfig]


# Live (realtime) wire shapes of BidiGenerateContentSetup; camelCase keys as
# the ws API expects, mapped to google-genai's snake_case types by tests.


class PrebuiltVoiceConfig(TypedDict):
    voiceName: str


class VoiceConfig(TypedDict):
    prebuiltVoiceConfig: PrebuiltVoiceConfig


class SpeakerVoiceConfig(TypedDict):
    speaker: str
    voiceConfig: VoiceConfig


class MultiSpeakerVoiceConfig(TypedDict):
    speakerVoiceConfigs: list[SpeakerVoiceConfig]


class SpeechConfig(TypedDict):
    voiceConfig: NotRequired[VoiceConfig]
    multiSpeakerVoiceConfig: NotRequired[MultiSpeakerVoiceConfig]
    languageCode: NotRequired[str]
    textNormalization: NotRequired[
        Literal["TEXT_NORMALIZATION_UNSPECIFIED", "AUTO", "ENABLED", "DISABLED"]
    ]


class LiveGenerationConfig(TypedDict):
    responseModalities: list[str]
    speechConfig: SpeechConfig


class AutomaticActivityDetection(TypedDict, total=False):
    disabled: bool
    startOfSpeechSensitivity: str
    endOfSpeechSensitivity: str
    prefixPaddingMs: int
    silenceDurationMs: int


class RealtimeInputConfig(TypedDict):
    automaticActivityDetection: AutomaticActivityDetection


class AudioTranscriptionConfig(TypedDict):
    """Empty by design — presence alone enables transcription."""


class LiveSetup(TypedDict):
    model: str
    generationConfig: LiveGenerationConfig
    systemInstruction: NotRequired[SystemInstruction]
    realtimeInputConfig: NotRequired[RealtimeInputConfig]
    inputAudioTranscription: NotRequired[AudioTranscriptionConfig]
    outputAudioTranscription: NotRequired[AudioTranscriptionConfig]


class LiveSetupMessage(TypedDict):
    setup: LiveSetup
