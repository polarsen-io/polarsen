import asyncio
import os
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from unittest import mock

import pytest
from piou import Password

from polarsen.cli.db import _setup_db


@asynccontextmanager
async def _fake_get_conn(*_args, **_kwargs):
    conn = mock.AsyncMock()
    conn.fetchval.return_value = False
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
