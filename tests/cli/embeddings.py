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


def _insert_message_groups(engine: psycopg.Connection, group_meta: dict | None = None):
    users = [gen_user(), gen_user(api_keys={"mistral": "test-key-1234"})]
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
