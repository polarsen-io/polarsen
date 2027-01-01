from collections.abc import Iterable
import datetime as dt
from typing import Annotated, Literal, NotRequired, TypedDict

from padwan_ai import (
    GEMINI_MODELS,
    GROK_MODELS,
    MISTRAL_MODELS,
    OPENAI_CHAT_MODELS,
    GeminiClient,
    GrokClient,
    MistralClient,
    OpenAIClient,
)
from pydantic import BaseModel, Field, StringConstraints, field_validator

from polarsen.common.utils import AISource
from polarsen.db.ai import Sorter
from polarsen.sources import ChatType
from .data import UserMeta

__all__ = (
    "AIModel",
    "ApiKeyPayload",
    "AskQuestion",
    "Chat",
    "ChatType",
    "ChatUpload",
    "EmbeddingResult",
    "MODELS",
    "NewUser",
    "SourceMessage",
    "SourcedAskQuestion",
    "SourcedEmbeddingResult",
    "Status",
    "UploadChatChoice",
    "User",
)

UploadChatChoice = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class ApiKeyPayload(BaseModel):
    api_key: str = Field(min_length=1, max_length=1024, description="Provider API key secret to store encrypted")

    @field_validator("api_key")
    @classmethod
    def _validate_api_key(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("API key must not be empty")
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in stripped):
            raise ValueError("Invalid control character in API key")
        return stripped


class NewUser(BaseModel):
    telegram_id: str = Field(min_length=1, max_length=99, description="Telegram user identifier")
    first_name: str | None = Field(default=None, max_length=999, description="User first name")
    last_name: str | None = Field(default=None, max_length=999, description="User last name")
    meta: UserMeta | None = Field(default=None, description="Optional user preferences and metadata")
    api_keys: dict[AISource, str] | None = Field(
        default=None, description="Optional map of AI provider names to API keys"
    )

    @field_validator("api_keys")
    @classmethod
    def _validate_api_keys(cls, value: dict[AISource, str] | None) -> dict[AISource, str] | None:
        if value is None:
            return None
        cleaned: dict[AISource, str] = {}
        for provider, key in value.items():
            stripped = key.strip()
            if any(ord(c) < 0x20 or ord(c) == 0x7F for c in stripped):
                raise ValueError(f"Invalid control character in API key for {provider}")
            cleaned[provider] = stripped
        return cleaned


class Chat(TypedDict):
    id: Annotated[int, Field(gt=0, description="Unique chat archive identifier")]
    name: Annotated[str, Field(max_length=999, description="Display name of the chat archive (may be empty)")]
    cutoff_date: Annotated[dt.date | None, Field(description="Date of the most recent ingested message")]
    state: Annotated[
        Literal["indexing", "ready", "failed"],
        Field(description="Whether questions about the chat can be answered yet"),
    ]


class ChatOverview(Chat):
    message_count: Annotated[int, Field(ge=0, description="Total number of stored messages in this archive")]
    discussion_count: Annotated[int, Field(ge=0, description="Number of discussions found in this archive so far")]


class ChatUpload(TypedDict):
    file_id: Annotated[int, Field(gt=0, description="Unique upload record identifier")]
    filename: Annotated[str, Field(min_length=1, max_length=999, description="Sanitized upload filename")]
    file_path: Annotated[str, Field(min_length=1, max_length=999, description="Object storage key for the export")]
    created_at: Annotated[dt.datetime, Field(description="Timestamp when the export was uploaded")]
    chat_type: Annotated[str, Field(min_length=1, description="Source platform name for the archive")]
    processed_at: Annotated[dt.datetime | None, Field(description="Timestamp when ingestion completed, if processed")]
    status: Annotated[
        Literal["pending", "processed", "failed"], Field(description="Current background ingestion status")
    ]


class User(TypedDict):
    id: Annotated[int, Field(gt=0, description="Unique internal user identifier")]
    first_name: Annotated[str | None, Field(description="User first name")]
    last_name: Annotated[str | None, Field(description="User last name")]
    chats: Annotated[list[Chat], Field(description="Chat archives accessible to the user")]
    api_keys: Annotated[dict[AISource, str] | None, Field(description="Configured provider keys or presence map")]
    meta: Annotated[dict | None, Field(description="User preferences and metadata")]
    uploads: Annotated[list[ChatUpload], Field(description="Active chat export uploads owned by the user")]
    sorter: NotRequired[Annotated[Sorter, Field(description="Who sorts the user's messages into discussions")]]


class EmbeddingResult(TypedDict):
    summary: Annotated[str, Field(description="Summary of the matched conversation group")]
    title: Annotated[str, Field(description="Short title of the matched conversation group")]
    day: Annotated[dt.date, Field(description="Calendar date of the conversation group")]
    distance: Annotated[float, Field(ge=0.0, description="Vector distance to the query embedding (lower is closer)")]


