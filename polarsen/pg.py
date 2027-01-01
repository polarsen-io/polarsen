import json
from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator

import asyncpg

__all__ = ("SERVER_SETTINGS", "get_conn", "get_pool")

# Days are split in UTC, whatever the server's default
SERVER_SETTINGS = {"timezone": "UTC"}


async def init_connection(conn: asyncpg.Connection):
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("vector", encoder=json.dumps, decoder=json.loads, schema="public")


@asynccontextmanager
async def get_conn(pg_url: str, *, timeout: int = 5, no_init: bool = False) -> AsyncGenerator[asyncpg.Connection]:
    conn = await asyncpg.connect(pg_url, timeout=timeout, server_settings=SERVER_SETTINGS)
    if not no_init:
        await init_connection(conn)
    try:
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def get_pool(pg_url: str) -> AsyncGenerator[asyncpg.pool.Pool]:
    async with asyncpg.create_pool(pg_url, init=init_connection, server_settings=SERVER_SETTINGS) as pool:
        yield pool
