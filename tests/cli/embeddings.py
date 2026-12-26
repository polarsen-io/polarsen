import datetime as dt
import json
import unittest.mock
from contextlib import nullcontext

import psycopg
import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen import env
from polarsen.db import ChatArchive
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


def _insert_message_groups(
    engine: psycopg.Connection, group_meta: dict | None = None, nb_users: int = 2, nb_chats: int = 1
):
    users = sorted((gen_user() for _ in range(nb_users)), key=lambda u: u["id"])
    chats = [gen_chat(created_by=u["id"]) for u in users for _ in range(nb_chats)]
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


_GROUPS_QUERY = """
    SELECT g.id, g.chat_id, g.title, c.created_by AS user_id
    FROM ai.message_groups g
    JOIN general.chats c ON c.id = g.chat_id
    ORDER BY g.title
"""


def _saved_embeddings(engine: psycopg.Connection) -> dict[int, set[int]]:
    """Map each group to the distinct numbers of its vector."""
    rows = fetch_all(engine, "SELECT group_id, embedding::text AS embedding FROM ai.mistral_group_embeddings")
    return {row["group_id"]: set(json.loads(row["embedding"])) for row in rows}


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


def test_gen_groups_embeddings_mixed_users(loop, engine, monkeypatch):
    """Regression: interleaved multi-user batches group by user_id and map each group to its own embedding."""
    _insert_message_groups(engine, nb_users=2, nb_chats=2)
    first, second, third, fourth = fetch_all(engine, _GROUPS_QUERY)
    engine.commit()

    async def fake_fetch(inputs, **_kwargs):
        return [[float(text[1])] * 1024 for text in inputs], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setattr("polarsen.ai.embeddings.mistral.fetch_embeddings", fake_fetch)
    from polarsen.ai.embeddings import EmbeddingGroup, gen_groups_embeddings
    from polarsen.pg import get_conn

    async def _run():
        async with get_conn(PG_URL) as conn:
            batch: list[EmbeddingGroup] = [
                {"id": g["id"], "title": g["title"], "summary": "s", "messages": ["m"], "user_id": g["user_id"]}
                for g in (first, third, second, fourth)
            ]
            await gen_groups_embeddings(conn, batch)

    loop.run_until_complete(_run())
    groups = (first, second, third, fourth)
    assert _saved_embeddings(engine) == {group["id"]: {int(group["title"][1])} for group in groups}
    requests = fetch_all(engine, "SELECT user_id FROM ai.requests ORDER BY id")
    assert [r["user_id"] for r in requests] == [first["user_id"], third["user_id"]]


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


@pytest.mark.parametrize(
    "nb_users,nb_chats,expected_sent",
    [
        pytest.param(1, 2, ["t0", "t1"], id="same-owner-same-request"),
        pytest.param(2, 1, ["t0"], id="next-owner-not-sent-yet"),
    ],
)
def test_chat_deleted_while_embedded(loop, engine, monkeypatch, nb_users, nb_chats, expected_sent):
    """Deleting a chat costs nothing to the others in its batch, even on their last attempt."""
    _insert_message_groups(engine, {"attempts": env.MAX_INGESTION_RETRIES - 1}, nb_users=nb_users, nb_chats=nb_chats)
    first, second = fetch_all(engine, _GROUPS_QUERY)
    engine.commit()
    # In one request, delete the first: a vector saved by position would then be the wrong one
    deleted, kept = (first, second) if nb_users == 1 else (second, first)
    sent: list[list[str]] = []

    from polarsen.cli.listener import process_embeddings_worker
    from polarsen.pg import get_conn, get_pool

    async def _delete_then_embed(inputs, **_kwargs):
        sent.append([text[:2] for text in inputs])
        async with get_conn(PG_URL) as conn, conn.transaction():
            archive = await ChatArchive.load(conn, deleted["chat_id"], deleted["user_id"])
            assert archive is not None
            await archive.delete(conn)
        return [[float(text[1])] * 1024 for text in inputs], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setattr("polarsen.ai.embeddings.mistral.fetch_embeddings", _delete_then_embed)

    async def _run():
        async with get_pool(PG_URL) as pool:
            await process_embeddings_worker(pool=pool, worker_id=0, sleep_no_data=0, run_forever=False)

    loop.run_until_complete(_run())

    assert sent == [expected_sent]
    [group] = fetch_all(engine, "SELECT id, meta FROM ai.message_groups")
    assert group["id"] == kept["id"] and group["meta"]["embeddings_status"] == "done"
    assert _saved_embeddings(engine) == {kept["id"]: {int(kept["title"][1])}}
