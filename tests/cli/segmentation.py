import unittest.mock
from contextlib import nullcontext

import psycopg
import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen.db.crypto import ENC_PREFIX, encrypt_api_keys
from tests.conftest import PG_URL
from tests.data.db import gen_chat, gen_user


def _insert_chats(engine: psycopg.Connection, chat_meta: dict | None = None):
    users = [gen_user(api_keys={"gemini": "   "}), gen_user(api_keys=encrypt_api_keys({"gemini": "1234"}))]
    chats = [gen_chat(created_by=u["id"], meta=chat_meta) for u in users]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", users)
        insert_many(cur, "general.chats", chats)
    engine.commit()


@pytest.mark.parametrize(
    "seed,chat_meta,only_with_keys,error,expected_calls,expected_statuses",
    [
        pytest.param(False, None, True, None, 0, [], id="no-data"),
        pytest.param(True, None, True, None, 1, [None, "done"], id="only-with-keys"),
        pytest.param(True, None, False, None, 2, ["done", "done"], id="all-chats"),
        pytest.param(
            True, {"status": "processing"}, False, None, 0, ["processing", "processing"], id="processing-ignored"
        ),
        pytest.param(True, None, False, RuntimeError("boom"), 1, ["error", None], id="error-recorded"),
    ],
)
def test_segmentation_listener(
    loop, engine, monkeypatch, seed, chat_meta, only_with_keys, error, expected_calls, expected_statuses
):
    if seed:
        _insert_chats(engine, chat_meta=chat_meta)

    mock_fn = unittest.mock.AsyncMock(side_effect=error)
    monkeypatch.setattr("polarsen.cli.listener.v2.run_group_messages", mock_fn)
    from polarsen.cli.listener import process_chat_groups_worker
    from polarsen.pg import get_pool

    async def _run():
        async with get_pool(PG_URL) as pool:
            await process_chat_groups_worker(
                pool=pool,
                worker_id=0,
                params={"model_name": "gemini"},
                sleep_no_data=0,
                run_forever=False,
                only_with_keys=only_with_keys,
            )

    with nullcontext() if error is None else pytest.raises(RuntimeError, match="boom"):
        loop.run_until_complete(_run())

    assert mock_fn.await_count == expected_calls
    if only_with_keys and expected_calls == 1:
        assert mock_fn.await_args is not None
        assert mock_fn.await_args.kwargs["api_key"] == "1234"
    elif not only_with_keys and expected_calls == 2:
        assert [c.kwargs["api_key"] for c in mock_fn.await_args_list] == [None, "1234"]
    chats = fetch_all(engine, "SELECT meta FROM general.chats ORDER BY id")
    assert [c["meta"]["status"] if c["meta"] else None for c in chats] == expected_statuses


def test_segmentation_listener_isolates_bad_token_and_redacts_key(loop, engine, monkeypatch):
    """Undecryptable keys fail only their chat and error messages never persist the decrypted key."""
    users = [
        gen_user(api_keys={"gemini": f"{ENC_PREFIX}corrupted-token"}),
        gen_user(api_keys=encrypt_api_keys({"gemini": "sk-secret-value"})),
    ]
    chats = [gen_chat(created_by=u["id"]) for u in users]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", users)
        insert_many(cur, "general.chats", chats)
    engine.commit()

    async def _fail_with_secret(**kwargs):
        raise RuntimeError(f"Illegal header value {kwargs['api_key']!r}")

    monkeypatch.setattr("polarsen.cli.listener.v2.run_group_messages", _fail_with_secret)
    from polarsen.cli.listener import process_chat_groups_worker
    from polarsen.pg import get_pool

    async def _run():
        async with get_pool(PG_URL) as pool:
            # First chat fails decryption -> marked error; second chat gets processed on next pass and redacts key.
            with pytest.raises(Exception):
                await process_chat_groups_worker(
                    pool=pool, worker_id=0, params={"model_name": "gemini"}, sleep_no_data=0, run_forever=False
                )
            with pytest.raises(RuntimeError):
                await process_chat_groups_worker(
                    pool=pool, worker_id=0, params={"model_name": "gemini"}, sleep_no_data=0, run_forever=False
                )

    loop.run_until_complete(_run())

    rows = fetch_all(engine, "SELECT meta FROM general.chats ORDER BY id")
    assert [r["meta"]["status"] for r in rows] == ["error", "error"]
    assert rows[0]["meta"]["error_message"] == "InvalidToken"
    assert "sk-secret-value" not in rows[1]["meta"]["error_message"]
    assert "[REDACTED]" in rows[1]["meta"]["error_message"]


@pytest.mark.parametrize(
    "max_retries,base_delay,side_effect,passes,expected_calls,expected_status,expected_attempts",
    [
        pytest.param(2, 0, RuntimeError("boom"), [True, True, False, False], 2, "failed", 2, id="stops-after-budget"),
        pytest.param(5, 3600, RuntimeError("boom"), [True, False], 1, "error", 1, id="waits-for-backoff"),
        pytest.param(5, 0, [RuntimeError("boom"), None], [True, False], 2, "done", None, id="succeeds-on-retry"),
    ],
)
def test_segmentation_retry_policy(
    loop,
    engine,
    monkeypatch,
    max_retries,
    base_delay,
    side_effect,
    passes,
    expected_calls,
    expected_status,
    expected_attempts,
):
    user = gen_user(api_keys=encrypt_api_keys({"gemini": "1234"}))
    chat = gen_chat(created_by=user["id"])
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat])
    engine.commit()

    mock_fn = unittest.mock.AsyncMock(side_effect=side_effect)
    monkeypatch.setattr("polarsen.cli.listener.v2.run_group_messages", mock_fn)
    monkeypatch.setattr("polarsen.cli.listener.env.MAX_INGESTION_RETRIES", max_retries)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_BASE_DELAY", base_delay)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_MAX_DELAY", base_delay)

    from polarsen.cli.listener import process_chat_groups_worker
    from polarsen.pg import get_pool

    async def _run_once():
        async with get_pool(PG_URL) as pool:
            await process_chat_groups_worker(
                pool=pool,
                worker_id=0,
                params={"model_name": "gemini"},
                sleep_no_data=0,
                run_forever=False,
                only_with_keys=False,
            )

    for expect_error in passes:
        with pytest.raises(RuntimeError) if expect_error else nullcontext():
            loop.run_until_complete(_run_once())

    chats = fetch_all(engine, "SELECT meta FROM general.chats ORDER BY id")
    assert mock_fn.await_count == expected_calls
    assert chats[0]["meta"]["status"] == expected_status
    assert chats[0]["meta"].get("attempts") == expected_attempts
