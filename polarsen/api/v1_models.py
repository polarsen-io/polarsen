import datetime as dt
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from polarsen.common.utils import AISource
from polarsen.db.ai import Sorter
from polarsen.db.identities import IdentityProvider
from polarsen.db.tokens import TokenScope

__all__ = (
    "V1AskRequest",
    "V1BatchDay",
    "V1BatchMessage",
    "V1ChatDetail",
    "V1ChatSummary",
    "V1CreateTokenRequest",
    "V1CreatedToken",
    "V1Discussion",
    "V1DiscussionBatch",
    "V1KeysStatus",
    "V1Link",
    "V1LinkRequest",
    "V1LinkResult",
    "V1Message",
    "V1MessagesPage",
    "V1PendingDay",
    "V1SaveDiscussionsRequest",
    "V1SavedDiscussions",
    "V1SearchHit",
    "V1SearchHitMessage",
    "V1SearchRequest",
    "V1SearchResponse",
    "V1SorterRequest",
    "V1TokenInfo",
    "V1UploadStatus",
    "V1UserInfo",
)

PositiveId = Annotated[int, Field(gt=0)]


class V1UserInfo(BaseModel):
    user_id: int = Field(gt=0, description="Unique identifier of the authenticated user")
    first_name: str | None = Field(description="User first name")
    last_name: str | None = Field(description="User last name")
    token_id: int = Field(gt=0, description="Identifier of the personal API token used for this request")
    scopes: list[TokenScope] = Field(description="Permission scopes granted to the calling token")
    allowed_chat_ids: list[PositiveId] | None = Field(
        description="Optional allowlist of chat IDs accessible to this token; null means all owned chats"
    )
    sorter: Sorter = Field(description="Who sorts this account's messages into discussions: Polarsen or its own agent")


class V1TokenInfo(BaseModel):
    id: int = Field(gt=0, description="Unique personal API token identifier")
    name: str = Field(min_length=1, max_length=199, description="Human-readable label for the token")
    token_prefix: str = Field(min_length=1, description="Non-secret token prefix for identification")
    scopes: list[TokenScope] = Field(min_length=1, description="Permission scopes granted to this token")
    allowed_chat_ids: list[PositiveId] | None = Field(
        description="Optional chat ID allowlist; null grants access to all owned chats"
    )
    expires_at: dt.datetime | None = Field(description="UTC expiration timestamp, or null if non-expiring")
    revoked_at: dt.datetime | None = Field(description="UTC revocation timestamp, or null if not revoked")
    last_used_at: dt.datetime | None = Field(description="UTC timestamp of the token's last authenticated request")
    created_at: dt.datetime = Field(description="UTC timestamp when the token was created")


class V1CreatedToken(V1TokenInfo):
    token: str = Field(min_length=1, description="Plaintext personal API token secret returned only once at creation")


def _default_scopes() -> list[TokenScope]:
    return ["read"]


class V1CreateTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=199, description="Human-readable label for the new token")
    scopes: list[TokenScope] = Field(
        default_factory=_default_scopes,
        min_length=1,
        description="Subset of the calling token's scopes to grant",
    )
    allowed_chat_ids: list[PositiveId] | None = Field(
        default=None,
        min_length=1,
        description="Optional non-empty chat ID allowlist; must stay within the calling token's allowlist",
    )
    expires_in_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="Optional lifetime in days (1 to 3650); inherits caller expiration when omitted and returns 403 if longer",
    )


class V1ChatSummary(BaseModel):
    id: int = Field(gt=0, description="Unique chat archive identifier")
    name: str = Field(max_length=999, description="Display name of the chat archive (may be empty)")
    cutoff_date: dt.date | None = Field(description="Date of the most recent message in this archive")
    message_count: int = Field(ge=0, description="Total number of stored messages in this archive")
    group_count: int = Field(ge=0, description="Number of AI conversation groups generated for this archive")
    embedded_group_count: int = Field(ge=0, description="Number of conversation groups indexed with vector embeddings")
    status: str | None = Field(description="Optional ingestion or processing status stored in chat metadata")


class V1ChatDetail(V1ChatSummary):
    created_at: dt.datetime = Field(description="UTC timestamp when the chat archive record was created")


class V1Message(BaseModel):
    id: int = Field(gt=0, description="Unique message identifier")
    internal_code: str = Field(min_length=1, description="Source platform message identifier")
    user: str = Field(description="Sender username or display name")
    message: str = Field(description="Plaintext message content")
    sent_at: dt.datetime = Field(description="UTC timestamp when the message was sent")
    reply_to_id: int | None = Field(default=None, gt=0, description="Identifier of the replied-to message, if any")


class V1MessagesPage(BaseModel):
    chat_id: int = Field(gt=0, description="Chat archive identifier for this page of messages")
    messages: list[V1Message] = Field(description="Messages returned in this page")
    has_more: bool = Field(description="Whether additional messages exist beyond this page")
    next_cursor: int | None = Field(
        default=None,
        gt=0,
        description="Message ID cursor to pass as before_id or after_id for the next page",
    )


class V1SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000, description="Natural-language semantic search query")
    chat_id: int | None = Field(default=None, gt=0, description="Optional chat ID to restrict search to one archive")
    limit: int = Field(default=5, ge=1, le=20, description="Maximum number of conversation groups to return (1 to 20)")


class V1SearchHitMessage(BaseModel):
    id: int = Field(gt=0, description="Unique message identifier")
    user: str = Field(description="Sender username or display name")
    message: str = Field(description="Plaintext message content")
    sent_at: str = Field(description="ISO-8601 UTC timestamp when the message was sent")
    reply_to_id: int | None = Field(default=None, gt=0, description="Identifier of the replied-to message, if any")