class AskQuestion(TypedDict):
    response: Annotated[str, Field(description="Generated RAG answer for the question")]
    results: Annotated[list[EmbeddingResult], Field(description="Retrieved conversation groups used as RAG context")]
    question_id: Annotated[int, Field(gt=0, description="Identifier of the recorded question row")]


class SourceMessage(TypedDict):
    user: Annotated[str | None, Field(min_length=1, max_length=999, description="Sender name, when the export has one")]
    message: Annotated[str, Field(max_length=9999, description="Original message text")]
    sent_at: Annotated[dt.datetime, Field(description="Send time of the original message")]


# Internal ask endpoint only: /v1 and MCP keep EmbeddingResult
class SourcedEmbeddingResult(EmbeddingResult):
    messages: Annotated[list[SourceMessage], Field(description="Original messages of the group, oldest first")]


class SourcedAskQuestion(TypedDict):
    response: Annotated[str, Field(description="Generated RAG answer for the question")]
    results: Annotated[
        list[SourcedEmbeddingResult], Field(max_length=3, description="Conversation groups used as RAG context")
    ]
    question_id: Annotated[int, Field(gt=0, description="Identifier of the recorded question row")]


class AIModel(TypedDict):
    name: Annotated[str, Field(min_length=1, description="Provider model identifier")]
    source: Annotated[AISource, Field(description="AI provider serving this model")]


class Status(TypedDict):
    status: Annotated[str, Field(min_length=1, description="Operation status string")]
    message: Annotated[str | None, Field(description="Optional human-readable detail message")]


_NON_CHAT_TOKENS: tuple[str, ...] = ("transcribe", "nano-banana", "-ocr", "-moderation", "-fim-", "code-agent")

# Shut down, closed to new users or shutting down before 2027-02-01 (provider pages, 2026-12-24)
_RETIRED_MODELS: dict[AISource, frozenset[str]] = {
    "gemini": frozenset(
        {
            "gemini-2.5-flash",
            "gemini-2.5-flash-lite",
            "gemini-2.5-pro",
            "gemini-3-pro-preview",
            "gemini-3.1-flash-lite-preview",
            "gemini-4-argon",
            "gemini-omni-1.1-flash",
            "gemini-omni-flash-preview",
        }
    ),
    "openai": frozenset(
        {
            "gpt-4",
            "gpt-4-turbo",
            "gpt-4.1",
            "gpt-4.1-mini",
            "gpt-4.1-nano",
            "gpt-4o",
            "gpt-4o-mini",
            "gpt-5",
            "gpt-5-mini",
            "gpt-5-nano",
            "gpt-5.1-codex",
            "o1",
            "o1-mini",
            "o1-preview",
            "o3",
            "o3-mini",
            "o4-mini",
        }
    ),
    "mistral": frozenset(
        {
            "codestral-latest",
            "devstral-latest",
            "devstral-medium-latest",
            "devstral-small-latest",
            "glm-5-2",
            "labs-leanstral-1-5",
            "magistral-medium-latest",
            "magistral-small-latest",
            "mistral-saba-latest",
            "open-mistral-nemo",
            "pixtral-large-latest",
            "zai-glm-5-2",
        }
    ),
    # xAI no longer lists the grok-3 and grok-4 families
    "grok": frozenset(
        {
            "grok-3",
            "grok-3-fast",
            "grok-3-fast-latest",
            "grok-3-latest",
            "grok-3-mini",
            "grok-3-mini-fast",
            "grok-3-mini-fast-high",
            "grok-3-mini-fast-latest",
            "grok-3-mini-high",
            "grok-3-mini-latest",
            "grok-4",
            "grok-4-fast",
            "grok-4-fast-non-reasoning",
            "grok-4-fast-non-reasoning-latest",
            "grok-4-fast-reasoning",
            "grok-4-fast-reasoning-latest",
            "grok-4-latest",
            "grok-4-1-fast",
            "grok-4-1-fast-non-reasoning",
            "grok-4-1-fast-non-reasoning-latest",
            "grok-4-1-fast-reasoning",
            "grok-4-1-fast-reasoning-latest",
            "grok-build-0.1",
            "grok-code-fast",
            "grok-code-fast-1",
        }
    ),
}


def _chat_models(source: AISource, names: Iterable[str], deprecated: Iterable[str]) -> list[AIModel]:
    excluded = _RETIRED_MODELS[source].union(deprecated)
    return [
        AIModel(source=source, name=name)
        for name in sorted(names)
        if name not in excluded and not any(tok in name for tok in _NON_CHAT_TOKENS)
    ]


MODELS: list[AIModel] = [
    *_chat_models("gemini", GEMINI_MODELS, GeminiClient._deprecations),
    *_chat_models("openai", OPENAI_CHAT_MODELS, OpenAIClient._deprecations),
    *_chat_models("mistral", MISTRAL_MODELS, MistralClient._deprecations),
    *_chat_models("grok", GROK_MODELS, GrokClient._deprecations),
]
