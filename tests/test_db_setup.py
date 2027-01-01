import asyncio
import os
import uuid
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from unittest import mock

import pytest
from piou import Password

from polarsen.cli.db import _migrate_down, _migrate_up, _setup_db


@asynccontextmanager
async def _fake_tx():
    yield


@asynccontextmanager
async def _fake_get_conn(*_args, **_kwargs):
    conn = mock.AsyncMock()
    conn.fetchval.return_value = False
    conn.transaction = mock.MagicMock(side_effect=_fake_tx)
    yield conn


@pytest.mark.parametrize(
    "database_name",
    [
        pytest.param("polarsen_test", id="normal-name"),
        pytest.param("x; touch {marker}", id="shell-metacharacters"),
    ],
)
def test_createdb_receives_database_name_as_argv(tmp_path: Path, database_name: str):
    """Regression #20: createdb must receive pg_database as argv without shell interpretation."""
    args_path = tmp_path / "createdb-args.txt"
    marker_path = tmp_path / "injected"
    db_name = database_name.format(marker=marker_path)

    createdb = tmp_path / "createdb"
    createdb.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CREATEDB_ARGS_FILE"\n')
    createdb.chmod(0o755)

    with (
        mock.patch.dict(os.environ, {"PATH": f"{tmp_path}:{os.environ['PATH']}", "CREATEDB_ARGS_FILE": str(args_path)}),
        mock.patch("polarsen.cli.db.get_conn", _fake_get_conn),
        mock.patch("polarsen.cli.db.set_pg_env", return_value=nullcontext()),
        mock.patch("polarsen.cli.db.SQL_DIR", tmp_path),
        mock.patch("polarsen.cli.db.MIGRATIONS_DIR", tmp_path / "migrations"),
    ):
        asyncio.run(
            _setup_db(
                pg_host="localhost",
                pg_port=5432,
                pg_user="postgres",
                pg_password=Password("password"),
                pg_database=db_name,
                no_data=True,
            )
        )

    assert not marker_path.exists()
    assert args_path.read_text().splitlines() == [db_name]


def test_padmy_migration_files_are_valid():
    """Ensure every migration in sql/migrations has valid padmy chain headers and up/down pairs."""
    from padmy.migration import verify_migration_files
    from polarsen.env import MIGRATIONS_DIR

    assert verify_migration_files(MIGRATIONS_DIR) == []


@pytest.mark.parametrize(
    "already_bootstrapped,expect_sql_run",
    [
        pytest.param(False, True, id="fresh-runs-baseline-in-tx"),
        pytest.param(True, False, id="bootstrapped-skips-baseline"),
    ],
)
def test_setup_db_bootstraps_atomically(tmp_path: Path, already_bootstrapped: bool, expect_sql_run: bool):
    """setup applies root sql/*.sql inside a single transaction on fresh DBs and skips them afterwards."""
    (tmp_path / "00-db.sql").write_text("SELECT 1;")
    executed: list[str] = []
    tx_entered = False
    call_idx = 0

    @asynccontextmanager
    async def _track_tx():
        nonlocal tx_entered
        tx_entered = True
        yield

    @asynccontextmanager
    async def _conn_ctx(*_args, **_kwargs):
        nonlocal call_idx
        conn = mock.AsyncMock()
        conn.fetchval.return_value = True if call_idx == 0 else already_bootstrapped
        conn.transaction = mock.MagicMock(side_effect=_track_tx)
        call_idx += 1
        conn.execute.side_effect = lambda sql: executed.append(sql)
        yield conn

    with (
        mock.patch("polarsen.cli.db.get_conn", _conn_ctx),
        mock.patch("polarsen.cli.db.SQL_DIR", tmp_path),
        mock.patch("polarsen.cli.db.MIGRATIONS_DIR", tmp_path / "migrations"),
    ):
        asyncio.run(
            _setup_db(
                pg_host="localhost",
                pg_port=5432,
                pg_user="postgres",
                pg_password=Password("password"),
                pg_database="polarsen_test",
                no_data=True,
            )
        )

    assert bool(executed) is expect_sql_run
    assert tx_entered is expect_sql_run


