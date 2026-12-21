import datetime as dt
import unittest.mock
from contextlib import nullcontext

import psycopg
import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from tests.conftest import PG_URL
from tests.data.db import (
    DEFAULT_DATETIME,
    gen_chat,
    gen_chat_message,
    gen_chat_user,
    gen_message_group,
    gen_message_group_chat,
    gen_message_group_method,
    gen_user,
    load_chat_types,
)


def _insert_message_groups(engine: psycopg.Connection, group_meta: dict | None = None, nb_users: int = 2):
    users = sorted((gen_user() for _ in range(nb_users)), key=lambda u: u["id"])
    chats = [gen_chat(created_by=u["id"]) for u in users]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", users)
        insert_many(cur, "general.chats", chats)
    engine.commit()

    tg_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    chat_users = [gen_chat_user(chat_id=c["id"], chat_source_id=tg_id) for c in chats]
    method = gen_message_group_method(name="Test Method", internal_code="test_method")
    groups = [
        gen_message_group(
            chat_id=c["id"], group_method_id=method["id"], summary=f"s{i}", title=f"t{i}", meta=group_meta
        )
        for i, c in enumerate(chats)
    ]
    messages = [
        gen_chat_message(
            chat_user_id=cu["id"], chat_id=c["id"], message=f"m{i}", sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=i)
        )
        for i, (c, cu) in enumerate(zip(chats, chat_users))
    ]
    links = [
        gen_message_group_chat(group_id=g["id"], chat_id=c["id"], msg_id=m["id"])
        for g, c, m in zip(groups, chats, messages)
    ]

    with engine.cursor() as cur:
        insert_many(cur, "general.chat_users", chat_users)
        insert_many(cur, "ai.message_group_methods", [method])
        insert_many(cur, "ai.message_groups", groups)
        insert_many(cur, "general.chat_messages", messages)
        insert_many(cur, "ai.message_group_chats", links)
    engine.commit()


@pytest.mark.parametrize(
    "seed,group_meta,error,expected_calls,expected_statuses",
    [
        pytest.param(False, None, None, 0, [], id="no-data"),
        pytest.param(True, None, None, 1, ["done", "done"], id="with-data"),
        pytest.param(
            True, {"embeddings_status": "processing"}, None, 0, ["processing", "processing"], id="processing-ignored"
        ),
        pytest.param(True, None, RuntimeError("Test error"), 1, ["error", "error"], id="error-recorded"),
    ],
)
def test_embeddings_listener(loop, engine, monkeypatch, seed, group_meta, error, expected_calls, expected_statuses):
    if seed:
        _insert_message_groups(engine, group_meta=group_meta)

    mock_fn = unittest.mock.AsyncMock(side_effect=error)
    monkeypatch.setattr("polarsen.cli.listener.gen_groups_embeddings", mock_fn)
    from polarsen.cli.listener import process_embeddings_worker
    from polarsen.pg import get_pool

    async def _run():
        async with get_pool(PG_URL) as pool:
            await process_embeddings_worker(
                pool=pool,
                worker_id=0,
                sleep_no_data=0,
                run_forever=False,
                embedding_model="mistral-embed",
            )

    with nullcontext() if error is None else pytest.raises(RuntimeError, match="Test error"):
        loop.run_until_complete(_run())

    assert mock_fn.await_count == expected_calls
    groups = fetch_all(engine, "SELECT meta FROM ai.message_groups ORDER BY id")
    assert [g["meta"]["embeddings_status"] if g["meta"] else None for g in groups] == expected_statuses


