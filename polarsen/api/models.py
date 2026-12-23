from collections.abc import Iterable
import datetime as dt
from typing import Annotated, Literal, TypedDict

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
from pydantic import BaseModel, Field, field_validator

from polarsen.common.utils import AISource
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
    "Status",
    "User",
)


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


class ChatUpload(TypedDict):
    file_id: Annotated[int, Field(gt=0, description="Unique upload record identifier")]
    filename: Annotated[str, Field(min_length=1, max_length=999, description="Sanitized upload filename")]
    file_path: Annotated[str, Field(min_length=1, max_length=999, description="Object storage key for the export")]
    created_at: Annotated[dt.datetime, Field(description="Timestamp when the export was uploaded")]
    chat_type: Annotated[str, Field(min_length=1, description="Source platform name for the archive")]
    processed_at: Annotated[dt.datetime | None, Field(description="Timestamp when ingestion completed, if processed")]


class User(TypedDict):
    id: Annotated[int, Field(gt=0, description="Unique internal user identifier")]
    first_name: Annotated[str | None, Field(description="User first name")]
    last_name: Annotated[str | None, Field(description="User last name")]
    chats: Annotated[list[Chat], Field(description="Chat archives accessible to the user")]
    api_keys: Annotated[dict[AISource, str] | None, Field(description="Configured provider keys or presence map")]
    meta: Annotated[dict | None, Field(description="User preferences and metadata")]
    uploads: Annotated[list[ChatUpload], Field(description="Active chat export uploads owned by the user")]


class EmbeddingResult(TypedDict):
    summary: Annotated[str, Field(description="Summary of the matched conversation group")]
    title: Annotated[str, Field(description="Short title of the matched conversation group")]
    day: Annotated[dt.date, Field(description="Calendar date of the conversation group")]
    distance: Annotated[float, Field(ge=0.0, description="Vector distance to the query embedding (lower is closer)")]


class AskQuestion(TypedDict):
    response: Annotated[str, Field(description="Generated RAG answer for the question")]
    results: Annotated[list[EmbeddingResult], Field(description="Retrieved conversation groups used as RAG context")]
    question_id: Annotated[int, Field(gt=0, description="Identifier of the recorded question row")]


class AIModel(TypedDict):
    name: Annotated[str, Field(min_length=1, description="Provider model identifier")]
    source: Annotated[AISource, Field(description="AI provider serving this model")]


class Status(TypedDict):
    status: Annotated[str, Field(min_length=1, description="Operation status string")]
    message: Annotated[str | None, Field(description="Optional human-readable detail message")]


ChatType = Literal["telegram"]

_NON_CHAT_TOKENS: tuple[str, ...] = ("transcribe", "nano-banana", "-ocr", "-moderation", "-fim-", "code-agent")


def _chat_models(source: AISource, names: Iterable[str], deprecated: Iterable[str]) -> list[AIModel]:
    excluded = set(deprecated)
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