@pytest.mark.parametrize(
    "nb_rollbacks,migration_id,all_migrations,expected_exc,expected_call",
    [
        pytest.param(None, None, False, pytest.raises(ValueError), None, id="missing-target"),
        pytest.param(0, None, False, pytest.raises(ValueError), None, id="zero-rollbacks"),
        pytest.param(-1, None, False, pytest.raises(ValueError), None, id="negative-rollbacks"),
        pytest.param(None, "   ", False, pytest.raises(ValueError), None, id="blank-migration-id"),
        pytest.param(1, "13a96ea6", False, pytest.raises(ValueError), None, id="conflicting-n-and-id"),
        pytest.param(1, None, True, pytest.raises(ValueError), None, id="conflicting-n-and-all"),
        pytest.param(1, None, False, nullcontext(), (1, None), id="positive-count"),
        pytest.param(None, "13a96ea6", False, nullcontext(), (None, "13a96ea6"), id="target-hash-id"),
        pytest.param(None, None, True, nullcontext(), (None, None), id="explicit-all"),
    ],
)
def test_migrate_down_requires_explicit_target(
    nb_rollbacks: int | None,
    migration_id: str | None,
    all_migrations: bool,
    expected_exc,
    expected_call: tuple[int | None, str | None] | None,
):
    """migrate-down must reject implicit/zero rollbacks so padmy never drops all tables by accident."""
    migrate_down_mock = mock.AsyncMock()
    with (
        mock.patch("polarsen.cli.db.get_conn", _fake_get_conn),
        mock.patch("polarsen.cli.db.migrate_down", migrate_down_mock),
        expected_exc,
    ):
        asyncio.run(
            _migrate_down(
                pg_url="postgresql://postgres:password@localhost:5432/polarsen_test",
                nb_rollbacks=nb_rollbacks,
                migration_id=migration_id,
                all_migrations=all_migrations,
                lock_timeout=None,
                statement_timeout=None,
            )
        )

    if expected_call is None:
        migrate_down_mock.assert_not_called()
    else:
        migrate_down_mock.assert_awaited_once()
        kwargs = migrate_down_mock.call_args.kwargs
        assert (kwargs["nb_migrations"], kwargs["migration_id"]) == expected_call


@pytest.mark.parametrize(
    "nb_migrations,baseline_ready,expected_exc",
    [
        pytest.param(0, True, pytest.raises(ValueError), id="zero"),
        pytest.param(-2, True, pytest.raises(ValueError), id="below-minus-one"),
        pytest.param(-1, False, pytest.raises(RuntimeError), id="incomplete-baseline-blocked"),
        pytest.param(-1, True, nullcontext(), id="complete-baseline"),
        pytest.param(2, True, nullcontext(), id="positive-count"),
    ],
)
def test_migrate_up_validates_count_and_baseline(nb_migrations: int, baseline_ready: bool, expected_exc):
    """migrate-up validates count and refuses to create public.migration before baseline completes."""
    migrate_setup_mock = mock.AsyncMock()

    @asynccontextmanager
    async def _conn_ctx(*_args, **_kwargs):
        conn = mock.AsyncMock()
        conn.fetchval.return_value = baseline_ready
        yield conn

    with (
        mock.patch("polarsen.cli.db.get_conn", _conn_ctx),
        mock.patch("polarsen.cli.db.migrate_setup", migrate_setup_mock),
        mock.patch("polarsen.cli.db.migrate_up", mock.AsyncMock()),
        expected_exc,
    ):
        asyncio.run(
            _migrate_up(
                pg_url="postgresql://postgres:password@localhost:5432/polarsen_test",
                nb_migrations=nb_migrations,
                lock_timeout=None,
                statement_timeout=None,
            )
        )

    if isinstance(expected_exc, nullcontext):
        migrate_setup_mock.assert_awaited_once()
    else:
        migrate_setup_mock.assert_not_called()


