import datetime as dt
import hashlib
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal, cast, get_args

import asyncpg

__all__ = (
    "AuthenticatedToken",
    "CreatedUserToken",
    "DEFAULT_TOKEN_SCOPES",
    "TOKEN_PREFIX",
    "TokenScope",
    "UserTokenRecord",
    "VALID_TOKEN_SCOPES",
    "create_user_token",
    "generate_raw_token",
    "hash_token",
    "list_user_tokens",
    "parse_scopes",
    "revoke_user_token",
    "verify_user_token",
)

TOKEN_PREFIX = "pls_"
_TOKEN_RANDOM_BYTES = 32
_DISPLAY_PREFIX_LEN = 12  # "pls_" + first 8 random characters
_LAST_USED_THROTTLE_MINUTES = 5

TokenScope = Literal["read", "ask", "upload", "keys", "tokens"]
VALID_TOKEN_SCOPES: frozenset[TokenScope] = frozenset(cast(tuple[TokenScope, ...], get_args(TokenScope)))
DEFAULT_TOKEN_SCOPES: tuple[TokenScope, ...] = ("read",)


@dataclass(frozen=True, slots=True)
class UserTokenRecord:
    id: int
    user_id: int
    name: str
    token_prefix: str
    scopes: tuple[TokenScope, ...]
    allowed_chat_ids: tuple[int, ...] | None
    expires_at: dt.datetime | None
    revoked_at: dt.datetime | None
    last_used_at: dt.datetime | None
    created_at: dt.datetime


@dataclass(frozen=True, slots=True)
class CreatedUserToken:
    record: UserTokenRecord
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AuthenticatedToken:
    token_id: int
    user_id: int
    scopes: frozenset[TokenScope]
    allowed_chat_ids: frozenset[int] | None

    def has_scope(self, scope: TokenScope) -> bool:
        """Return whether the token grants the requested scope."""
        return scope in self.scopes

    def allows_chat(self, chat_id: int) -> bool:
        """Return whether chat_id passes the token's optional chat allowlist."""
        return self.allowed_chat_ids is None or chat_id in self.allowed_chat_ids


