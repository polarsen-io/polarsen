from collections import defaultdict, deque
from collections.abc import AsyncIterator, Generator
import contextlib
import datetime as dt
import math
import os
from pathlib import Path
import time
import uuid

import asyncpg
from fastapi import APIRouter, Depends, Path as PathParam, Query, Request
from starlette import status
from tracktolib.utils import BytesBuffer

from polarsen import env
from polarsen.ai.conversations.agent import (
    InvalidDiscussionsError,
    SortingConflictError,
    get_next_batch,
    save_batch,
)
from polarsen.common.chat import ChatSession
from polarsen.common.search import search_user_messages
from polarsen.common.utils import AISource, RejectedAPIKeyError, get_source_from_model
from polarsen.db import ChatUpload as ChatUploadDB
from polarsen.db.identities import IdentityLinkCode, IdentityProvider, UserIdentity
from polarsen.db.tokens import AuthenticatedToken, TokenScope, UserToken
from polarsen.logs import logs
from polarsen.s3_utils import s3_delete_object, s3_file_upload
from polarsen.utils import compute_md5
from .data import Question as QuestionDB, User as UserDB
from .dependencies import (
    acquire_conn,
    check_token_chat_access,
    get_client,
    get_conn,
    get_s3_client,
    require_scope,
    require_user_token,
)
from .models import AIModel, ApiKeyPayload, AskQuestion, ChatType, EmbeddingResult, MODELS, Status, UploadChatChoice
from .utils import APIException, ErrorCode, resolve_upload_chat_codes
from .v1_models import (
    V1AskRequest,
    V1ChatDetail,
    V1ChatSummary,
    V1CreatedToken,
    V1CreateTokenRequest,
    V1DiscussionBatch,
    V1KeysStatus,
    V1Link,
    V1LinkRequest,
    V1LinkResult,
    V1Message,
    V1MessagesPage,
    V1SavedDiscussions,
    V1SaveDiscussionsRequest,
    V1SearchHit,
    V1SearchHitMessage,
    V1SearchRequest,
    V1SearchResponse,
    V1SorterRequest,
    V1TokenInfo,
    V1UploadStatus,
    V1UserInfo,
)

__all__ = (
    "SlidingWindowRateLimiter",
    "ask_rate_limiter",
    "ask_user_chat",
    "get_user_chat_messages",
    "list_user_chats",
    "search_rate_limiter",
    "search_user_chats",
    "v1",
)

V1_TAG = "v1"
v1 = APIRouter(prefix="/v1", tags=[V1_TAG])


class SlidingWindowRateLimiter:
    """In-process per-user sliding-window rate limiter."""

    def __init__(self, *, max_requests: int, window_seconds: float) -> None:
        if max_requests < 1:
            raise ValueError(f"max_requests must be >= 1, got {max_requests}")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError(f"window_seconds must be a finite number > 0, got {window_seconds}")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        """Clear all recorded request timestamps."""
        self._hits.clear()

    def check(self, user_id: int) -> int | None:
        """Record a hit for user_id; return Retry-After seconds if rate-limited, else None."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits[user_id]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - now))
            return retry_after
        bucket.append(now)
        return None


search_rate_limiter = SlidingWindowRateLimiter(
    max_requests=int(os.getenv("V1_SEARCH_RATE_LIMIT", "30")),
    window_seconds=float(os.getenv("V1_SEARCH_RATE_WINDOW_SECONDS", "60")),
)
ask_rate_limiter = SlidingWindowRateLimiter(
    max_requests=int(os.getenv("V1_ASK_RATE_LIMIT", "20")),
    window_seconds=float(os.getenv("V1_ASK_RATE_WINDOW_SECONDS", "60")),
)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _token_info(rec: UserToken) -> V1TokenInfo:
    return V1TokenInfo(
        id=rec.id,
        name=rec.name,
        token_prefix=rec.token_prefix,
        scopes=list(rec.scopes),
        allowed_chat_ids=list(rec.allowed_chat_ids) if rec.allowed_chat_ids is not None else None,
        expires_at=rec.expires_at,
        revoked_at=rec.revoked_at,
        last_used_at=rec.last_used_at,
        created_at=rec.created_at,
    )


async def _require_chat_or_404(conn: asyncpg.Connection, auth: AuthenticatedToken, chat_id: int) -> None:
    if not await check_token_chat_access(conn, auth, chat_id):
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Chat {chat_id} not found",
            error_code=ErrorCode.not_found,
        )


async def _require_rag_key(conn: asyncpg.Connection, user_id: int) -> str:
    if env.MISTRAL_API_KEY and env.MISTRAL_API_KEY.strip():
        return env.MISTRAL_API_KEY.strip()
    user_key = await UserDB.get_decrypted_api_key(conn, user_id, "mistral")
    if user_key:
        return user_key
    raise APIException(
        status_code=status.HTTP_400_BAD_REQUEST,
        reason="No Mistral API key configured for embeddings",
        error_code=ErrorCode.missing_api_key,
    )


@contextlib.contextmanager
def _rejected_key_as_api_error() -> Generator[None]:
    try:
        yield
    except RejectedAPIKeyError as exc:
        # logged since a rejected server key would otherwise no longer reach error tracking
        logs.error(str(exc))
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"API key rejected by {exc.provider}",
            error_code=ErrorCode.rejected_api_key,
        ) from exc


async def _read_upload_body(request: Request, max_bytes: int) -> bytes:
    buf = BytesBuffer()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise APIException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                reason=f"Export exceeds the {max_bytes} byte upload limit",
                error_code=ErrorCode.invalid_file,
            )
        buf.put(chunk)
    return buf.get_all()


async def _iter_bytes(content: bytes) -> AsyncIterator[bytes]:
    yield content


@v1.get("/me")
async def _v1_me(
    auth: AuthenticatedToken = Depends(require_user_token),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1UserInfo:
    """Return the authenticated user and token scope metadata."""
    row = await conn.fetchrow("SELECT first_name, last_name, sorter FROM general.users WHERE id = $1", auth.user_id)
    return V1UserInfo(
        user_id=auth.user_id,
        first_name=row["first_name"] if row else None,
        last_name=row["last_name"] if row else None,
        token_id=auth.token_id,
        scopes=sorted(auth.scopes),
        allowed_chat_ids=sorted(auth.allowed_chat_ids) if auth.allowed_chat_ids is not None else None,
        sorter=row["sorter"] if row else "polarsen",
    )


@v1.put("/me/sorter")
async def _v1_set_sorter(
    body: V1SorterRequest,
    auth: AuthenticatedToken = Depends(require_scope("index")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Choose who sorts the messages of the whole account into discussions (disallowed for chat-restricted PATs)."""
    if auth.allowed_chat_ids is not None:
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="Chat-restricted tokens cannot change who sorts the account",
            error_code=ErrorCode.forbidden,
        )
    if not await UserDB.set_sorter(conn, auth.user_id, body.sorter):
        raise APIException(
            status_code=status.HTTP_409_CONFLICT,
            reason="Polarsen is still sorting one of your chats, try again in a few minutes",
            error_code=ErrorCode.invalid_action,
        )
    return Status(status="ok", message=f"Messages are now sorted by {body.sorter}")


