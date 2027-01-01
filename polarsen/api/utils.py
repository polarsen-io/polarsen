import asyncio
import textwrap
from collections.abc import Sequence
from enum import Enum

import asyncpg
import msgspec
from starlette import status

from polarsen import env
from polarsen.db.crypto import decrypt_api_keys
from polarsen.sources import MULTI_CHAT_SOURCES, ChatChoiceError, choose_chats, get_source
from polarsen.sources.base import ArchiveError
from .models import ChatOverview, ChatUpload, User

__all__ = (
    "coerce_str_to_int",
    "APIException",
    "ErrorCode",
    "get_user",
    "get_user_chats",
    "check_32_bit",
    "resolve_upload_chat_codes",
)

# Bounds of the conversation list returned with a refused choice
_MAX_LISTED_CHATS = 50
_MAX_LISTED_NAME_LENGTH = 80


def check_32_bit(n):
    return n < 1 << 31


def coerce_str_to_int(data: int | str | None) -> int:
    if data is None:
        return -1
    try:
        value = int(data)
    except ValueError:
        return -1

    if not check_32_bit(value):
        return -1

    # To avoid "00001" being accepted
    if str(value) != str(data):
        value = -1

    return value


class ErrorCode(Enum):
    invalid_value = "invalid_value"
    invalid_body = "invalid_body"
    nothing_to_do = "nothing_to_do"
    already_exists = "already_exists"
    invalid_action = "invalid_action"
    invalid_headers = "invalid_headers"
    # Auth
    invalid_login = "invalid_login"
    invalid_token = "invalid_token"
    missing_api_key = "missing_api_key"
    rejected_api_key = "rejected_api_key"
    user_not_found = "user_not_found"
    email_taken = "email_taken"
    username_taken = "username_taken"
    # Files
    invalid_file = "invalid_file"
    not_found = "not_found"
    #
    forbidden = "forbidden"
    #
    timeout = "timeout"
    payment_error = "payment_error"
    # Email
    email_error = "email_error"


class APIException(Exception):
    def __init__(self, *, reason: str, error_code: ErrorCode, status_code: int = 422, **kwargs):
        self.status_code = status_code
        self.reason = reason
        self.error_code = error_code.value
        self.headers = kwargs.pop("headers", None)
        self.payload = kwargs


async def resolve_upload_chat_codes(
    chat_type: str, content: bytes, filename: str, chats: Sequence[str] | None
) -> list[str] | None:
    """Return the codes of the conversations to import, or None when the source has one conversation per file."""
    source = get_source(chat_type)
    if source is None:
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"Importing {chat_type!r} exports is not supported yet",
            error_code=ErrorCode.invalid_value,
        )
    if chat_type not in MULTI_CHAT_SOURCES:
        if chats:
            raise APIException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                reason=f"A {chat_type!r} export holds one conversation: 'chats' is not supported",
                error_code=ErrorCode.invalid_value,
            )
        return None
    try:
        # Reading the ZIP index is CPU-bound
        refs = await asyncio.to_thread(source.list_chats, content, filename)
        return choose_chats(refs, chats)
    except ChatChoiceError as exc:
        listed = [
            {"code": ref.code, "name": ref.name[:_MAX_LISTED_NAME_LENGTH]} for ref in exc.available[:_MAX_LISTED_CHATS]
        ]
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason=str(exc),
            error_code=ErrorCode.invalid_value,
            available_chats=listed,
            available_chats_total=len(exc.available),
        ) from exc
    except ArchiveError as exc:
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason=str(exc),
            error_code=ErrorCode.invalid_file,
        ) from exc


_GET_USER_CHATS_QUERY = textwrap.dedent(
    """
    SELECT id,
           name,
           _messages.last_sent_at as cutoff_date,
           _messages.nb_messages as message_count,
           _groups.nb_groups as discussion_count,
           CASE
               WHEN meta ->> 'status' = 'failed' THEN 'failed'
               WHEN meta ->> 'status' IS DISTINCT FROM 'done' OR _groups.nb_pending > 0 THEN 'indexing'
               WHEN _groups.nb_embedded > 0 THEN 'ready'
               ELSE 'failed'
           END as state
    FROM general.chats
             left join lateral (
        select max(sent_at)::date as last_sent_at, count(*) as nb_messages
        from general.chat_messages
        where chat_id = general.chats.id
        ) as _messages on true
             left join lateral (
        select count(g.id) as nb_groups,
               count(e.id) as nb_embedded,
               count(*) filter (
                   where e.id is null and g.meta ->> 'embeddings_status' is distinct from 'failed'
               ) as nb_pending
        from ai.message_groups g
                 left join ai.mistral_group_embeddings e on e.group_id = g.id
        where g.chat_id = general.chats.id
        ) as _groups on true
    where created_by = $1
      and NOT quarantined
    ORDER BY name desc
    """
)


async def get_user_chats(conn: asyncpg.Connection, user_id: int) -> list[ChatOverview]:
    """Get the list of chats for a user based on its ID."""
    chats = await conn.fetch(_GET_USER_CHATS_QUERY, user_id)
    return [msgspec.convert(dict(chat), ChatOverview) for chat in chats]


async def get_user_uploads(conn: asyncpg.Connection, user_id: int) -> list[ChatUpload]:
    """Get the list of uploads for a user based on its ID."""
    uploads = await conn.fetch(
        """
        SELECT cu.id as file_id, 
               cu.filename,
               cu.file_path,
               cu.created_at,
               ct.name as chat_type,
               cu.processed_at,
               CASE
                   WHEN cu.processed_at IS NOT NULL THEN 'processed'
                   WHEN cu.error_count >= $2 THEN 'failed'
                   ELSE 'pending'
               END as status
        FROM general.chat_uploads cu
        left join general.chat_types ct on cu.chat_type_id = ct.id
        WHERE user_id = $1
          AND NOT cu.superseded
        ORDER BY created_at desc
        """,
        user_id,
        env.MAX_INGESTION_RETRIES,
    )
    return [msgspec.convert(dict(upload), ChatUpload) for upload in uploads]


_GET_USER_QUERY = """
                  select id,
                         first_name,
                         last_name,
                         telegram_id,
                         api_keys,
                         meta,
                         sorter
                  from general.users
                  where telegram_id = $1
                  """


async def get_user(conn: asyncpg.Connection, telegram_id: str) -> User | None:
    """Load user data by Telegram ID."""
    user = await conn.fetchrow(_GET_USER_QUERY, telegram_id)
    if user is None:
        return None

    chats = await get_user_chats(conn, user_id=user["id"])
    uploads = await get_user_uploads(conn, user_id=user["id"])
    return msgspec.convert(
        {
            **dict(user),
            "api_keys": decrypt_api_keys(user["api_keys"]),
            "chats": chats,
            "uploads": uploads,
        },
        User,
    )
