from collections.abc import Iterable
import datetime as dt
from typing import Literal, TypedDict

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
from pydantic import BaseModel, field_validator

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
    api_key: str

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
    telegram_id: str
    first_name: str | None = None
    last_name: str | None = None
    meta: UserMeta | None = None
    api_keys: dict[AISource, str] | None = None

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
    id: int
    name: str
    cutoff_date: dt.date | None


class ChatUpload(TypedDict):
    file_id: int
    filename: str
    file_path: str
    created_at: dt.datetime
    chat_type: str
    processed_at: dt.datetime | None


class User(TypedDict):
    id: int
    first_name: str | None
    last_name: str | None
    chats: list[Chat]
    api_keys: dict[AISource, str] | None
    meta: dict | None
    uploads: list[ChatUpload]


class EmbeddingResult(TypedDict):
    summary: str
    title: str
    day: dt.date
    distance: float


class AskQuestion(TypedDict):
    response: str
    results: list[EmbeddingResult]
    question_id: int


class AIModel(TypedDict):
    name: str
    source: AISource


class Status(TypedDict):
    status: str
    message: str | None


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