@v1.get("/models")
async def _v1_models(_auth: AuthenticatedToken = Depends(require_scope("read"))) -> list[AIModel]:
    """Return supported AI models."""
    return MODELS


def _token_within_caller_envelope(auth: AuthenticatedToken, rec: UserToken) -> bool:
    """Return whether rec's scopes, chat allowlist, and expiry stay within auth's envelope."""
    if not set(rec.scopes).issubset(auth.scopes):
        return False
    if auth.allowed_chat_ids is not None:
        if rec.allowed_chat_ids is None or not set(rec.allowed_chat_ids).issubset(auth.allowed_chat_ids):
            return False
    if auth.expires_at is not None:
        if rec.expires_at is None or rec.expires_at > auth.expires_at:
            return False
    return True


@v1.get("/tokens")
async def _v1_list_tokens(
    include_revoked: bool = Query(default=False, description="Include revoked tokens in the response"),
    auth: AuthenticatedToken = Depends(require_scope("tokens")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> list[V1TokenInfo]:
    """List personal API tokens belonging to the authenticated user within the caller's privilege envelope."""
    records = await UserToken.list_for_user(conn, auth.user_id, include_revoked=include_revoked)
    return [_token_info(rec) for rec in records if _token_within_caller_envelope(auth, rec)]


@v1.post("/tokens", status_code=status.HTTP_201_CREATED)
async def _v1_create_token(
    body: V1CreateTokenRequest,
    auth: AuthenticatedToken = Depends(require_scope("tokens")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1CreatedToken:
    """Issue a new personal API token with no more privileges or lifetime than the calling token."""
    requested_scopes = set(body.scopes)
    if not requested_scopes.issubset(auth.scopes):
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="Cannot issue a token with scopes outside the calling token's scopes",
            error_code=ErrorCode.forbidden,
        )
    if auth.allowed_chat_ids is not None:
        if body.allowed_chat_ids is None or not set(body.allowed_chat_ids).issubset(auth.allowed_chat_ids):
            raise APIException(
                status_code=status.HTTP_403_FORBIDDEN,
                reason="Cannot widen allowed_chat_ids beyond the calling token's allowlist",
                error_code=ErrorCode.forbidden,
            )

    expires_at: dt.datetime | None = (
        dt.datetime.now(dt.UTC) + dt.timedelta(days=body.expires_in_days) if body.expires_in_days is not None else None
    )
    if auth.expires_at is not None:
        if expires_at is None:
            expires_at = auth.expires_at
        elif expires_at > auth.expires_at:
            raise APIException(
                status_code=status.HTTP_403_FORBIDDEN,
                reason="Cannot issue a token that outlives the calling token",
                error_code=ErrorCode.forbidden,
            )

    try:
        created = await UserToken.create(
            conn,
            user_id=auth.user_id,
            name=body.name,
            scopes=body.scopes,
            allowed_chat_ids=body.allowed_chat_ids,
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason=str(exc),
            error_code=ErrorCode.invalid_value,
        ) from exc
    info = _token_info(created.record)
    return V1CreatedToken(**info.model_dump(), token=created.token)


@v1.delete("/tokens/{token_id}")
async def _v1_revoke_token(
    token_id: int = PathParam(gt=0, description="Identifier of the personal API token to revoke"),
    auth: AuthenticatedToken = Depends(require_scope("tokens")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Revoke one of the authenticated user's personal API tokens within the caller's privilege envelope."""
    records = await UserToken.list_for_user(conn, auth.user_id, include_revoked=False)
    target = next((rec for rec in records if rec.id == token_id), None)
    if target is None or not _token_within_caller_envelope(auth, target):
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Token {token_id} not found",
            error_code=ErrorCode.not_found,
        )
    revoked = await UserToken.revoke(conn, token_id=token_id, user_id=auth.user_id)
    if not revoked:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Token {token_id} not found",
            error_code=ErrorCode.not_found,
        )
    return Status(status="ok", message=f"Revoked token {token_id}")


_V1_LIST_CHATS_QUERY = """
SELECT c.id,
       c.name,
       c.created_at,
       c.meta ->> 'status'                     AS status,
       msg_stats.cutoff_date,
       COALESCE(msg_stats.message_count, 0)    AS message_count,
       COALESCE(grp_stats.group_count, 0)      AS group_count,
       COALESCE(grp_stats.embedded_count, 0)   AS embedded_group_count
FROM general.chats c
LEFT JOIN LATERAL (
    SELECT MAX(sent_at)::date AS cutoff_date, COUNT(*)::int AS message_count
    FROM general.chat_messages cm
    WHERE cm.chat_id = c.id
) msg_stats ON TRUE
LEFT JOIN LATERAL (
    SELECT COUNT(g.id)::int AS group_count, COUNT(e.id)::int AS embedded_count
    FROM ai.message_groups g
    LEFT JOIN ai.mistral_group_embeddings e ON e.group_id = g.id
    WHERE g.chat_id = c.id
) grp_stats ON TRUE
WHERE c.created_by = $1
  AND NOT c.quarantined
  AND ($2::bigint[] IS NULL OR c.id = ANY($2))
ORDER BY c.name DESC, c.id DESC
"""


async def list_user_chats(conn: asyncpg.Connection, auth: AuthenticatedToken) -> list[V1ChatSummary]:
    """List accessible non-quarantined chat archives and their indexing readiness counts."""
    allowed = sorted(auth.allowed_chat_ids) if auth.allowed_chat_ids is not None else None
    rows = await conn.fetch(_V1_LIST_CHATS_QUERY, auth.user_id, allowed)
    return [
        V1ChatSummary(
            id=r["id"],
            name=r["name"],
            cutoff_date=r["cutoff_date"],
            message_count=r["message_count"],
            group_count=r["group_count"],
            embedded_group_count=r["embedded_group_count"],
            status=r["status"],
        )
        for r in rows
    ]


@v1.get("/chats")
async def _v1_list_chats(
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> list[V1ChatSummary]:
    """List accessible non-quarantined chat archives and their indexing readiness counts."""
    return await list_user_chats(conn, auth)


@v1.get("/chats/{chat_id}")
async def _v1_get_chat(
    chat_id: int = PathParam(gt=0, description="Chat archive identifier"),
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1ChatDetail:
    """Return details and indexing readiness for one accessible chat archive."""
    await _require_chat_or_404(conn, auth, chat_id)
    row = await conn.fetchrow(
        _V1_LIST_CHATS_QUERY.replace("ORDER BY c.name DESC, c.id DESC", "AND c.id = $3"),
        auth.user_id,
        None,
        chat_id,
    )
    if row is None:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Chat {chat_id} not found",
            error_code=ErrorCode.not_found,
        )
    return V1ChatDetail(
        id=row["id"],
        name=row["name"],
        created_at=row["created_at"],
        cutoff_date=row["cutoff_date"],
        message_count=row["message_count"],
        group_count=row["group_count"],
        embedded_group_count=row["embedded_group_count"],
        status=row["status"],
    )


_V1_MESSAGES_BASE_QUERY = """
SELECT cm.id, cm.internal_code, cu.username AS user, cm.message, cm.sent_at, cm.reply_to_id
FROM general.chat_messages cm
JOIN general.chat_users cu ON cu.id = cm.chat_user_id
WHERE cm.chat_id = $1
  AND ($2::timestamptz IS NULL OR (cm.sent_at, cm.id) < ($2, $3))
  AND ($4::timestamptz IS NULL OR (cm.sent_at, cm.id) > ($4, $5))
  AND ($6::timestamptz IS NULL OR cm.sent_at >= $6)
  AND ($7::timestamptz IS NULL OR cm.sent_at <= $7)
  AND ($8::text IS NULL OR cu.username ILIKE $8 ESCAPE '\\')
  AND ($9::text IS NULL OR cm.message ILIKE $9 ESCAPE '\\')
"""
_V1_MESSAGES_ASC_QUERY = f"{_V1_MESSAGES_BASE_QUERY} ORDER BY cm.sent_at ASC, cm.id ASC LIMIT $10"
_V1_MESSAGES_DESC_QUERY = f"{_V1_MESSAGES_BASE_QUERY} ORDER BY cm.sent_at DESC, cm.id DESC LIMIT $10"


async def _fetch_cursor_anchor(
    conn: asyncpg.Connection, chat_id: int, msg_id: int | None
) -> tuple[dt.datetime | None, int | None]:
    if msg_id is None:
        return None, None
    row = await conn.fetchrow(
        "SELECT id, sent_at FROM general.chat_messages WHERE chat_id = $1 AND id = $2",
        chat_id,
        msg_id,
    )
    if row is None:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Message {msg_id} not found in chat {chat_id}",
            error_code=ErrorCode.not_found,
        )
    return row["sent_at"], row["id"]


async def get_user_chat_messages(
    conn: asyncpg.Connection,
    auth: AuthenticatedToken,
    *,
    chat_id: int,
    before_id: int | None = None,
    after_id: int | None = None,
    around_id: int | None = None,
    window: int = 10,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    sender: str | None = None,
    q: str | None = None,
    limit: int = 50,
) -> V1MessagesPage:
    """Read messages from one accessible chat ordered chronologically by (sent_at, id)."""
    await _require_chat_or_404(conn, auth, chat_id)

    if around_id is not None:
        if any(param is not None for param in (before_id, after_id, since, until, sender, q)):
            raise APIException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                reason="around_id cannot be combined with cursor or filter parameters",
                error_code=ErrorCode.invalid_value,
            )
        anchor_sent_at, anchor_id = await _fetch_cursor_anchor(conn, chat_id, around_id)
        rows = await conn.fetch(
            """
            (
                SELECT cm.id, cm.internal_code, cu.username AS user, cm.message, cm.sent_at, cm.reply_to_id
                FROM general.chat_messages cm
                JOIN general.chat_users cu ON cu.id = cm.chat_user_id
                WHERE cm.chat_id = $1
                  AND (cm.sent_at, cm.id) < ($2, $3)
                ORDER BY cm.sent_at DESC, cm.id DESC
                LIMIT $4
            )
            UNION ALL
            (
                SELECT cm.id, cm.internal_code, cu.username AS user, cm.message, cm.sent_at, cm.reply_to_id
                FROM general.chat_messages cm
                JOIN general.chat_users cu ON cu.id = cm.chat_user_id
                WHERE cm.chat_id = $1
                  AND (cm.sent_at, cm.id) >= ($2, $3)
                ORDER BY cm.sent_at ASC, cm.id ASC
                LIMIT $4 + 1
            )
            ORDER BY sent_at ASC, id ASC
            """,
            chat_id,
            anchor_sent_at,
            anchor_id,
            window,
        )
        messages = [V1Message(**dict(r)) for r in rows]
        return V1MessagesPage(chat_id=chat_id, messages=messages, has_more=False, next_cursor=None)

    before_sent_at, before_anchor_id = await _fetch_cursor_anchor(conn, chat_id, before_id)
    after_sent_at, after_anchor_id = await _fetch_cursor_anchor(conn, chat_id, after_id)
    ascending = after_id is not None and before_id is None
    query_sql = _V1_MESSAGES_ASC_QUERY if ascending else _V1_MESSAGES_DESC_QUERY
    sender_pattern = _escape_like(sender.strip()) if sender and sender.strip() else None
    q_pattern = f"%{_escape_like(q.strip())}%" if q and q.strip() else None

    rows = await conn.fetch(
        query_sql,
        chat_id,
        before_sent_at,
        before_anchor_id,
        after_sent_at,
        after_anchor_id,
        since,
        until,
        sender_pattern,
        q_pattern,
        limit + 1,
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    messages = [V1Message(**dict(r)) for r in page_rows]
    next_cursor = messages[-1].id if has_more and messages else None
    return V1MessagesPage(chat_id=chat_id, messages=messages, has_more=has_more, next_cursor=next_cursor)


@v1.get("/chats/{chat_id}/messages")
async def _v1_chat_messages(
    chat_id: int = PathParam(gt=0, description="Chat archive identifier"),
    before_id: int | None = Query(
        default=None, gt=0, description="Return messages strictly older than this message ID"
    ),
    after_id: int | None = Query(default=None, gt=0, description="Return messages strictly newer than this message ID"),
    around_id: int | None = Query(default=None, gt=0, description="Anchor message ID for a centered context window"),
    window: int = Query(default=10, ge=1, le=50, description="Number of messages before and after around_id (1 to 50)"),
    since: dt.datetime | None = Query(default=None, description="Inclusive lower bound on message sent_at (ISO-8601)"),
    until: dt.datetime | None = Query(default=None, description="Inclusive upper bound on message sent_at (ISO-8601)"),
    sender: str | None = Query(default=None, min_length=1, max_length=255, description="Filter by sender username"),
    q: str | None = Query(
        default=None, min_length=1, max_length=500, description="Case-insensitive literal substring filter"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Maximum number of messages to return (1 to 200)"),
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1MessagesPage:
    """Read messages from one accessible chat ordered chronologically by (sent_at, id)."""
    return await get_user_chat_messages(
        conn,
        auth,
        chat_id=chat_id,
        before_id=before_id,
        after_id=after_id,
        around_id=around_id,
        window=window,
        since=since,
        until=until,
        sender=sender,
        q=q,
        limit=limit,
    )


@contextlib.contextmanager
def _sorting_as_api_error() -> Generator[None]:
    try:
        yield
    except SortingConflictError as exc:
        raise APIException(
            status_code=status.HTTP_409_CONFLICT, reason=str(exc), error_code=ErrorCode.invalid_action
        ) from exc
    except InvalidDiscussionsError as exc:
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, reason=str(exc), error_code=ErrorCode.invalid_value
        ) from exc


async def _require_index_scope(
    auth: AuthenticatedToken = Depends(require_scope("index")),
    _: AuthenticatedToken = Depends(require_scope("read")),
) -> AuthenticatedToken:
    """Both routes below give message ids or texts away, hence `read`."""
    return auth


@v1.get("/chats/{chat_id}/discussions/next")
async def _v1_next_discussions(
    chat_id: int = PathParam(gt=0, description="Chat archive identifier"),
    limit: int = Query(default=100, ge=1, le=500, description="Maximum number of messages to return (1 to 500)"),
    auth: AuthenticatedToken = Depends(_require_index_scope),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1DiscussionBatch:
    """Return the oldest messages of a chat that the caller's agent still has to sort into discussions."""
    await _require_chat_or_404(conn, auth, chat_id)
    with _sorting_as_api_error():
        batch = await get_next_batch(conn, chat_id, auth.user_id, limit)
    return V1DiscussionBatch.model_validate({"chat_id": chat_id, **batch})


@v1.post("/chats/{chat_id}/discussions", status_code=status.HTTP_201_CREATED)
async def _v1_save_discussions(
    body: V1SaveDiscussionsRequest,
    chat_id: int = PathParam(gt=0, description="Chat archive identifier"),
    auth: AuthenticatedToken = Depends(_require_index_scope),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1SavedDiscussions:
    """Save the discussions of a batch, all or none; each of its messages must be in exactly one."""
    await _require_chat_or_404(conn, auth, chat_id)
    with _sorting_as_api_error():
        is_sorted = await save_batch(
            conn,
            chat_id,
            auth.user_id,
            days=[{"day": day.day, "after_id": day.after_id, "last_id": day.last_id} for day in body.days],
            discussions=[{"title": d.title, "summary": d.summary, "ids": d.ids} for d in body.discussions],
        )
    return V1SavedDiscussions(saved=len(body.discussions), is_sorted=is_sorted)


async def search_user_chats(
    conn: asyncpg.Connection, auth: AuthenticatedToken, body: V1SearchRequest
) -> V1SearchResponse:
    """Run rate-limited semantic search scoped in SQL to the caller's accessible archives."""
    if body.chat_id is not None:
        await _require_chat_or_404(conn, auth, body.chat_id)

    retry_after = search_rate_limiter.check(auth.user_id)
    if retry_after is not None:
        raise APIException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            reason="Search rate limit exceeded",
            error_code=ErrorCode.timeout,
            headers={"Retry-After": str(retry_after)},
        )

    rag_key = await _require_rag_key(conn, auth.user_id)
    allowed = sorted(auth.allowed_chat_ids) if auth.allowed_chat_ids is not None else None
    with _rejected_key_as_api_error():
        hits = await search_user_messages(
            conn,
            user_id=auth.user_id,
            query=body.query,
            allowed_chat_ids=allowed,
            chat_id=body.chat_id,
            limit=body.limit,
            api_key=rag_key,
        )
    return V1SearchResponse(
        query=body.query,
        results=[
            V1SearchHit(
                chat_id=hit["chat_id"],
                chat_name=hit["chat_name"],
                group_id=hit["group_id"],
                title=hit["title"],
                summary=hit["summary"],
                day=hit["day"],
                distance=hit["distance"],
                messages=[V1SearchHitMessage(**m) for m in hit["messages"]],
            )
            for hit in hits
        ],
    )


@v1.post("/search")
async def _v1_search(
    body: V1SearchRequest,
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1SearchResponse:
    """Run rate-limited semantic search scoped in SQL to the caller's accessible archives."""
    return await search_user_chats(conn, auth, body)


async def ask_user_chat(
    conn: asyncpg.Connection, auth: AuthenticatedToken, *, chat_id: int, body: V1AskRequest
) -> AskQuestion:
    """Answer a question over one accessible chat using the user's stored encrypted BYOK key."""
    await _require_chat_or_404(conn, auth, chat_id)

    retry_after = ask_rate_limiter.check(auth.user_id)
    if retry_after is not None:
        raise APIException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            reason="Ask rate limit exceeded",
            error_code=ErrorCode.timeout,
            headers={"Retry-After": str(retry_after)},
        )

    try:
        source = get_source_from_model(body.model)
    except ValueError as exc:
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason=str(exc),
            error_code=ErrorCode.invalid_value,
        ) from exc

    api_key = await UserDB.get_decrypted_api_key(conn, auth.user_id, source)
    if not api_key:
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"No API key configured for {source}",
            error_code=ErrorCode.missing_api_key,
        )
    rag_key = await _require_rag_key(conn, auth.user_id)
    chat_session = ChatSession.get_session(model_name=body.model, api_key=api_key, rag_api_key=rag_key)
    chat_username = await UserDB.get_telegram_chat_username(conn, chat_id, auth.user_id)
    with _rejected_key_as_api_error():
        resp, debug = await chat_session.ask_rag(
            conn=conn, chat_id=chat_id, question=body.question, user=chat_username, limit=body.limit
        )
    meta = await conn.fetchval("SELECT meta FROM general.users WHERE id = $1", auth.user_id)
    question_id = await QuestionDB(question=body.question, user_id=auth.user_id, chat_id=chat_id, meta=meta).save(conn)
    results: list[EmbeddingResult] = [
        {
            "summary": result["summary"],
            "title": result["title"],
            "day": result["day"],
            "distance": result["distance"],
        }
        for result in debug["results"]
    ]
    return AskQuestion(response=resp, results=results, question_id=question_id)


@v1.post("/chats/{chat_id}/ask")
async def _v1_ask_chat(
    body: V1AskRequest,
    chat_id: int = PathParam(gt=0, description="Chat archive identifier"),
    auth: AuthenticatedToken = Depends(require_scope("ask")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> AskQuestion:
    """Answer a question over one accessible chat using the user's stored encrypted BYOK key."""
    return await ask_user_chat(conn, auth, chat_id=chat_id, body=body)


@v1.get("/uploads")
async def _v1_list_uploads(
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> list[V1UploadStatus]:
    """List the authenticated user's active uploads, scoped to allowed_chat_ids when restricted."""
    allowed = sorted(auth.allowed_chat_ids) if auth.allowed_chat_ids is not None else None
    # Chats come from the link table; chat_id covers uploads processed by the previous release during a deploy
    rows = await conn.fetch(
        """
        SELECT cu.id AS file_id,
               cu.filename,
               visible.chat_ids,
               ct.name AS chat_type,
               cu.error_count,
               cu.error_message,
               cu.created_at,
               cu.processed_at
        FROM general.chat_uploads cu
        LEFT JOIN general.chat_types ct ON ct.id = cu.chat_type_id
        CROSS JOIN LATERAL (
            SELECT COALESCE(ARRAY_AGG(linked.chat_id ORDER BY linked.chat_id), '{}'::bigint[]) AS chat_ids
            FROM (
                SELECT l.chat_id FROM general.chat_upload_chats l WHERE l.upload_id = cu.id
                UNION
                SELECT cu.chat_id WHERE cu.chat_id IS NOT NULL
            ) linked
            WHERE $2::bigint[] IS NULL OR linked.chat_id = ANY($2)
        ) visible
        WHERE cu.user_id = $1
          AND NOT cu.superseded
          AND ($2::bigint[] IS NULL OR CARDINALITY(visible.chat_ids) > 0)
        ORDER BY cu.created_at DESC, cu.id DESC
        """,
        auth.user_id,
        allowed,
    )
    max_retries = env.MAX_INGESTION_RETRIES
    return [
        V1UploadStatus(
            file_id=r["file_id"],
            filename=r["filename"],
            chat_id=r["chat_ids"][0] if len(r["chat_ids"]) == 1 else None,
            chat_ids=r["chat_ids"],
            chat_type=r["chat_type"] or "unknown",
            status="processed"
            if r["processed_at"] is not None
            else "failed"
            if r["error_count"] >= max_retries
            else "pending",
            error_count=r["error_count"],
            created_at=r["created_at"],
            processed_at=r["processed_at"],
            # The reason can name conversations a restricted token must not learn about
            error=r["error_message"] if allowed is None else None,
        )
        for r in rows
    ]


@v1.post("/uploads", status_code=status.HTTP_201_CREATED)
async def _v1_upload_chat(
    request: Request,
    filename: str = Query(min_length=1, max_length=255, description="Export filename (directory components stripped)"),
    chat_type: ChatType = Query(default="telegram", description="Source platform for the exported archive"),
    mime_type: str = Query(
        default="application/json", min_length=1, max_length=99, description="MIME type of the uploaded export"
    ),
    chats: list[UploadChatChoice] | None = Query(
        default=None,
        max_length=1000,
        description="Conversations to import from an export holding several (code or name, case-insensitive, "
        "optional leading #), or * for all; repeat the parameter for each one",
    ),
    auth: AuthenticatedToken = Depends(require_scope("upload")),
    s3=Depends(get_s3_client),
    session=Depends(get_client),
) -> V1UploadStatus:
    """Upload a raw-byte chat export for background ingestion (disallowed for chat-restricted PATs)."""
    if auth.allowed_chat_ids is not None:
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="Chat-restricted tokens cannot upload exports",
            error_code=ErrorCode.forbidden,
        )
    safe_name = Path(filename).name.strip()
    if not safe_name or safe_name in (".", ".."):
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason="Invalid upload filename",
            error_code=ErrorCode.invalid_file,
        )
    content = await _read_upload_body(request, max_bytes=env.CHAT_UPLOAD_MAX_BYTES)
    if not content:
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason="Upload body must not be empty",
            error_code=ErrorCode.invalid_file,
        )

    async with acquire_conn() as conn:
        chat_type_row = await conn.fetchrow(
            "SELECT id, name FROM general.chat_types WHERE internal_code = $1",
            chat_type,
        )
    if chat_type_row is None:
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"Invalid chat type {chat_type!r}",
            error_code=ErrorCode.invalid_value,
        )

    chat_codes = await resolve_upload_chat_codes(chat_type, content, safe_name, chats)

    bucket = env.CHAT_UPLOADS_S3_BUCKET
    if not bucket:
        raise ValueError("CHAT_UPLOADS_S3_BUCKET must be set")

    get_hash, update_hash = compute_md5()
    file_path = f"{auth.user_id}/{uuid.uuid4().hex}-{safe_name}"

    # Release pooled DB connections before S3 network I/O
    await s3_file_upload(
        s3,
        session,
        data=_iter_bytes(content),
        bucket=bucket,
        key=file_path,
        on_chunk_received=update_hash,
        content_length=len(content),
    )
    commit_attempted = False
    try:
        chat_upload = ChatUploadDB(
            user_id=auth.user_id,
            filename=safe_name,
            md5=get_hash(),
            mime_type=mime_type,
            file_path=file_path,
            file_size=len(content),
            chat_type_id=chat_type_row["id"],
            chat_codes=chat_codes,
        )
        async with acquire_conn() as conn:
            async with conn.transaction():
                await chat_upload.supersede_failed(conn, max_retries=env.MAX_INGESTION_RETRIES)
                try:
                    file_id = await chat_upload.save(conn)
                except asyncpg.UniqueViolationError:
                    raise APIException(
                        status_code=status.HTTP_409_CONFLICT,
                        reason=f"File {safe_name!r} already uploaded",
                        error_code=ErrorCode.already_exists,
                    )
                commit_attempted = True
    except Exception:
        # Preserve S3 bytes if COMMIT outcome is uncertain (e.g. ConnectionDoesNotExistError on __aexit__).
        if not commit_attempted:
            try:
                await s3_delete_object(s3=s3, client=session, bucket=bucket, key=file_path)
            except Exception as cleanup_exc:
                # Avoid logging raw HTTP exceptions that may carry presigned S3 query params.
                logs.warning(
                    f"Failed to delete S3 object {file_path.partition('-')[0]!r} ({type(cleanup_exc).__name__})"
                )
        raise

    return V1UploadStatus(
        file_id=file_id,
        filename=safe_name,
        chat_id=None,
        chat_ids=[],
        chat_type=chat_type_row["name"],
        status="pending",
        error_count=0,
        created_at=chat_upload.created_at,
        processed_at=None,
    )


@v1.get("/keys")
async def _v1_get_keys(
    auth: AuthenticatedToken = Depends(require_scope("keys")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1KeysStatus:
    """Return status-only presence of configured BYOK provider keys (never returns secrets)."""
    return V1KeysStatus(keys=await UserDB.list_api_key_sources(conn, auth.user_id))


@v1.put("/keys/{source}")
async def _v1_set_key(
    body: ApiKeyPayload,
    source: AISource = PathParam(description="AI provider name for the BYOK key"),
    auth: AuthenticatedToken = Depends(require_scope("keys")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Encrypt and store one BYOK provider key for the authenticated user."""
    await UserDB.set_api_key(conn, user_id=auth.user_id, source=source, raw_key=body.api_key)
    return Status(status="ok", message=f"Updated API key for {source}")


@v1.delete("/keys/{source}")
async def _v1_delete_key(
    source: AISource = PathParam(description="AI provider name for the BYOK key to delete"),
    auth: AuthenticatedToken = Depends(require_scope("keys")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Delete one BYOK provider key for the authenticated user."""
    await UserDB.delete_api_key(conn, user_id=auth.user_id, source=source)
    return Status(status="ok", message=f"Deleted API key for {source}")


# Linking lets the chat account list and ask every archive from then on, so the token must hold what it hands over
# (read, ask) and the right to issue credentials (tokens)
_LINK_SCOPES: tuple[TokenScope, ...] = ("ask", "read", "tokens")


def _refuse_chat_restricted(auth: AuthenticatedToken) -> None:
    """Links reach every chat of the account, so a token limited to some chats cannot see or change them."""
    if auth.allowed_chat_ids is not None:
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="Chat-restricted tokens cannot manage linked chat accounts",
            error_code=ErrorCode.forbidden,
        )


@v1.post("/link")
async def _v1_link(
    body: V1LinkRequest,
    auth: AuthenticatedToken = Depends(require_user_token),
    conn: asyncpg.Connection = Depends(get_conn),
) -> V1LinkResult:
    """Show the chat account behind a one-time code, then link it to the authenticated user once confirmed."""
    missing = [scope for scope in _LINK_SCOPES if not auth.has_scope(scope)]
    if missing:
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason=f"Linking a chat account needs a token with the scopes {', '.join(_LINK_SCOPES)}",
            error_code=ErrorCode.forbidden,
        )
    _refuse_chat_restricted(auth)
    # Same rule as issuing a token: nothing a token creates may outlive it, and a link never expires
    if auth.expires_at is not None:
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="A link does not expire, so it cannot be made with an expiring token: use a token without an expiry",
            error_code=ErrorCode.forbidden,
        )

    async with conn.transaction():
        code = await IdentityLinkCode.claim(conn, body.code, consume=body.confirm)
        owner_id = None
        if code is not None:
            owner_id = (
                await UserIdentity.link(
                    conn,
                    user_id=auth.user_id,
                    provider=code.provider,
                    external_id=code.external_id,
                    workspace_name=code.workspace_name,
                    account_name=code.account_name,
                )
                if body.confirm
                else await UserIdentity.get_user_id(conn, code.provider, code.external_id)
            )
    # Raised after the transaction so a wrong guess stays counted
    if code is None:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason="Invalid or expired link code",
            error_code=ErrorCode.not_found,
        )
    if owner_id is not None and owner_id != auth.user_id:
        raise APIException(
            status_code=status.HTTP_409_CONFLICT,
            reason="This chat account is already linked to another user",
            error_code=ErrorCode.already_exists,
        )
    workspace_id, _, account_id = code.external_id.partition(":")
    return V1LinkResult(
        provider=code.provider,
        workspace_id=workspace_id,
        workspace_name=code.workspace_name,
        account_id=account_id or workspace_id,
        account_name=code.account_name,
        linked=owner_id == auth.user_id,
    )


_LINK_ID_PATTERN = r"^[A-Za-z0-9._-]{1,99}$"


@v1.get("/links")
async def _v1_list_links(
    auth: AuthenticatedToken = Depends(require_scope("read")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> list[V1Link]:
    """List the chat accounts allowed to ask about the authenticated user's chats."""
    _refuse_chat_restricted(auth)
    links: list[V1Link] = []
    for identity in await UserIdentity.list_for_user(conn, auth.user_id):
        workspace_id, _, account_id = identity.external_id.partition(":")
        links.append(
            V1Link(
                provider=identity.provider,
                workspace_id=workspace_id,
                workspace_name=identity.workspace_name,
                account_id=account_id or workspace_id,
                account_name=identity.account_name,
                created_at=identity.created_at,
            )
        )
    return links


@v1.delete("/links/{provider}/{workspace_id}/{account_id}")
async def _v1_remove_link(
    provider: IdentityProvider = PathParam(description="Platform of the linked account"),
    workspace_id: str = PathParam(pattern=_LINK_ID_PATTERN, description="Workspace identifier from /v1/links"),
    account_id: str = PathParam(pattern=_LINK_ID_PATTERN, description="Account identifier from /v1/links"),
    auth: AuthenticatedToken = Depends(require_scope("tokens")),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Remove one of the authenticated user's links, so that chat account can no longer ask about their chats."""
    _refuse_chat_restricted(auth)
    removed = await UserIdentity.unlink(conn, provider, f"{workspace_id}:{account_id}", user_id=auth.user_id)
    if not removed:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason="Link not found",
            error_code=ErrorCode.not_found,
        )
    return Status(status="ok", message=f"Removed the link with {provider} account {account_id}")
