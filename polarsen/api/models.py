from __future__ import annotations

import datetime as dt
from typing import TypedDict, Literal

from pydantic import BaseModel, field_validator

from polarsen.common.utils import AISource
from .data import UserMeta

__all__ = ("NewUser", "Chat", "User", "EmbeddingResult", "AskQuestion", "AIModel", "Status", "ChatType", "ChatUpload")


class NewUser(BaseModel):
    telegram_id: str
    first_name: str | None = None
    last_name: str | None = None
    meta: UserMeta | None = None
    api_keys: dict[AISource, str] | None = None
    # password: str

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


class User(BaseModel):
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


class AskQuestion(BaseModel):
    response: str
    results: list[EmbeddingResult]
    question_id: int


class AIModel(BaseModel):
    name: str
    source: AISource


class Status(BaseModel):
    status: str
    message: str | None


class ChatUpload(BaseModel):
    file_id: int
    filename: str
    file_path: str
    created_at: dt.datetime
    chat_type: str
    processed_at: dt.datetime | None


ChatType = Literal["telegram"]
