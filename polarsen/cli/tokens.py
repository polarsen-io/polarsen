import datetime as dt

from piou import CommandGroup, Derived, Option

from polarsen.db.tokens import (
    DEFAULT_TOKEN_SCOPES,
    create_user_token,
    list_user_tokens,
    revoke_user_token,
)
from polarsen.pg import get_conn
from polarsen.utils import get_pg_url

__all__ = ("token_group",)

token_group = CommandGroup("token", help="Manage personal API tokens")


def _parse_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


@token_group.command("create", help="Create a personal API token for a user")
async def create_token_cmd(
    pg_url=Derived(get_pg_url),
    user_id: int = Option(..., "--user-id", help="Owner user ID"),
    name: str = Option(..., "--name", help="Human-readable token label"),
    scopes: str = Option(
        ",".join(DEFAULT_TOKEN_SCOPES), "--scopes", help="Comma-separated scopes (read,ask,upload,keys,tokens)"
    ),
    chat_ids: str | None = Option(None, "--chat-ids", help="Optional comma-separated allowed chat IDs"),
    expires_days: int | None = Option(None, "--expires-days", help="Optional lifetime in days"),
):
    """Issue a personal API token and print it once to stdout."""
    parsed_scopes = _parse_csv(scopes)
    parsed_chat_ids: list[int] | None = None
    if chat_ids is not None:
        parsed_chat_ids = [int(item) for item in _parse_csv(chat_ids)]
    expires_at: dt.datetime | None = None
    if expires_days is not None:
        if expires_days <= 0:
            raise ValueError("--expires-days must be a positive integer")
        expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(days=expires_days)

    async with get_conn(pg_url) as conn:
        created = await create_user_token(
            conn,
            user_id=user_id,
            name=name,
            scopes=parsed_scopes,
            allowed_chat_ids=parsed_chat_ids,
            expires_at=expires_at,
        )

    rec = created.record
    print(f"Token created (id={rec.id}, user_id={rec.user_id}, scopes={','.join(rec.scopes)}).")
    print("Store this token now; it will not be shown again:")
    print(created.token)


@token_group.command("list", help="List personal API tokens for a user")
async def list_tokens_cmd(
    pg_url=Derived(get_pg_url),
    user_id: int = Option(..., "--user-id", help="Owner user ID"),
    include_revoked: bool = Option(False, "--include-revoked", help="Include revoked tokens"),
):
    """List personal API token metadata for a user."""
    async with get_conn(pg_url) as conn:
        records = await list_user_tokens(conn, user_id=user_id, include_revoked=include_revoked)

    if not records:
        print(f"No tokens found for user {user_id}.")
        return
    now = dt.datetime.now(dt.UTC)
    for rec in records:
        if rec.revoked_at:
            status = "revoked"
        elif rec.expires_at is not None and rec.expires_at <= now:
            status = "expired"
        else:
            status = "active"
        chats = ",".join(str(c) for c in rec.allowed_chat_ids) if rec.allowed_chat_ids else "*"
        exp = rec.expires_at.isoformat() if rec.expires_at else "never"
        last = rec.last_used_at.isoformat() if rec.last_used_at else "never"
        print(
            f"id={rec.id} status={status} prefix={rec.token_prefix} name={rec.name!r} "
            f"scopes={','.join(rec.scopes)} chats={chats} expires={exp} last_used={last}"
        )


@token_group.command("revoke", help="Revoke a personal API token")
async def revoke_token_cmd(
    pg_url=Derived(get_pg_url),
    token_id: int = Option(..., "--token-id", help="Token ID to revoke"),
    user_id: int | None = Option(None, "--user-id", help="Optional owner user ID guard"),
):
    """Revoke an active personal API token by ID."""
    async with get_conn(pg_url) as conn:
        revoked = await revoke_user_token(conn, token_id=token_id, user_id=user_id)
    if not revoked:
        print(f"Token {token_id} was not found or is already revoked.")
        return
    print(f"Token {token_id} revoked.")
