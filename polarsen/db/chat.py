import datetime as dt
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Self

import asyncpg
import msgspec
from tracktolib.pg import insert_many, PGConflictQuery, insert_returning

from polarsen import env
from polarsen.common.utils import AISource
from polarsen.logs import logs
from .utils import TableID

__all__ = (
    "DBChatUser",
    "DBChatMessage",
    "TelegramMessage",
    "TelegramGroup",
    "CHAT_SOURCE_MAPPING",
    "ChatArchive",
    "ChatBusyError",
    "DbChat",
    "ChatUpload",
    "check_access_to_chat",
)


async def check_access_to_chat(conn: asyncpg.Connection, chat_id: int, user_id: int) -> bool:
    """Check whether user_id owns the non-quarantined chat archive."""
    result = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM general.chats
            WHERE id = $2
              AND created_by = $1
              AND NOT quarantined
        )
        """,
        user_id,
        chat_id,
    )
    return result is True


CHAT_SOURCE_MAPPING = {
    "telegram": 0,
}

DELETED_CHAT_NAME = "Deleted account"

# Messages converted and inserted at once, to bound memory on large exports
MESSAGES_BATCH_SIZE = 5_000

# Longer than the time between claiming an upload and locking it, which a live worker then keeps locked
CLAIM_GRACE = dt.timedelta(minutes=1)


@dataclass
class DBChatUser(TableID):
    username: str
    internal_code: str
    chat_id: int
    chat_source_id: int
    _created_at: dt.datetime | None = field(default=None, init=False)
    # created_at: dt.datetime | None = None

    @property
    def data(self):
        _data = super().data
        return _data

    @staticmethod
    async def bulk_save(conn: asyncpg.Connection, users: list["DBChatUser"]):
        await insert_many(
            conn,
            "general.chat_users",
            [m.data for m in users],
            # A re-export after account deletion must not erase the known name
            on_conflict=PGConflictQuery(
                query="ON CONFLICT (chat_id, chat_source_id, internal_code) DO UPDATE "
                "SET username = COALESCE(NULLIF(EXCLUDED.username, ''), t.username)"
            ),
        )

    @staticmethod
    async def get_ids(
        conn: asyncpg.Connection,
        internal_codes: list[str],
        *,
        chat_id: int,
        chat_source_id: int = CHAT_SOURCE_MAPPING["telegram"],
    ) -> dict[str, int]:
        query = (
            "SELECT id, internal_code FROM general.chat_users "
            "WHERE chat_id = $1 AND chat_source_id = $2 AND internal_code = ANY($3)"
        )
        _data = await conn.fetch(query, chat_id, chat_source_id, internal_codes)
        return {x["internal_code"]: x["id"] for x in _data}


@dataclass
class DbChat(TableID):
    internal_code: str
    name: str
    created_by: int
    chat_type_id: int = CHAT_SOURCE_MAPPING["telegram"]

    @property
    def data(self):
        _data = super().data
        return _data

    @staticmethod
    async def bulk_save(conn: asyncpg.Connection, chats: list["DbChat"]):
        await insert_many(
            conn,
            "general.chats",
            [m.data for m in chats],
            on_conflict=PGConflictQuery(
                query="ON CONFLICT (created_by, chat_type_id, internal_code) WHERE NOT quarantined DO UPDATE "
                f"SET name = COALESCE(NULLIF(EXCLUDED.name, '{DELETED_CHAT_NAME}'), t.name)"
            ),
        )

    @staticmethod
    async def get_ids(
        conn: asyncpg.Connection,
        internal_codes: list[str],
        *,
        created_by: int,
        chat_type_id: int = CHAT_SOURCE_MAPPING["telegram"],
    ) -> dict[str, int]:
        """Return mapping of internal_code to active chat ID for one owner and chat source."""
        query = (
            "SELECT id, internal_code FROM general.chats "
            "WHERE created_by = $1 AND chat_type_id = $2 AND internal_code = ANY($3) AND NOT quarantined"
        )
        _data = await conn.fetch(query, created_by, chat_type_id, internal_codes)
        return {x["internal_code"]: x["id"] for x in _data}

    @staticmethod
    async def get_user_ids(conn: asyncpg.Connection, chat_ids: list[int]) -> dict[int, int]:
        """Given a list of active chat IDs, return a mapping of chat ID to owner user ID."""
        query = "SELECT id, created_by FROM general.chats WHERE id = ANY($1) AND NOT quarantined"
        _data = await conn.fetch(query, chat_ids)
        return {x["id"]: x["created_by"] for x in _data}

    @staticmethod
    async def set_is_processing(conn: asyncpg.Connection, chat_ids: list[int]) -> None:
        """Set the chats as processing in the meta field."""
        await conn.execute(
            """
            UPDATE general.chats 
            SET meta = (COALESCE(meta, '{}') || jsonb_build_object(
                    'processing_started_at', now(),
                    'status', 'processing'
            )) - 'has_new_messages'
            WHERE id = ANY($1)
            """,
            chat_ids,
        )

    @staticmethod
    async def set_sorted(conn: asyncpg.Connection, chat_id: int, is_sorted: bool) -> None:
        """Mark a chat as done, or as waiting when messages are left, and forget its earlier failures."""
        await conn.execute(
            """
            UPDATE general.chats
            SET meta = CASE WHEN $2 THEN COALESCE(meta, '{}') || jsonb_build_object('processing_done_at', now(),
                                                                                    'status', 'done')
                            ELSE meta - 'status' END
                           - 'processing_error' - 'processing_error_at' - 'error_message' - 'attempts' - 'retry_after'
                           - 'has_new_messages'
            WHERE id = $1
              AND ($2 AND meta ->> 'status' = 'done') IS NOT TRUE
            """,
            chat_id,
            is_sorted,
        )

    @staticmethod
    async def set_has_new_messages(conn: asyncpg.Connection, chat_id: int) -> None:
        """Requeue an indexed chat, or have a running indexing requeue it once done."""
        await conn.execute(
            """
            UPDATE general.chats
            SET meta = CASE WHEN meta ->> 'status' = 'processing' THEN meta || '{"has_new_messages": true}'
                            ELSE meta - 'status' END
            WHERE id = $1
              AND meta ->> 'status' IN ('processing', 'done')
            """,
            chat_id,
        )

    @staticmethod
    async def set_processing_error(
        conn: asyncpg.Connection,
        chat_ids: list[int],
        message: str | None = None,
        *,
        max_retries: int = env.MAX_INGESTION_RETRIES,
        base_delay: float = env.INGESTION_RETRY_BASE_DELAY,
        max_delay: float = env.INGESTION_RETRY_MAX_DELAY,
    ) -> list[asyncpg.Record]:
        """Record a failed attempt with exponential backoff and mark failed once max_retries is reached."""
        return await conn.fetch(
            """
            WITH retried AS (
                SELECT id, COALESCE((meta ->> 'attempts')::int, 0) + 1 AS attempts
                FROM general.chats
                WHERE id = ANY($1)
                    FOR UPDATE
            )
            UPDATE general.chats c
            SET meta = COALESCE(c.meta, '{}') || jsonb_build_object(
                    'processing_error_at', now(),
                    'status', CASE WHEN r.attempts >= $3 THEN 'failed' ELSE 'error' END,
                    'error_message', $2::text,
                    'attempts', r.attempts,
                    'retry_after', CASE
                        WHEN r.attempts >= $3 THEN NULL
                        ELSE now() + make_interval(secs => LEAST($4 * power(2, LEAST(r.attempts - 1, 30)), $5))
                    END
            )
            FROM retried r
            WHERE c.id = r.id
            RETURNING c.id, c.internal_code, r.attempts, c.meta ->> 'status' AS status
            """,
            chat_ids,
            message,
            max_retries,
            base_delay,
            max_delay,
        )

    @staticmethod
    async def set_processing_done(conn: asyncpg.Connection, chat_ids: list[int]) -> None:
        """Set the chats as done in the meta field, or as waiting when messages arrived meanwhile."""
        await conn.execute(
            """
            UPDATE general.chats 
            SET meta = (COALESCE(meta, '{}') || jsonb_build_object(
                    'processing_done_at', now(),
                    'status', CASE WHEN meta ? 'has_new_messages' THEN NULL ELSE 'done' END
            )) - 'processing_error' - 'processing_error_at' - 'error_message' - 'attempts' - 'retry_after'
               - 'has_new_messages'
            WHERE id = ANY($1)
            """,
            chat_ids,
        )

    @staticmethod
    async def get_failed(
        conn: asyncpg.Connection, sources: Sequence[AISource], chat_id: int | None = None
    ) -> list[asyncpg.Record]:
        """Failed chats, quarantined included; `has_key` tells if the owner has a key for one of `sources`."""
        return await conn.fetch(
            """
            SELECT c.id,
                   c.quarantined,
                   EXISTS (SELECT 1 FROM unnest($1::text[]) AS source
                           WHERE NULLIF(BTRIM(u.api_keys ->> source), '') IS NOT NULL) AS has_key
            FROM general.chats c
                     JOIN general.users u ON u.id = c.created_by
            WHERE c.meta ->> 'status' = 'failed'
              AND ($2::bigint IS NULL OR c.id = $2)
            ORDER BY c.id
            """,
            list(sources),
            chat_id,
        )

    @staticmethod
    async def retry_failed(
        conn: asyncpg.Connection,
        created_by: int | None = None,
        *,
        chat_ids: Sequence[int] | None = None,
        only_failed: bool = False,
    ) -> list[int]:
        """Requeue an owner's or the given chats; unless `only_failed`, backed-off and running ones are renewed too."""
        if created_by is None and chat_ids is None:
            raise ValueError("retry_failed needs created_by or chat_ids")
        records = await conn.fetch(
            """
            UPDATE general.chats
            SET meta = CASE WHEN meta ->> 'status' = 'processing' THEN meta ELSE meta - 'status' END
                           - 'attempts' - 'retry_after'
            WHERE ($1::bigint IS NULL OR created_by = $1)
              AND ($2::bigint[] IS NULL OR id = ANY($2))
              AND meta ->> 'status' = ANY($3::text[])
              AND NOT quarantined
            RETURNING id
            """,
            created_by,
            None if chat_ids is None else list(chat_ids),
            ["failed"] if only_failed else ["failed", "error", "processing"],
        )
        return sorted(r["id"] for r in records)

    @staticmethod
    async def reset_processing(conn: asyncpg.Connection, chat_ids: list[int]) -> None:
        """Reset the processing status of the chats in the meta field."""
        await conn.execute(
            """
            UPDATE general.chats
            set meta = meta - 'status'
            where id = any($1)
            """,
            chat_ids,
        )