def test_gen_groups_embeddings_mixed_users(monkeypatch):
    """Regression: interleaved multi-user batches group by user_id and map each group to its own embedding."""
    import asyncio
    from typing import cast
    import asyncpg
    from polarsen.ai.embeddings import EmbeddingGroup, gen_groups_embeddings

    saved: list[tuple[int, list[float]]] = []
    request_users: list[int] = []

    async def fake_fetch(inputs, **_kwargs):
        return [[float(ord(text[0]))] * 4 for text in inputs], {"total": 1, "input": 1, "output": 0}

    async def fake_bulk_save(_conn, embeddings):
        saved.extend((e.group_id, e.embedding) for e in embeddings)

    async def fake_req_save(self, _conn):
        request_users.append(self.user_id)

    monkeypatch.setattr("polarsen.ai.embeddings.mistral.fetch_embeddings", fake_fetch)
    monkeypatch.setattr("polarsen.ai.embeddings.MistralGroupEmbeddings.bulk_save", staticmethod(fake_bulk_save))
    monkeypatch.setattr("polarsen.ai.embeddings.Requests.save", fake_req_save)

    groups: list[EmbeddingGroup] = [
        {"id": 10, "title": "a", "summary": "s", "messages": ["m1"], "user_id": 1},
        {"id": 20, "title": "b", "summary": "s", "messages": ["m2"], "user_id": 2},
        {"id": 30, "title": "c", "summary": "s", "messages": ["m3"], "user_id": 1},
    ]

    asyncio.run(gen_groups_embeddings(cast(asyncpg.Connection, unittest.mock.MagicMock()), groups))
    assert saved == [(10, [float(ord("a"))] * 4), (30, [float(ord("c"))] * 4), (20, [float(ord("b"))] * 4)]
    assert request_users == [1, 2]


@pytest.mark.parametrize(
    "max_retries,base_delay,passes,expected_calls,expected_status,expected_attempts",
    [
        pytest.param(2, 0, [True, True, False], 2, "failed", 2, id="stops-after-budget"),
        pytest.param(5, 3600, [True, False], 1, "error", 1, id="waits-for-backoff"),
    ],
)
def test_embeddings_retry_policy(
    loop, engine, monkeypatch, max_retries, base_delay, passes, expected_calls, expected_status, expected_attempts
):
    _insert_message_groups(engine)
    mock_fn = unittest.mock.AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("polarsen.cli.listener.gen_groups_embeddings", mock_fn)
    monkeypatch.setattr("polarsen.cli.listener.env.MAX_INGESTION_RETRIES", max_retries)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_BASE_DELAY", base_delay)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_MAX_DELAY", base_delay)

    from polarsen.cli.listener import process_embeddings_worker
    from polarsen.pg import get_pool

    async def _run_once():
        async with get_pool(PG_URL) as pool:
            await process_embeddings_worker(pool=pool, worker_id=0, sleep_no_data=0, run_forever=False)

    for expect_error in passes:
        with pytest.raises(RuntimeError) if expect_error else nullcontext():
            loop.run_until_complete(_run_once())

    groups = fetch_all(engine, "SELECT meta FROM ai.message_groups ORDER BY id")
    assert mock_fn.await_count == expected_calls
    assert all(
        g["meta"]["embeddings_status"] == expected_status and g["meta"].get("attempts") == expected_attempts
        for g in groups
    )


def test_embeddings_partial_user_failure_only_charges_failing_user(loop, engine, monkeypatch):
    """When user 2 fails mid-batch, user 1 stays done and user 3 is reset without losing retries."""
    _insert_message_groups(engine, nb_users=3)
    calls = 0

    async def fake_fetch(inputs, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("user 2 boom")
        return [[0.1] * 1024 for _ in inputs], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setattr("polarsen.ai.embeddings.mistral.fetch_embeddings", fake_fetch)
    from polarsen.cli.listener import process_embeddings_worker
    from polarsen.pg import get_pool

    async def _run():
        async with get_pool(PG_URL) as pool:
            await process_embeddings_worker(pool=pool, worker_id=0, sleep_no_data=0, run_forever=False)

    with pytest.raises(RuntimeError, match="user 2 boom"):
        loop.run_until_complete(_run())

    rows = fetch_all(engine, "SELECT meta FROM ai.message_groups ORDER BY id")
    assert [r["meta"].get("embeddings_status") for r in rows] == ["done", "error", None]
    assert [r["meta"].get("attempts") for r in rows] == [None, 1, None]
