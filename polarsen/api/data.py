from collections.abc import Mapping
from dataclasses import dataclass
from typing import NotRequired, TypedDict, cast, get_args

import asyncpg
from tracktolib.pg import insert_returning

from polarsen.common.utils import AISource
from polarsen.db.ai import Sorter
from polarsen.db.chat import DbChat, check_access_to_chat as check_access_to_chat
from polarsen.db.crypto import decrypt_secret, encrypt_api_keys, encrypt_secret
from polarsen.logs import logs


class UserMeta(TypedDict):
    selected_model: NotRequired[str | None]
    selected_chat_id: NotRequired[int | None]


@dataclass
class User:
    @staticmethod
    async def upsert[K: str](
        conn: asyncpg.Connection,
        first_name: str | None = None,
        last_name: str | None = None,
        telegram_id: str | None = None,
        meta: UserMeta | None = None,
        api_keys: Mapping[K, str] | None = None,
    ) -> int:
        """
        Create a new user and return the user ID.
        """
        if not conn.is_in_transaction():
            logs.warning("upsert called outside of a transaction, this may lead to unexpected behavior")

        if telegram_id is not None:
            internal_code = f"telegram_{telegram_id}"
        else:
            raise ValueError("Could not create user without telegram_id")
        data = {
            "first_name": first_name,
            "last_name": last_name,
            "telegram_id": telegram_id,
            "internal_code": internal_code,
            "meta": meta,
            "api_keys": encrypt_api_keys(api_keys),
        }
        user_id = await insert_returning(
            conn,
            "general.users",
            data,
            returning="id",
            on_conflict="""
                ON CONFLICT ON CONSTRAINT unique_users_idx
                DO UPDATE SET first_name = COALESCE(EXCLUDED.first_name, t.first_name),
                              last_name = COALESCE(EXCLUDED.last_name, t.last_name),
                              telegram_id = COALESCE(EXCLUDED.telegram_id, t.telegram_id),
                              internal_code = COALESCE(EXCLUDED.internal_code, t.internal_code),
                              meta = COALESCE(t.meta, '{}') || EXCLUDED.meta,
                              api_keys = CASE
                                  WHEN EXCLUDED.api_keys IS NULL THEN t.api_keys
                                  ELSE COALESCE(t.api_keys, '{}') || EXCLUDED.api_keys
                              END
            """,
        )
        if user_id is None:
            user_id = await conn.fetchval("SELECT id FROM general.users WHERE telegram_id = $1", telegram_id)

        if user_id is None:
            raise ValueError(f"Failed to create or find user with telegram_id {telegram_id}")

        return user_id

    @staticmethod
    async def get_telegram_chat_username(conn: asyncpg.Connection, chat_id: int, user_id: int) -> str:
        """Return the owner's participant name in chat_id, falling back to their profile name."""
        row = await conn.fetchrow(
            """
            SELECT cu.username, u.first_name, u.last_name
            FROM general.users u
            LEFT JOIN general.chat_users cu
                ON cu.chat_id = $1 AND cu.internal_code = u.telegram_id
            WHERE u.id = $2
            """,
            chat_id,
            user_id,
        )
        if row is None:
            raise ValueError(f"User {user_id!r} not found")
        if row["username"]:
            return row["username"]
        profile = " ".join(part for part in (row["first_name"], row["last_name"]) if part)
        return profile or "User"

    @staticmethod
    async def get_meta(conn: asyncpg.Connection, user_id: int) -> dict:
        """Return the user's stored preferences, empty when none are set."""
        meta = await conn.fetchval("SELECT meta FROM general.users WHERE id = $1", user_id)
        return meta if isinstance(meta, dict) else {}

    @staticmethod
    async def merge_meta(conn: asyncpg.Connection, user_id: int, values: Mapping[str, object]) -> None:
        """Set some preference keys without touching the others."""
        await conn.execute(
            "UPDATE general.users SET meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb WHERE id = $1",
            user_id,
            dict(values),
        )

    @staticmethod
    async def set_api_key(conn: asyncpg.Connection, user_id: int, source: AISource, raw_key: str) -> bool:
        """Atomically store one encrypted provider key and requeue the user's failed chats."""
        stripped = raw_key.strip()
        if not stripped:
            raise ValueError("API key must not be empty")
        encrypted = encrypt_secret(stripped)
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                UPDATE general.users
                SET api_keys = COALESCE(api_keys, '{}'::jsonb) || jsonb_build_object($2::text, $3::text)
                WHERE id = $1
                RETURNING id
                """,
                user_id,
                source,
                encrypted,
            )
            if row is None:
                return False
            await DbChat.retry_failed(conn, created_by=user_id)
        return True

    @staticmethod
    async def delete_api_key(conn: asyncpg.Connection, user_id: int, source: AISource) -> bool:
        """Atomically remove one provider API key without touching other providers."""
        row = await conn.fetchrow(
            """
            UPDATE general.users
            SET api_keys = COALESCE(api_keys, '{}'::jsonb) - $2::text
            WHERE id = $1
            RETURNING id
            """,
            user_id,
            source,
        )
        return row is not None

    @staticmethod
    async def list_api_key_sources(conn: asyncpg.Connection, user_id: int) -> dict[AISource, bool]:
        """Return status-only presence map for each supported provider without decrypting secrets."""
        raw_keys = await conn.fetchval("SELECT api_keys FROM general.users WHERE id = $1", user_id)
        mapping = raw_keys if isinstance(raw_keys, Mapping) else {}
        return {
            source: isinstance(mapping.get(source), str) and bool(mapping[source].strip())
            for source in cast(tuple[AISource, ...], get_args(AISource))
        }

    @staticmethod
    async def set_sorter(conn: asyncpg.Connection, user_id: int, sorter: Sorter) -> bool:
        """Choose who sorts the user's messages, or return False while Polarsen is sorting one of their chats."""
        async with conn.transaction():
            # The worker shares this lock while it takes a chat
            await conn.execute("SELECT FROM general.users WHERE id = $1 FOR NO KEY UPDATE", user_id)
            if await conn.fetchval(
                """
                SELECT EXISTS (SELECT 1
                               FROM general.chats
                               WHERE created_by = $1
                                 AND NOT quarantined
                                 AND meta ->> 'status' = 'processing')
                """,
                user_id,
            ):
                return False
            await conn.execute("UPDATE general.users SET sorter = $2 WHERE id = $1", user_id, sorter)
        return True

    @staticmethod
    async def get_decrypted_api_key(conn: asyncpg.Connection, user_id: int, source: AISource) -> str | None:
        """Load and decrypt a user's current stored API key for source, or None when unset."""
        raw = await conn.fetchval(
            "SELECT NULLIF(BTRIM(api_keys ->> $2), '') FROM general.users WHERE id = $1",
            user_id,
            source,
        )
        if not isinstance(raw, str):
            return None
        decrypted = decrypt_secret(raw).strip()
        return decrypted or None


@dataclass
class Question:
    question: str
    user_id: int
    chat_id: int
    meta: dict | None
    feedback: str | None = None

    @property
    def data(self) -> dict:
        return {
            "question": self.question,
            "meta": self.meta,
            "feedback": self.feedback,
            "user_id": self.user_id,
            "chat_id": self.chat_id,
        }

    async def save(self, conn: asyncpg.Connection) -> int:
        question_id = await insert_returning(conn, "general.user_questions", self.data, returning="id")
        if question_id is None:
            raise ValueError(f"Failed to save question {self.question!r} for user {self.user_id}")
        return question_id

    @staticmethod
    async def update_feedback(conn: asyncpg.Connection, question_id: int, feedback: str) -> None:
        """
        Save feedback for a question.
        """
        await conn.execute(
            "UPDATE general.user_questions SET feedback = $1 WHERE id = $2",
            feedback,
            question_id,
        )
