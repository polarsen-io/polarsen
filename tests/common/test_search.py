import datetime as dt
import json

import psycopg
import pytest
from tracktolib.pg_sync import insert_many

from polarsen.common import search as search_module
from polarsen.common.search import search_close_messages
from polarsen.pg import get_conn
from tests.conftest import PG_URL
from tests.utils import clean_pg_fn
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


def _vec(first: float, second: float = 0.0) -> list[float]:
    return [first, second] + [0.0] * 1022


@pytest.mark.parametrize(
    "vectors,query_vec,expected_titles",
    [
        pytest.param([], _vec(1.0), [], id="empty-chat"),
        pytest.param(
            [("Close", _vec(1.0, 0.0)), ("Far", _vec(0.0, 1.0))],
            _vec(1.0, 0.0),
            ["Close", "Far"],
            id="ordered-by-distance",
        ),
    ],
)
def test_search_close_messages(loop, engine, monkeypatch, vectors, query_vec, expected_titles):
    """Regression: search_close_messages queries ai.message_groups and unwraps fetch_embeddings[0]."""
    clean_pg_fn(engine)
    user = gen_user()
    chat = gen_chat(created_by=user["id"])
    other_chat = gen_chat(created_by=user["id"])
    method = gen_message_group_method(name="m", internal_code="m")
    tg_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    chat_user = gen_chat_user(chat_id=chat["id"], chat_source_id=tg_id)
    other_user = gen_chat_user(chat_id=other_chat["id"], chat_source_id=tg_id)
    foreign_msg = gen_chat_message(
        chat_user_id=other_user["id"], chat_id=other_chat["id"], message="FOREIGN_SECRET", sent_at=DEFAULT_DATETIME
    )

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat, other_chat])
        insert_many(cur, "general.chat_users", [chat_user, other_user])
        insert_many(cur, "general.chat_messages", [foreign_msg])
        insert_many(cur, "ai.message_group_methods", [method])
        # Seed an identical-vector group in other_chat to verify search stays scoped to chat_id
        other_group = gen_message_group(
            chat_id=other_chat["id"],
            group_method_id=method["id"],
            title="FOREIGN_GROUP",
            summary="Summary FOREIGN_GROUP",
            meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
        )
        other_link = gen_message_group_chat(
            group_id=other_group["id"], chat_id=other_chat["id"], msg_id=foreign_msg["id"]
        )
        insert_many(cur, "ai.message_groups", [other_group])
        insert_many(cur, "ai.message_group_chats", [other_link])
        insert_many(
            cur, "ai.mistral_group_embeddings", [{"group_id": other_group["id"], "embedding": json.dumps(query_vec)}]
        )
        for idx, (title, vec) in enumerate(vectors):
            group = gen_message_group(
                chat_id=chat["id"],
                group_method_id=method["id"],
                title=title,
                summary=f"Summary {title}",
                meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
            )
            msg = gen_chat_message(
                chat_user_id=chat_user["id"],
                chat_id=chat["id"],
                message=f"Msg {idx}",
                sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=idx),
            )
            link = gen_message_group_chat(group_id=group["id"], chat_id=chat["id"], msg_id=msg["id"])
            insert_many(cur, "ai.message_groups", [group])
            insert_many(cur, "general.chat_messages", [msg])
            insert_many(cur, "ai.message_group_chats", [link])
            insert_many(cur, "ai.mistral_group_embeddings", [{"group_id": group["id"], "embedding": json.dumps(vec)}])
            if idx == 0:
                foreign_link = gen_message_group_chat(
                    group_id=group["id"], chat_id=chat["id"], msg_id=foreign_msg["id"]
                )
                with pytest.raises(psycopg.errors.ForeignKeyViolation):
                    with engine.transaction():
                        insert_many(cur, "ai.message_group_chats", [foreign_link])
    engine.commit()

    async def fake_embed(_question, **_kwargs):
        return [query_vec], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setitem(search_module._EMBEDDINGS_FNS, "mistral", fake_embed)

    async def _run():
        async with get_conn(PG_URL) as conn:
            return await search_close_messages(conn, chat_id=chat["id"], question="q", limit=5)

    results = loop.run_until_complete(_run())
    assert [r["title"] for r in results] == expected_titles
    all_messages = [m["message"] for r in results for m in r["messages"]]
    assert "FOREIGN_SECRET" not in all_messages
