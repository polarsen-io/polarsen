import datetime as dt

import pytest

from polarsen.api.dependencies import connect_pg
from polarsen.pg import get_conn, get_pool
from tests.conftest import PG_URL


@pytest.mark.parametrize(
    "connect",
    [
        pytest.param(get_conn, id="command"),
        pytest.param(get_pool, id="worker"),
        pytest.param(connect_pg, id="api"),
    ],
)
def test_days_are_split_in_utc(loop, connect):
    """A database set to another timezone does not move a late message to the next day."""

    async def _run() -> dt.date:
        async with connect(f"{PG_URL}?timezone=Europe/Paris") as pg:
            return await pg.fetchval("SELECT timestamptz '2026-01-01 23:42Z'::date")

    assert loop.run_until_complete(_run()) == dt.date(2026, 1, 1)
