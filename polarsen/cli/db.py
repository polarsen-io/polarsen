import os
import time
from dataclasses import dataclass

import asyncpg
from padmy.migration import migrate_down, migrate_setup, migrate_up, verify_migration_files
from piou import CommandGroup, Derived, Option, Password
from tracktolib.pg import insert_many
from tracktolib.utils import exec_cmd

from polarsen.ai.conversations import v2
from polarsen.db.chat import DbChat
from polarsen.db.crypto import get_fernet, rotate_api_keys
from polarsen.env import MIGRATIONS_DIR, SQL_DIR, get_pg_password
from polarsen.logs import logs
from polarsen.pg import get_conn
from polarsen.utils import PgDatabase, PgHost, PgPassword, PgPort, PgUser, get_pg_url
from .utils import set_pg_env

db_group = CommandGroup("db", help="Database commands")

# Keep in sync with polarsen.sources.CHAT_TYPE_IDS; new rows also need a migration, production only runs migrate-up
CHAT_TYPES = [
    {"id": 0, "name": "Telegram", "internal_code": "telegram"},
    {"id": 1, "name": "Slack", "internal_code": "slack"},
    {"id": 2, "name": "WhatsApp", "internal_code": "whatsapp"},
]


@db_group.command("setup", help="Bootstrap a fresh database and apply pending padmy migrations")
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

    # Apply root sql/*.sql atomically on a fresh database, then apply pending padmy migrations
    async with get_conn(f"{_pg_url_no_db}/{pg_database}", no_init=True) as conn:
        already_bootstrapped = await conn.fetchval("SELECT to_regclass('general.users') IS NOT NULL")
        if not already_bootstrapped:
            async with conn.transaction():
                for file in sorted(SQL_DIR.glob("*.sql")):
                    logs.debug(f"Executing {file}...")
                    sql = file.read_text()
                    file_start = time.time()
                    await conn.execute(sql)
                    file_duration = time.time() - file_start
                    if file_duration > 2:
                        logs.warning(f"File {file.name} took longer than expected ({file_duration:.2f}s > 2s)")

        if MIGRATIONS_DIR.exists() and any(MIGRATIONS_DIR.glob("*-up.sql")):
            await migrate_setup(conn)
            await migrate_up(conn, MIGRATIONS_DIR)

        if not no_data:
            await insert_many(conn, "general.chat_types", CHAT_TYPES, on_conflict="ON CONFLICT DO NOTHING")

    duration = time.time() - start
    logs.info(f"Database setup completed, took {duration:.2f}s")


@db_group.command("migrate-up", help="Apply pending padmy SQL migrations")
async def _migrate_up(
    pg_url=Derived(get_pg_url),
    nb_migrations: int = Option(-1, "-n", "--nb-migrations", help="Number of migrations to apply (-1 for all)"),
    lock_timeout: str | None = Option(None, "--lock-timeout", help="Optional lock_timeout (e.g. 5s)"),
    statement_timeout: str | None = Option(None, "--statement-timeout", help="Optional statement_timeout"),
):
    """Ensure the padmy migration table exists and apply pending up migrations."""
    if nb_migrations == 0 or nb_migrations < -1:
        raise ValueError("--nb-migrations must be -1 or a positive integer")
    async with get_conn(pg_url, no_init=True) as conn:
        if not await conn.fetchval("SELECT to_regclass('general.users') IS NOT NULL"):
            raise RuntimeError("Database is not bootstrapped; run `polarsen db setup` before `migrate-up`.")
        await migrate_setup(conn)
        await migrate_up(
            conn,
            MIGRATIONS_DIR,
            nb_migrations=nb_migrations,
            lock_timeout=lock_timeout,
            statement_timeout=statement_timeout,
        )


@db_group.command("migrate-down", help="Rollback applied padmy SQL migrations")
async def _migrate_down(
    pg_url=Derived(get_pg_url),
    nb_rollbacks: int | None = Option(None, "-n", "--nb-rollbacks", help="Number of migrations to roll back"),
    migration_id: str | None = Option(None, "-m", "--migration-id", help="Target migration ID to roll back to"),
    all_migrations: bool = Option(False, "--all", help="Roll back every applied migration (destructive)"),
    lock_timeout: str | None = Option(None, "--lock-timeout", help="Optional lock_timeout (e.g. 5s)"),
    statement_timeout: str | None = Option(None, "--statement-timeout", help="Optional statement_timeout"),
):
    """Roll back applied migrations in sql/migrations/."""
    selected = sum((nb_rollbacks is not None, migration_id is not None, all_migrations))
    if selected != 1:
        raise ValueError("Specify exactly one of --nb-rollbacks, --migration-id, or --all")
    if nb_rollbacks is not None and nb_rollbacks <= 0:
        raise ValueError("--nb-rollbacks must be a positive integer")
    if migration_id is not None and not migration_id.strip():
        raise ValueError("--migration-id must not be empty")

    async with get_conn(pg_url, no_init=True) as conn:
        await migrate_down(
            conn,
            MIGRATIONS_DIR,
            nb_migrations=None if all_migrations else nb_rollbacks,
            migration_id=migration_id.strip() if migration_id is not None else None,
            lock_timeout=lock_timeout,
            statement_timeout=statement_timeout,
        )


@db_group.command("verify-migrations", help="Verify padmy migration file ordering and headers")
def _verify_migrations():
    """Verify migration chain headers in sql/migrations/ without touching a database."""
    verify_migration_files(MIGRATIONS_DIR)
    logs.info("Migration files verified successfully")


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


@dataclass
class RequeueReport:
    failed: list[int]
    quarantined: list[int]
    requeued: list[int]
    without_key: list[int]


async def requeue_failed_chats(conn: asyncpg.Connection, *, apply: bool, chat_id: int | None = None) -> RequeueReport:
    """Report failed chats and requeue them if `apply`; otherwise `requeued` lists the candidates."""
    rows = await DbChat.get_failed(conn, tuple(v2.SEGMENTATION_MODELS), chat_id=chat_id)
    requeued = [r["id"] for r in rows if not r["quarantined"]]
    if apply:
        requeued = await DbChat.retry_failed(conn, chat_ids=requeued, only_failed=True)
    return RequeueReport(
        failed=[r["id"] for r in rows],
        quarantined=[r["id"] for r in rows if r["quarantined"]],
        requeued=requeued,
        without_key=[r["id"] for r in rows if r["id"] in requeued and not r["has_key"]],
    )


def _fmt_ids(label: str, ids: list[int]) -> str:
    return f"{label}: {len(ids)}" + (f" (chat ids: {', '.join(map(str, ids))})" if ids else "")


@db_group.command("requeue-failed", help="Report failed chats; with --apply, requeue them for indexing")
async def _requeue_failed(
    pg_url=Derived(get_pg_url),
    apply: bool = Option(False, "--apply", help="Requeue the chats (default: report only)"),
    chat_id: int | None = Option(None, "--chat-id", help="Limit to one chat"),
):
    async with get_conn(pg_url) as conn:
        async with conn.transaction(readonly=not apply):
            report = await requeue_failed_chats(conn, apply=apply, chat_id=chat_id)
    # print: the default log level hides info messages
    print(_fmt_ids("Failed chats", report.failed))
    print(_fmt_ids("Quarantined, left alone", report.quarantined))
    print(_fmt_ids("Requeued" if apply else "Would requeue", report.requeued))
    print(_fmt_ids("Of those, waiting for their owner to save an AI key", report.without_key))
    print("A worker started with a fixed model only takes chats whose owner has a key for that provider.")
    if not apply:
        print("Nothing changed, pass --apply to requeue.")
