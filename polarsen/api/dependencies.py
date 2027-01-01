from collections.abc import Callable, Coroutine
import hmac
import json
from contextlib import asynccontextmanager

import asyncpg
import niquests
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from polarsen import env
from polarsen.db.chat import check_access_to_chat
from polarsen.db.tokens import AuthenticatedToken, TokenScope, UserToken
from polarsen.logs import logs
from polarsen.pg import SERVER_SETTINGS
from polarsen.s3_utils import get_s3_client as _get_s3_client

__all__ = (
    "acquire_conn",
    "check_token_chat_access",
    "connect_pg",
    "get_client",
    "get_conn",
    "get_s3_client",
    "init_connection",
    "require_internal_api_token",
    "require_scope",
    "require_user_token",
)


async def init_connection(conn: asyncpg.Connection):
    """
    Initialize the PostgreSQL connection with custom type codecs.
    """
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("vector", encoder=json.dumps, decoder=json.loads, schema="public")


PG_POOL: asyncpg.Pool | None = None


@asynccontextmanager
async def connect_pg(pg_url: str, timeout: int = 15):
    """
    Context manager to connect to the PostgreSQL database.

    Args:
        pg_url (str): The PostgreSQL connection URL.
        timeout (int): Connection timeout in seconds.

    Yields:
        asyncpg.Connection: An active database connection.
    """
    global PG_POOL
    previous_pool = PG_POOL
    pool = await asyncpg.create_pool(pg_url, timeout=timeout, init=init_connection, server_settings=SERVER_SETTINGS)
    PG_POOL = pool
    try:
        yield pool
    finally:
        PG_POOL = previous_pool
        await pool.close()


@asynccontextmanager
async def acquire_conn():
    """Acquire a pooled PostgreSQL connection for a short scoped block."""
    if PG_POOL is None:
        raise RuntimeError("Database connection pool is not initialized. Use connect_pg context manager first.")
    async with PG_POOL.acquire() as conn:
        yield conn


async def get_conn():
    """Get a connection from the PostgreSQL connection pool for the lifetime of a request."""
    async with acquire_conn() as conn:
        yield conn


async def get_client():
    async with niquests.AsyncSession() as session:
        yield session


def get_s3_client():
    with _get_s3_client() as s3_client:
        yield s3_client


_bearer = HTTPBearer(auto_error=False)


async def require_internal_api_token(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
    """Reject requests without the shared bearer token."""
    try:
        expected_token = env.get_internal_api_token()
    except RuntimeError as exc:
        logs.error("INTERNAL_API_TOKEN is not configured; rejecting internal API request")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal API token is not configured",
        ) from exc

    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), expected_token.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid internal API token",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def require_user_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> AuthenticatedToken:
    """Authenticate a user-scoped Bearer personal API token (pls_...)."""
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing personal API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    async with acquire_conn() as conn:
        auth = await UserToken.verify(conn, credentials.credentials)
    if auth is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or revoked personal API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return auth


def require_scope(scope: TokenScope) -> Callable[..., Coroutine[object, object, AuthenticatedToken]]:
    """Return a FastAPI dependency enforcing that the caller's PAT grants scope."""

    async def _dependency(auth: AuthenticatedToken = Depends(require_user_token)) -> AuthenticatedToken:
        if not auth.has_scope(scope):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Token missing required scope {scope!r}",
            )
        return auth

    return _dependency


async def check_token_chat_access(conn: asyncpg.Connection, auth: AuthenticatedToken, chat_id: int) -> bool:
    """Return whether auth's chat allowlist and archive ownership both permit access to chat_id."""
    if not auth.allows_chat(chat_id):
        return False
    return await check_access_to_chat(conn, chat_id=chat_id, user_id=auth.user_id)