def hash_token(raw_token: str) -> str:
    """Return the hex SHA-256 digest of a raw personal API token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_raw_token() -> tuple[str, str, str]:
    """Generate a fresh pls_ token along with its safe display prefix and SHA-256 hash."""
    raw_token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(_TOKEN_RANDOM_BYTES)}"
    return raw_token, raw_token[:_DISPLAY_PREFIX_LEN], hash_token(raw_token)


def parse_scopes(scopes: Iterable[str]) -> tuple[TokenScope, ...]:
    """Validate and deduplicate token scopes in deterministic sorted order."""
    normalized: set[TokenScope] = set()
    for raw in scopes:
        scope = raw.strip()
        if scope not in VALID_TOKEN_SCOPES:
            allowed = ", ".join(sorted(VALID_TOKEN_SCOPES))
            raise ValueError(f"Invalid scope {raw!r}; expected one of: {allowed}")
        normalized.add(scope)
    if not normalized:
        raise ValueError("At least one token scope must be provided")
    return tuple(sorted(normalized))


def _record_from_row(row: asyncpg.Record) -> UserTokenRecord:
    allowed = row["allowed_chat_ids"]
    return UserTokenRecord(
        id=row["id"],
        user_id=row["user_id"],
        name=row["name"],
        token_prefix=row["token_prefix"],
        scopes=tuple(cast(list[TokenScope], row["scopes"])),
        allowed_chat_ids=tuple(allowed) if allowed is not None else None,
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        last_used_at=row["last_used_at"],
        created_at=row["created_at"],
    )


async def create_user_token(
    conn: asyncpg.Connection,
    *,
    user_id: int,
    name: str,
    scopes: Iterable[str] = DEFAULT_TOKEN_SCOPES,
    allowed_chat_ids: Iterable[int] | None = None,
    expires_at: dt.datetime | None = None,
) -> CreatedUserToken:
    """Issue and persist a hashed personal API token, returning the plaintext once."""
    clean_name = name.strip()
    if not clean_name or len(clean_name) >= 200:
        raise ValueError("Token name must be between 1 and 199 characters")
    valid_scopes = list(parse_scopes(scopes))

    clean_chats: list[int] | None = None
    if allowed_chat_ids is not None:
        clean_chats = sorted(set(allowed_chat_ids))
        if not clean_chats:
            raise ValueError("allowed_chat_ids must be None or non-empty")
        if any(cid <= 0 for cid in clean_chats):
            raise ValueError("allowed_chat_ids must contain positive integers")

    raw_token, token_prefix, token_hash = generate_raw_token()
    row = await conn.fetchrow(
        """
        INSERT INTO general.user_tokens (
            user_id, name, token_prefix, token_hash, scopes, allowed_chat_ids, expires_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING id, user_id, name, token_prefix, scopes, allowed_chat_ids,
                  expires_at, revoked_at, last_used_at, created_at
        """,
        user_id,
        clean_name,
        token_prefix,
        token_hash,
        valid_scopes,
        clean_chats,
        expires_at,
    )
    if row is None:
        raise RuntimeError("Failed to insert user token")
    return CreatedUserToken(record=_record_from_row(row), token=raw_token)


async def verify_user_token(conn: asyncpg.Connection, raw_token: str) -> AuthenticatedToken | None:
    """Validate a raw pls_ token against active non-expired rows and throttle last_used_at updates."""
    if not raw_token.startswith(TOKEN_PREFIX) or len(raw_token) < _DISPLAY_PREFIX_LEN + 8:
        return None
    token_hash = hash_token(raw_token)
    row = await conn.fetchrow(
        """
        SELECT id, user_id, scopes, allowed_chat_ids, last_used_at
        FROM general.user_tokens
        WHERE token_hash = $1
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > NOW())
        """,
        token_hash,
    )
    if row is None:
        return None

    last_used: dt.datetime | None = row["last_used_at"]
    now = dt.datetime.now(dt.UTC)
    if last_used is None or (now - last_used) >= dt.timedelta(minutes=_LAST_USED_THROTTLE_MINUTES):
        await conn.execute(
            """
            UPDATE general.user_tokens
            SET last_used_at = NOW()
            WHERE id = $1
              AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '5 minutes')
            """,
            row["id"],
        )

    allowed = row["allowed_chat_ids"]
    return AuthenticatedToken(
        token_id=row["id"],
        user_id=row["user_id"],
        scopes=frozenset(cast(list[TokenScope], row["scopes"])),
        allowed_chat_ids=frozenset(allowed) if allowed is not None else None,
    )


async def list_user_tokens(
    conn: asyncpg.Connection, user_id: int, *, include_revoked: bool = False
) -> list[UserTokenRecord]:
    """List personal API token metadata (never hashes or secrets) for user_id."""
    rows = await conn.fetch(
        """
        SELECT id, user_id, name, token_prefix, scopes, allowed_chat_ids,
               expires_at, revoked_at, last_used_at, created_at
        FROM general.user_tokens
        WHERE user_id = $1
          AND ($2::boolean OR revoked_at IS NULL)
        ORDER BY created_at DESC, id DESC
        """,
        user_id,
        include_revoked,
    )
    return [_record_from_row(row) for row in rows]


async def revoke_user_token(conn: asyncpg.Connection, token_id: int, *, user_id: int | None = None) -> bool:
    """Revoke an active personal API token; when user_id is given, enforce ownership."""
    row = await conn.fetchrow(
        """
        UPDATE general.user_tokens
        SET revoked_at = NOW()
        WHERE id = $1
          AND revoked_at IS NULL
          AND ($2::bigint IS NULL OR user_id = $2)
        RETURNING id
        """,
        token_id,
        user_id,
    )
    return row is not None