@dataclass
class DBChatMessage(TableID):
    chat_id: int
    chat_user_id: int
    sent_at: dt.datetime
    internal_code: str
    message: str
    reply_to_id: int | None = None
    reply_to_internal_code: str | None = None

    @property
    def data(self):
        _data = super().data
        return _data

    @staticmethod
    async def bulk_save(conn: asyncpg.Connection, messages: list["DBChatMessage"]):
        await insert_many(
            conn,
            "general.chat_messages",
            [m.data for m in messages],
            on_conflict=PGConflictQuery(keys=["chat_id", "internal_code"]),
        )

    @staticmethod
    async def count(conn: asyncpg.Connection, *, chat_id: int) -> int:
        """Number of messages stored for the chat."""
        return await conn.fetchval("SELECT count(*) FROM general.chat_messages WHERE chat_id = $1", chat_id)

    @staticmethod
    async def get_ids(conn: asyncpg.Connection, internal_codes: list[str], *, chat_id: int) -> dict[str, int]:
        query = "SELECT id, internal_code FROM general.chat_messages WHERE chat_id = $1 AND internal_code = ANY($2)"
        _data = await conn.fetch(query, chat_id, internal_codes)
        return {x["internal_code"]: x["id"] for x in _data}


def _iter_texts(node: object) -> Iterator[str]:
    """Yield the strings found under a `text` key at any depth, in document order."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "text" and isinstance(value, str):
                yield value
            elif key != "old_text":
                yield from _iter_texts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_texts(item)


class TelegramTextPart(msgspec.Struct, gc=False):
    """Formatted part of a message (link, mention, code...), limited to its text."""

    text: str


class TelegramMessage(msgspec.Struct, gc=False):
    """Message of a Telegram export, limited to the fields we store. Service and unsupported ones lack most fields."""

    message_id: int = msgspec.field(name="id")
    message_date: dt.datetime | None = msgspec.field(default=None, name="date")
    from_user_id: str | int | None = msgspec.field(default=None, name="from_id")
    from_user: str | None = msgspec.field(default=None, name="from")  # null for deleted accounts
    text: str | list[str | TelegramTextPart] | None = None
    rich_message: dict[str, object] | None = None  # replaces text since Telegram Desktop 7.5
    action: str | None = None
    reply_to_message_id: int | None = None

    @property
    def is_stored(self) -> bool:
        return self.action is None and self.from_user_id is not None

    @property
    def plain_text(self) -> str:
        if self.rich_message is not None:
            return " ".join(_iter_texts(self.rich_message))
        if self.text is None:
            raise ValueError(f"Telegram message {self.message_id} has no text")
        if isinstance(self.text, str):
            return self.text
        return " ".join(part if isinstance(part, str) else part.text for part in self.text)

    def to_db_message(self, chat_id: int, chat_user_id: int, reply_to_chat_id: int | None = None) -> DBChatMessage:
        if self.message_date is None:
            raise ValueError(f"Telegram message {self.message_id} has no date")
        reply_code = (
            str(self.reply_to_message_id)
            if self.reply_to_message_id is not None and self.reply_to_message_id != self.message_id
            else None
        )
        return DBChatMessage(
            chat_id=chat_id,
            internal_code=str(self.message_id),
            sent_at=self.message_date,
            message=self.plain_text,
            chat_user_id=chat_user_id,
            reply_to_id=reply_to_chat_id,
            reply_to_internal_code=reply_code,
        )

    def to_db_user(self, chat_id: int) -> DBChatUser:
        return DBChatUser(
            chat_id=chat_id,
            internal_code=str(self.from_user_id),
            username=self.from_user or "",
            chat_source_id=CHAT_SOURCE_MAPPING["telegram"],
        )


class TelegramGroup(msgspec.Struct):
    """Telegram export of a single chat."""

    group_id: int = msgspec.field(name="id")
    group_type: str = msgspec.field(name="type")
    name: str | None  # null for deleted accounts
    messages: list[TelegramMessage]

    @classmethod
    def load(cls, export: bytes) -> "TelegramGroup":
        """Parse a JSON export, keeping only the messages that have a sender."""
        group = msgspec.json.decode(export, type=cls)
        kept = [m for m in group.messages if m.is_stored]
        nb_skipped = len(group.messages) - len(kept)
        if nb_skipped > 0:
            logs.warning(f"Skipped {nb_skipped} messages")
        if not kept and any(m.action is None for m in group.messages):
            raise ValueError("Telegram export has no message with a sender")
        group.messages = kept
        return group

    def to_db_chat(self, created_by: int) -> DbChat:
        return DbChat(
            internal_code=str(self.group_id),
            name=self.name or DELETED_CHAT_NAME,
            created_by=created_by,
            chat_type_id=CHAT_SOURCE_MAPPING["telegram"],
        )

    async def save(self, conn: asyncpg.Connection, created_by: int) -> int:
        """Save the group, its senders, messages, and in-archive replies for created_by."""
        source_id = CHAT_SOURCE_MAPPING["telegram"]
        db_chat = self.to_db_chat(created_by=created_by)
        await DbChat.bulk_save(conn, [db_chat])
        chat_ids = await DbChat.get_ids(conn, [db_chat.internal_code], created_by=created_by, chat_type_id=source_id)
        chat_id = chat_ids[str(self.group_id)]

        chat_users: dict[str | int | None, DBChatUser] = {}
        for m in self.messages:
            if m.from_user or m.from_user_id not in chat_users:
                chat_users[m.from_user_id] = m.to_db_user(chat_id=chat_id)
        if chat_users:
            logs.info(f"Saving {len(chat_users)} chat users")
            await DBChatUser.bulk_save(conn, list(chat_users.values()))

        # Link only the archive owner (chat_user_id stays NULL if the owner never posted)
        await conn.execute(
            """
            INSERT INTO general.user_chats (user_id, chat_id, chat_user_id)
            SELECT u.id, $2, cu.id
            FROM general.users u
            LEFT JOIN general.chat_users cu
                ON cu.chat_id = $2
               AND cu.chat_source_id = $3
               AND cu.internal_code = u.telegram_id
            WHERE u.id = $1
            ON CONFLICT (user_id, chat_id) DO UPDATE
                SET chat_user_id = COALESCE(EXCLUDED.chat_user_id, general.user_chats.chat_user_id)
            """,
            created_by,
            chat_id,
            source_id,
        )

        if not chat_users:
            logs.warning("No chat users to save, skipping")
            return chat_id

        db_users = await DBChatUser.get_ids(
            conn, [x.internal_code for x in chat_users.values()], chat_id=chat_id, chat_source_id=source_id
        )
        chat_user_ids = {m.internal_code: db_users[m.internal_code] for m in chat_users.values()}

        nb_before = await DBChatMessage.count(conn, chat_id=chat_id)
        logs.info(f"Saving {len(self.messages)} chat messages")
        for batch in batched(self.messages, MESSAGES_BATCH_SIZE):
            await DBChatMessage.bulk_save(
                conn,
                [m.to_db_message(chat_user_id=chat_user_ids[str(m.from_user_id)], chat_id=chat_id) for m in batch],
            )

        if await DBChatMessage.count(conn, chat_id=chat_id) > nb_before:
            await DbChat.set_has_new_messages(conn, chat_id)

        # Resolve any pending reply links in this archive (including out-of-order parent arrivals)
        await conn.execute(
            """
            UPDATE general.chat_messages child
            SET reply_to_id = parent.id
            FROM general.chat_messages parent
            WHERE child.chat_id = $1
              AND child.reply_to_id IS NULL
              AND child.reply_to_internal_code IS NOT NULL
              AND parent.chat_id = $1
              AND parent.internal_code = child.reply_to_internal_code
              AND parent.id <> child.id
            """,
            chat_id,
        )
        # Break any multi-message reply cycles within this archive so recursive thread views stay complete
        await conn.execute(
            """
            WITH RECURSIVE walk(start_id, curr_id, hit_start, path) AS (
                SELECT id, reply_to_id, FALSE, ARRAY[id]
                FROM general.chat_messages
                WHERE chat_id = $1 AND reply_to_id IS NOT NULL
                UNION ALL
                SELECT w.start_id, m.reply_to_id, m.reply_to_id = w.start_id, w.path || m.id
                FROM walk w
                JOIN general.chat_messages m
                    ON m.chat_id = $1 AND m.id = w.curr_id AND m.reply_to_id IS NOT NULL
                WHERE NOT w.hit_start AND NOT (m.id = ANY(w.path))
            )
            UPDATE general.chat_messages
            SET reply_to_id = NULL,
                reply_to_internal_code = NULL
            WHERE chat_id = $1
              AND id IN (SELECT start_id FROM walk WHERE hit_start)
            """,
            chat_id,
        )

        return chat_id


class ChatBusyError(Exception):
    """Raised when an upload may still write to the chat to delete."""


@dataclass(frozen=True)
class ChatArchive:
    """An owner's chat to delete, with the uploads to erase: its own, and failed ones that could be about it."""

    chat_id: int
    created_by: int
    upload_ids: tuple[int, ...]
    file_paths: tuple[str, ...]

    @classmethod
    async def load(cls, conn: asyncpg.Connection, chat_id: int, created_by: int) -> Self | None:
        """Return an owner's chat, or None if they have no such chat; nothing can write to it until the transaction ends."""
        if not conn.is_in_transaction():
            raise RuntimeError("ChatArchive.load must be called in a transaction")
        found = await conn.fetchval(
            "SELECT id FROM general.chats WHERE id = $1 AND created_by = $2 AND NOT quarantined FOR UPDATE",
            chat_id,
            created_by,
        )
        if found is None:
            return None
        # Not linked to a chat until processed: any of the owner's uploads could be about this one
        if await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1
                           FROM general.chat_uploads
                           WHERE user_id = $1
                             AND processed_at IS NULL
                             AND (claimed_at IS NOT NULL OR error_count < $2))
            """,
            created_by,
            env.MAX_INGESTION_RETRIES,
        ):
            raise ChatBusyError(f"User {created_by} has an upload in progress")
        uploads = await conn.fetch(
            """
            SELECT id, file_path
            FROM general.chat_uploads
            WHERE chat_id = $1
               OR (user_id = $2 AND processed_at IS NULL AND claimed_at IS NULL AND error_count >= $3)
            ORDER BY id
            FOR UPDATE
            """,
            chat_id,
            created_by,
            env.MAX_INGESTION_RETRIES,
        )
        return cls(
            chat_id,
            created_by,
            upload_ids=tuple(u["id"] for u in uploads),
            file_paths=tuple(u["file_path"] for u in uploads),
        )

    async def delete(self, conn: asyncpg.Connection) -> None:
        """Delete the chat and all that derives from it, in the transaction that loaded it; foreign keys cascade."""
        # Older rows hold prompts, and questions that don't say which chat they are about: clear all the owner's
        await conn.execute(
            """
            UPDATE ai.requests
            SET payload = NULL,
                meta    = meta - 'thinking_text'
            WHERE user_id = $1
              AND payload IS NOT NULL
            """,
            self.created_by,
        )
        await conn.execute("DELETE FROM general.user_questions WHERE user_id = $1 AND chat_id IS NULL", self.created_by)
        await conn.execute("DELETE FROM general.chat_uploads WHERE id = ANY($1::bigint[])", list(self.upload_ids))
        await conn.execute("DELETE FROM general.chats WHERE id = $1", self.chat_id)


@dataclass
class ChatUpload(TableID):
    user_id: int
    filename: str
    md5: str
    mime_type: str
    file_size: int | None
    file_path: str
    chat_type_id: int
    processed_at: dt.datetime | None = None

    @property
    def data(self) -> dict:
        return {
            "user_id": self.user_id,
            "filename": self.filename,
            "md5": self.md5,
            "mime_type": self.mime_type,
            "file_size": self.file_size,
            "file_path": self.file_path,
            "chat_type_id": self.chat_type_id,
        }

    async def save(self, conn: asyncpg.Connection) -> int:
        _data = await insert_returning(conn, "general.chat_uploads", self.data, returning=["id", "created_at"])
        if _data is None:
            raise ValueError(f"Failed to save chat upload {self.filename!r} for user {self.user_id}")
        self._id = _data["id"]
        self._created_at = _data["created_at"]
        return _data["id"]

    @staticmethod
    async def count_pending(conn: asyncpg.Connection, *, max_retries: int) -> int:
        """Count the uploads a worker can claim."""
        return await conn.fetchval(
            """
            SELECT count(*)
            FROM general.chat_uploads
            WHERE processed_at IS NULL
              AND claimed_at IS NULL
              AND error_count < $1
            """,
            max_retries,
        )

    @staticmethod
    async def claim(
        conn: asyncpg.Connection, *, max_retries: int, exclude: Sequence[int] = ()
    ) -> asyncpg.Record | None:
        """
        Mark the oldest pending upload as started; commit it before processing.
        One that already failed runs alone, so it cannot take others down with it again: wait for its turn (None).
        """
        async with conn.transaction():
            # Serialize claims, so that each one sees the others
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('general.chat_uploads.claim', 0))")
            return await conn.fetchrow(
                """
                WITH next_upload AS (
                    SELECT id, error_count
                    FROM general.chat_uploads
                    WHERE processed_at IS NULL
                      AND claimed_at IS NULL
                      AND error_count < $1
                      AND id <> ALL($2::bigint[])
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE general.chat_uploads cu
                SET claimed_at = clock_timestamp()
                FROM next_upload n
                WHERE cu.id = n.id
                  AND NOT EXISTS (
                      SELECT 1
                      FROM general.chat_uploads running
                      WHERE running.processed_at IS NULL
                        AND running.claimed_at IS NOT NULL
                        AND (running.error_count > 0 OR n.error_count > 0)
                  )
                RETURNING cu.id, cu.file_path, cu.chat_type_id, cu.claimed_at, cu.user_id AS uploaded_by,
                    (SELECT c.internal_code FROM general.chat_types c WHERE c.id = cu.chat_type_id) AS chat_source
                """,
                max_retries,
                list(exclude),
            )

    @staticmethod
    async def lock_claim(conn: asyncpg.Connection, upload_id: int, claimed_at: dt.datetime) -> bool:
        """Lock a claimed upload until the end of the transaction; False if the claim is no longer ours."""
        locked = await conn.fetchval(
            "SELECT TRUE FROM general.chat_uploads WHERE id = $1 AND claimed_at = $2 FOR UPDATE SKIP LOCKED",
            upload_id,
            claimed_at,
        )
        return bool(locked)

    @staticmethod
    async def fail_abandoned(conn: asyncpg.Connection) -> list[int]:
        """Count a failed attempt for claimed uploads nobody holds a lock on: their worker died. Returns their ids."""
        records = await conn.fetch(
            """
            WITH abandoned AS (
                SELECT id
                FROM general.chat_uploads
                WHERE processed_at IS NULL
                  AND claimed_at < NOW() - $1::interval
                FOR UPDATE SKIP LOCKED
            )
            UPDATE general.chat_uploads cu
            SET error_count = cu.error_count + 1,
                error_at = NOW(),
                claimed_at = NULL
            FROM abandoned a
            WHERE cu.id = a.id
            RETURNING cu.id
            """,
            CLAIM_GRACE,
        )
        return [r["id"] for r in records]

    @staticmethod
    async def mark_processed(conn: asyncpg.Connection, chat_id: int, upload_id: int) -> None:
        await conn.execute(
            """
            UPDATE general.chat_uploads 
            SET processed_at = NOW(),
                claimed_at = NULL,
                chat_id = $2
            WHERE id = $1
                """,
            upload_id,
            chat_id,
        )

    @staticmethod
    async def mark_error(conn: asyncpg.Connection, upload_id: int) -> int:
        """Record a failed ingestion attempt and return the new error count."""
        error_count = await conn.fetchval(
            """
            UPDATE general.chat_uploads
            SET error_count = error_count + 1,
                error_at = NOW(),
                claimed_at = NULL
            WHERE id = $1
            RETURNING error_count
            """,
            upload_id,
        )
        if error_count is None:
            raise ValueError(f"Chat upload {upload_id} not found")
        return error_count
