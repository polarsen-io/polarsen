import os
import time

import asyncpg
from piou import CommandGroup, Derived, Option, Password
from tracktolib.pg import insert_many
from tracktolib.utils import exec_cmd

from polarsen.db.crypto import get_fernet, rotate_api_keys
from polarsen.env import SQL_DIR, get_pg_password
from polarsen.logs import logs
from polarsen.pg import get_conn
from polarsen.utils import PgDatabase, PgHost, PgPassword, PgPort, PgUser, get_pg_url
from .utils import set_pg_env

db_group = CommandGroup("db", help="Database commands")

CHAT_TYPES = [
    {"id": 0, "name": "Telegram", "internal_code": "telegram"},
]


@db_group.command("setup", help="Generate embeddings for messages in discussions")
async def _setup_db(
    pg_host: str = PgHost,
    pg_port: int = PgPort,
    pg_user: str = PgUser,
    pg_password: Password | None = PgPassword,
    pg_database: str = PgDatabase,
    no_data: bool = Option(False, "--no-data", help="Do not insert initial data"),
):
    os.environ["SHELL"] = "/bin/sh"

    pg_password = pg_password or Password(get_pg_password())

    _pg_url_no_db = f"postgresql://{pg_user}:{pg_password}@{pg_host}:{pg_port}"

    start = time.time()

    # Create database if not exists
    async with get_conn(f"{_pg_url_no_db}/postgres", no_init=True) as conn:
        db_exists = await conn.fetchval("SELECT exists(select 1 FROM pg_database WHERE datname = $1)", pg_database)
    if not db_exists:
        logs.debug(f"Database {pg_database!r} does not exist, creating...")
        with set_pg_env(f"{_pg_url_no_db}/postgres"):
            logs.debug(f"Creating database {pg_database!r}...")
            exec_cmd(["createdb", pg_database])

    # Create extensions and tables

    async with get_conn(f"{_pg_url_no_db}/{pg_database}", no_init=True) as conn:
        for file in sorted(SQL_DIR.glob("*.sql")):
            logs.debug(f"Executing {file}...")
            sql = file.read_text()
            file_start = time.time()
            await conn.execute(sql)
            file_duration = time.time() - file_start
            if file_duration > 2:
                logs.warning(f"File {file.name} took longer than expected ({file_duration:.2f}s > 2s)")

        if not no_data:
            await insert_many(conn, "general.chat_types", CHAT_TYPES, on_conflict="ON CONFLICT DO NOTHING")

    duration = time.time() - start
    logs.info(f"Database setup completed, took {duration:.2f}s")


async def rotate_user_api_keys(conn: asyncpg.Connection) -> int:
    """Encrypt legacy plaintext keys and rotate Fernet tokens to the primary KMS key."""
    get_fernet()
    rows = await conn.fetch(
        "SELECT id, api_keys FROM general.users WHERE api_keys IS NOT NULL AND api_keys <> '{}'::jsonb FOR UPDATE"
    )
    for row in rows:
        rotated = rotate_api_keys(row["api_keys"])
        await conn.execute("UPDATE general.users SET api_keys = $1 WHERE id = $2", rotated, row["id"])
    return len(rows)


@db_group.command("rotate-keys", help="Encrypt plaintext user API keys and rotate tokens to the primary KMS key")
async def _rotate_keys(pg_url=Derived(get_pg_url)):
    get_fernet()
    async with get_conn(pg_url) as conn:
        async with conn.transaction():
            count = await rotate_user_api_keys(conn)
    logs.info(f"Rotated API keys for {count} users")
