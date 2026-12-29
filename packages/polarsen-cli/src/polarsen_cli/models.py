from typing import Literal

import msgspec

__all__ = (
    "AIModel",
    "AISource",
    "AskResponse",
    "ChatDetail",
    "ChatSummary",
    "CreatedToken",
    "EmbeddingResult",
    "KeysStatus",
    "Link",
    "LinkResult",
    "Message",
    "MessagesPage",
    "SearchHit",
    "SearchHitMessage",
    "SearchResponse",
    "StatusResponse",
    "TokenInfo",
    "TokenScope",
    "UploadStatus",
    "UserInfo",
)

AISource = Literal["openai", "mistral", "gemini", "grok", "self_hosted"]
TokenScope = Literal["read", "ask", "upload", "keys", "tokens"]


class UserInfo(msgspec.Struct, frozen=True):
    user_id: int
    first_name: str | None
    last_name: str | None
    token_id: int
    scopes: list[str]
    allowed_chat_ids: list[int] | None


class AIModel(msgspec.Struct, frozen=True):
    name: str
    source: str


class ChatSummary(msgspec.Struct, frozen=True):
    id: int
    name: str
    cutoff_date: str | None
    message_count: int
    group_count: int
    embedded_group_count: int
    status: str | None


class ChatDetail(ChatSummary, frozen=True):
    created_at: str


class Message(msgspec.Struct, frozen=True):
    id: int
    internal_code: str
    user: str
    message: str
    sent_at: str
    reply_to_id: int | None


class MessagesPage(msgspec.Struct, frozen=True):
    chat_id: int
    messages: list[Message]
    has_more: bool
    next_cursor: int | None


class SearchHitMessage(msgspec.Struct, frozen=True):
    id: int
    user: str
    message: str
    sent_at: str
    reply_to_id: int | None = None


class SearchHit(msgspec.Struct, frozen=True):
    chat_id: int
    chat_name: str
    group_id: int
    title: str | None
    summary: str
    day: str | None
    distance: float
    messages: list[SearchHitMessage]


class SearchResponse(msgspec.Struct, frozen=True):
    query: str
    results: list[SearchHit]


class EmbeddingResult(msgspec.Struct, frozen=True):
    summary: str
    title: str | None
    day: str
    distance: float


class AskResponse(msgspec.Struct, frozen=True):
    response: str
    results: list[EmbeddingResult]
    question_id: int


class UploadStatus(msgspec.Struct, frozen=True):
    file_id: int
    filename: str
    chat_id: int | None
    chat_type: str
    status: str
    error_count: int
    created_at: str
    processed_at: str | None
    chat_ids: list[int] = []
    error: str | None = None


class KeysStatus(msgspec.Struct, frozen=True):
    keys: dict[str, bool]


class TokenInfo(msgspec.Struct, frozen=True):
    id: int
    name: str
    token_prefix: str
    scopes: list[str]
    allowed_chat_ids: list[int] | None
    expires_at: str | None
    revoked_at: str | None
    last_used_at: str | None
    created_at: str


class CreatedToken(TokenInfo, frozen=True):
    token: str


class StatusResponse(msgspec.Struct, frozen=True):
    status: str
    message: str | None = None


class LinkResult(msgspec.Struct, frozen=True):
    provider: str
    workspace_id: str
    workspace_name: str | None
    account_id: str
    account_name: str | None
    linked: bool


class Link(msgspec.Struct, frozen=True):
    provider: str
    workspace_id: str
    workspace_name: str | None
    account_id: str
    account_name: str | None
    created_at: str