class V1SearchHit(BaseModel):
    chat_id: int = Field(gt=0, description="Chat archive identifier containing this match")
    chat_name: str = Field(description="Display name of the matched chat archive")
    group_id: int = Field(gt=0, description="Identifier of the matched conversation group")
    title: str = Field(description="Short title of the matched conversation group")
    summary: str = Field(description="Summary of the matched conversation group")
    day: dt.date = Field(description="Calendar date of the matched conversation group")
    distance: float = Field(ge=0.0, description="Vector distance to the query embedding (lower is closer)")
    messages: list[V1SearchHitMessage] = Field(description="Messages belonging to the matched conversation group")


class V1SearchResponse(BaseModel):
    query: str = Field(min_length=1, description="Original search query")
    results: list[V1SearchHit] = Field(description="Matched conversation groups ordered by vector distance")


class V1AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000, description="Question to answer using RAG over the chat")
    model: str = Field(min_length=1, max_length=128, description="Supported AI model identifier from /v1/models")
    limit: int = Field(default=5, ge=1, le=10, description="Number of conversation groups to retrieve as RAG context")


class V1SorterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sorter: Sorter = Field(description="Who sorts this account's messages from now on: Polarsen or its own agent")


class V1BatchDay(BaseModel):
    day: dt.date = Field(description="Day of the messages, in UTC")
    after_id: int = Field(ge=0, description="Last message of that day already sorted, or 0")
    last_id: int = Field(gt=0, description="Last message of that day in this batch")


class V1BatchMessage(BaseModel):
    id: int = Field(gt=0, description="Message identifier, to place in one discussion")
    time: str = Field(description="Time the message was sent, HH:MM in UTC")
    user: str | None = Field(description="Sender name")
    message: str = Field(description="Message text")
    reply_to_id: int | None = Field(description="Message this one replies to, which may be outside the batch")


class V1PendingDay(V1BatchDay):
    messages: list[V1BatchMessage] = Field(min_length=1, description="Messages to sort, in the order they were sent")


class V1DiscussionBatch(BaseModel):
    chat_id: int = Field(gt=0, description="Chat archive identifier")
    days: list[V1PendingDay] = Field(description="Oldest days left to sort; empty once the chat is fully sorted")
    remaining_messages: int = Field(ge=0, description="Messages left to sort after this batch")


class V1Discussion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200, description="Short title of the discussion")
    summary: str = Field(min_length=1, max_length=1000, description="Summary of the discussion")
    ids: list[PositiveId] = Field(min_length=1, max_length=500, description="Messages of the discussion, from one day")


class V1SaveDiscussionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[V1BatchDay] = Field(min_length=1, max_length=500, description="Days of the batch, as received")
    discussions: list[V1Discussion] = Field(
        min_length=1, max_length=500, description="Discussions holding each message of the batch exactly once"
    )


class V1SavedDiscussions(BaseModel):
    saved: int = Field(gt=0, description="Number of discussions saved")
    is_sorted: bool = Field(description="Whether the chat has no message left to sort")


class V1UploadStatus(BaseModel):
    file_id: int = Field(gt=0, description="Unique upload record identifier")
    filename: str = Field(min_length=1, description="Sanitized filename of the uploaded export")
    chat_id: int | None = Field(
        default=None, gt=0, description="Linked chat ID once ingestion creates/updates exactly one visible chat"
    )
    chat_ids: list[PositiveId] = Field(
        default_factory=list, max_length=200_000, description="IDs of the chats this upload created or updated"
    )
    chat_type: str = Field(min_length=1, description="Source platform name for the uploaded export")
    status: Literal["pending", "processed", "failed"] = Field(description="Current background ingestion status")
    error_count: int = Field(ge=0, description="Number of failed ingestion attempts for this upload")
    created_at: dt.datetime = Field(description="UTC timestamp when the export was uploaded")
    processed_at: dt.datetime | None = Field(description="UTC timestamp when ingestion completed, if processed")
    error: str | None = Field(
        default=None, max_length=999, description="Reason of the last failed ingestion when the export is unreadable"
    )


class V1KeysStatus(BaseModel):
    keys: dict[AISource, bool] = Field(description="Map of AI provider names to whether a BYOK key is configured")


class V1LinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64, description="One-time link code shown by the chat app")
    confirm: bool = Field(
        default=False,
        description="False only shows which account the code belongs to; true links it and uses up the code",
    )


class V1LinkResult(BaseModel):
    provider: IdentityProvider = Field(description="Platform of the external account")
    workspace_id: str = Field(min_length=1, max_length=99, description="Workspace identifier on the platform")
    workspace_name: str | None = Field(max_length=199, description="Workspace name, when the platform gave one")
    account_id: str = Field(min_length=1, max_length=99, description="Account identifier on the platform")
    account_name: str | None = Field(max_length=199, description="Account name, when the platform gave one")
    linked: bool = Field(description="Whether the account is now linked to the authenticated user")


class V1Link(BaseModel):
    provider: IdentityProvider = Field(description="Platform of the linked account")
    workspace_id: str = Field(min_length=1, max_length=99, description="Workspace identifier on the platform")
    workspace_name: str | None = Field(max_length=199, description="Workspace name known when the link was made")
    account_id: str = Field(min_length=1, max_length=99, description="Account identifier on the platform")
    account_name: str | None = Field(max_length=199, description="Account name known when the link was made")
    created_at: dt.datetime = Field(description="UTC timestamp when the link was confirmed")