def test_several_chats_migration_round_trip_keeps_processed_uploads(engine, loop):
    """Rolling the several-chats-per-upload migration back and forward keeps processed uploads valid and linked."""
    from padmy.migration import migrate_down, migrate_up
    from tracktolib.pg_sync import fetch_all, insert_many

    from polarsen.env import MIGRATIONS_DIR
    from polarsen.pg import get_conn
    from tests.conftest import PG_URL
    from tests.data.db import DEFAULT_DATETIME, gen_chat, gen_chat_upload, gen_user
    from tests.utils import clean_pg_fn

    clean_pg_fn(engine)
    user = gen_user()
    chats = sorted((gen_chat(created_by=user["id"]), gen_chat(created_by=user["id"])), key=lambda c: c["id"])
    single = gen_chat_upload(user_id=user["id"], chat_id=chats[0]["id"], processed_at=DEFAULT_DATETIME)
    several = {
        **gen_chat_upload(user_id=user["id"], processed_at=DEFAULT_DATETIME, chat_type_id=1),
        # More than an index entry can hold unhashed
        "chat_codes": [uuid.uuid4().hex for _ in range(200)],
    }
    pending = gen_chat_upload(user_id=user["id"])
    chosen = {**gen_chat_upload(user_id=user["id"], chat_type_id=1), "chat_codes": ["C1"]}
    links = [{"upload_id": several["id"], "chat_id": chat["id"]} for chat in chats]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", chats)
        insert_many(cur, "general.chat_uploads", [single, pending])
        insert_many(cur, "general.chat_uploads", [several, chosen])
        insert_many(cur, "general.chat_upload_chats", [{"upload_id": single["id"], "chat_id": chats[0]["id"]}, *links])
    engine.commit()

    async def _migrate(direction: str) -> None:
        async with get_conn(PG_URL, no_init=True) as conn:
            if direction == "down":
                newer = [f for f in MIGRATIONS_DIR.glob("*-up.sql") if f.name >= "1798821442-57c8ad5b-up.sql"]
                await migrate_down(conn, MIGRATIONS_DIR, nb_migrations=len(newer))
            else:
                await migrate_up(conn, MIGRATIONS_DIR)

    def _uploads() -> dict[int, int | None]:
        rows = fetch_all(engine, "SELECT id, chat_id FROM general.chat_uploads")
        engine.commit()
        return {r["id"]: r["chat_id"] for r in rows}

    try:
        loop.run_until_complete(_migrate("down"))
        # The previous schema wants a chat on every processed upload, and keeps chat types still in use
        assert _uploads() == {
            single["id"]: chats[0]["id"],
            several["id"]: chats[0]["id"],
            pending["id"]: None,
            chosen["id"]: None,
        }
        # Its choice is lost, so it must not be imported whole
        superseded = fetch_all(engine, "SELECT id FROM general.chat_uploads WHERE superseded")
        assert [u["id"] for u in superseded] == [chosen["id"]]
        types = fetch_all(engine, "SELECT internal_code FROM general.chat_types ORDER BY id")
        assert [t["internal_code"] for t in types] == ["telegram", "slack"]
        engine.commit()
    finally:
        loop.run_until_complete(_migrate("up"))

    links_db = fetch_all(engine, "SELECT upload_id, chat_id FROM general.chat_upload_chats")
    assert {(r["upload_id"], r["chat_id"]) for r in links_db} == {
        (single["id"], chats[0]["id"]),
        (several["id"], chats[0]["id"]),
    }
    types = fetch_all(engine, "SELECT internal_code FROM general.chat_types ORDER BY id")
    assert [t["internal_code"] for t in types] == ["telegram", "slack", "whatsapp"]
    engine.commit()
    clean_pg_fn(engine)
