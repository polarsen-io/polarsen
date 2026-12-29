import datetime as dt
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from typing import Literal

import asyncpg

__all__ = (
    "IdentityLinkCode",
    "IdentityProvider",
    "LINK_CODE_MAX_ATTEMPTS",
    "LINK_CODE_TTL_MINUTES",
    "UserIdentity",
)

IdentityProvider = Literal["slack"]

LINK_CODE_TTL_MINUTES = 10
LINK_CODE_MAX_ATTEMPTS = 5
# No I, L, O, U, 0 or 1, so a code read aloud or retyped stays unambiguous
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
_CODE_PREFIX_LEN = 4
_CODE_LEN = 12


@dataclass(frozen=True, slots=True)
class UserIdentity:
    """Dataclass mapping actions and rows for general.user_identities."""

    user_id: int
    provider: IdentityProvider
    external_id: str
    workspace_name: str | None
    account_name: str | None
    created_at: dt.datetime

    @staticmethod
    def slack_external_id(team_id: str, slack_user_id: str) -> str:
        """Return the external_id of a Slack user, unique across workspaces."""
        return f"{team_id}:{slack_user_id}"

    @staticmethod
    async def get_user_id(conn: asyncpg.Connection, provider: IdentityProvider, external_id: str) -> int | None:
        """Return the user an external account is linked to, or None when it is not linked."""
        return await conn.fetchval(
            "SELECT user_id FROM general.user_identities WHERE provider = $1 AND external_id = $2",
            provider,
            external_id,
        )

    @staticmethod
    async def link(
        conn: asyncpg.Connection,
        *,
        user_id: int,
        provider: IdentityProvider,
        external_id: str,
        workspace_name: str | None = None,
        account_name: str | None = None,
    ) -> int:
        """Link an external account to user_id unless already linked; return the user it is linked to."""
        owner_id = await conn.fetchval(
            """
            WITH inserted AS (
                INSERT INTO general.user_identities (user_id, provider, external_id, workspace_name, account_name)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT ON CONSTRAINT user_identities_pkey DO NOTHING
                RETURNING user_id
            )
            SELECT user_id FROM inserted
            UNION ALL
            SELECT user_id FROM general.user_identities WHERE provider = $2 AND external_id = $3
            LIMIT 1
            """,
            user_id,
            provider,
            external_id,
            workspace_name,
            account_name,
        )
        if owner_id is None:
            raise RuntimeError("Failed to link external identity")
        return owner_id

    @classmethod
    async def list_for_user(cls, conn: asyncpg.Connection, user_id: int) -> list["UserIdentity"]:
        """List the external accounts linked to user_id, oldest first."""
        rows = await conn.fetch(
            """
            SELECT user_id, provider, external_id, workspace_name, account_name, created_at
            FROM general.user_identities
            WHERE user_id = $1
            ORDER BY created_at, provider, external_id
            """,
            user_id,
        )
        return [cls(**dict(row)) for row in rows]

    @staticmethod
    async def unlink(
        conn: asyncpg.Connection, provider: IdentityProvider, external_id: str, *, user_id: int | None = None
    ) -> bool:
        """Remove the link of an external account, only if it is user_id's when given; return whether it existed."""
        row = await conn.fetchrow(
            """
            DELETE FROM general.user_identities
            WHERE provider = $1
              AND external_id = $2
              AND ($3::bigint IS NULL OR user_id = $3)
            RETURNING user_id
            """,
            provider,
            external_id,
            user_id,
        )
        return row is not None


@dataclass(frozen=True, slots=True)
class IdentityLinkCode:
    """Dataclass mapping actions and rows for general.identity_link_codes."""

    provider: IdentityProvider
    external_id: str
    workspace_name: str | None
    account_name: str | None

    @staticmethod
    def hash_code(code: str) -> str:
        """Return the hex SHA-256 digest of a normalized link code."""
        return hashlib.sha256(code.encode("utf-8")).hexdigest()

    @staticmethod
    def normalize(raw_code: str) -> str | None:
        """Strip separators and case from a typed code, or return None when it cannot be a code."""
        code = "".join(ch for ch in raw_code.upper() if ch != "-" and not ch.isspace())
        if len(code) != _CODE_LEN or any(ch not in _CODE_ALPHABET for ch in code):
            return None
        return code

    @staticmethod
    def format(code: str) -> str:
        """Group a normalized code in blocks of four for display."""
        return "-".join(code[i : i + 4] for i in range(0, len(code), 4))

    @classmethod
    async def create(
        cls,
        conn: asyncpg.Connection,
        *,
        provider: IdentityProvider,
        external_id: str,
        workspace_name: str | None = None,
        account_name: str | None = None,
    ) -> str:
        """Issue the single pending code of an external account and return it formatted for display."""
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LEN))
        async with conn.transaction():
            await conn.execute("DELETE FROM general.identity_link_codes WHERE expires_at <= now()")
            await conn.execute(
                """
                INSERT INTO general.identity_link_codes (
                    provider, external_id, code_prefix, code_hash, workspace_name, account_name, expires_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, now() + make_interval(mins => $7))
                ON CONFLICT ON CONSTRAINT identity_link_codes_pkey
                DO UPDATE SET code_prefix = EXCLUDED.code_prefix,
                              code_hash = EXCLUDED.code_hash,
                              workspace_name = EXCLUDED.workspace_name,
                              account_name = EXCLUDED.account_name,
                              attempts = 0,
                              expires_at = EXCLUDED.expires_at,
                              created_at = now()
                """,
                provider,
                external_id,
                code[:_CODE_PREFIX_LEN],
                cls.hash_code(code),
                workspace_name,
                account_name,
                LINK_CODE_TTL_MINUTES,
            )
        return cls.format(code)

    @classmethod
    async def claim(cls, conn: asyncpg.Connection, raw_code: str, *, consume: bool) -> "IdentityLinkCode | None":
        """Return the pending code matching raw_code, deleting it when consume; a wrong guess counts as an attempt."""
        code = cls.normalize(raw_code)
        if code is None:
            return None
        prefix, code_hash = code[:_CODE_PREFIX_LEN], cls.hash_code(code)
        async with conn.transaction():
            rows = await conn.fetch(
                """
                SELECT provider, external_id, code_hash, workspace_name, account_name
                FROM general.identity_link_codes
                WHERE code_prefix = $1
                  AND expires_at > now()
                  AND attempts < $2
                FOR UPDATE
                """,
                prefix,
                LINK_CODE_MAX_ATTEMPTS,
            )
            match = next((row for row in rows if hmac.compare_digest(row["code_hash"], code_hash)), None)
            if match is None:
                await conn.execute(
                    "UPDATE general.identity_link_codes SET attempts = attempts + 1 WHERE code_prefix = $1",
                    prefix,
                )
                return None
            if consume:
                await conn.execute(
                    "DELETE FROM general.identity_link_codes WHERE provider = $1 AND external_id = $2",
                    match["provider"],
                    match["external_id"],
                )
        return cls(
            provider=match["provider"],
            external_id=match["external_id"],
            workspace_name=match["workspace_name"],
            account_name=match["account_name"],
        )
