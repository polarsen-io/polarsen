import asyncio
import json
from collections.abc import Callable, Coroutine
from contextlib import nullcontext
import datetime as dt
from http import HTTPStatus

import asyncpg
from asyncpg.transaction import Transaction
import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen.ai.conversations import agent
from polarsen.ai.conversations import v2
from polarsen.api.data import User
from polarsen.cli.embeddings.run import run_gen_discussions
from polarsen.cli.listener import _get_chats_not_grouped, process_chat_groups_worker
from polarsen.db import DbChat
from polarsen.db.tokens import TokenScope, UserToken
from polarsen.pg import get_conn, get_pool
from tests.conftest import PG_URL
from tests.data.db import (
    ChatMessage,
    DEFAULT_DATETIME,
    gen_chat,
    gen_chat_message,
    gen_chat_user,
    gen_user,
    load_chat_types,
)

INDEX: tuple[TokenScope, ...] = ("read", "index")


def _message(chat_id: int, sender_id: int, day: int, minute: int = 0, message: str = "hello") -> ChatMessage:
    sent_at = DEFAULT_DATETIME + dt.timedelta(days=day, minutes=minute)
    return gen_chat_message(chat_user_id=sender_id, chat_id=chat_id, message=message, sent_at=sent_at)


@pytest.fixture
def archive(engine, aengine, loop):
    """An owner without any AI key who sorts with their agent: 2 + 3 messages over two days, one of them a photo."""
    tg_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    owner = gen_user(telegram_id="user1", sorter="agent")
    other = gen_user(telegram_id="user2", sorter="agent")
    chats = [gen_chat(created_by=owner["id"]), gen_chat(created_by=owner["id"]), gen_chat(created_by=other["id"])]
    senders = [gen_chat_user(chat_id=chat["id"], chat_source_id=tg_id) for chat in chats]
    messages = [
        _message(chats[0]["id"], senders[0]["id"], day, minute)
        for day, minute in ((0, 5), (0, 1), (1, 0), (1, 1), (1, 2))
    ]
    messages.append(_message(chats[0]["id"], senders[0]["id"], day=1, minute=3, message=""))
    foreign = _message(chats[2]["id"], senders[2]["id"], day=0)
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", chats)
        insert_many(cur, "general.chat_users", senders)
        insert_many(cur, "general.chat_messages", [*messages, foreign])
    engine.commit()

    def token(scopes: tuple[TokenScope, ...] = INDEX, chat_ids: tuple[int, ...] | None = None) -> dict[str, str]:
        created = loop.run_until_complete(
            UserToken.create(aengine, user_id=owner["id"], name="t", scopes=scopes, allowed_chat_ids=chat_ids)
        )
        return {"Authorization": f"Bearer {created.token}"}

    return {
        "owner_id": owner["id"],
        "chat_id": chats[0]["id"],
        "empty_id": chats[1]["id"],
        "foreign_id": chats[2]["id"],
        "foreign_message_id": foreign["id"],
        "sender_id": senders[0]["id"],
        "text_ids": [m["id"] for m in messages if m["message"]],
        "token": token,
    }


def _answer(batch: dict) -> dict:
    """One discussion a day, answering with the days as received, without their messages."""
    return {
        "days": [{k: day[k] for k in ("day", "after_id", "last_id")} for day in batch["days"]],
        "discussions": [
            {"title": f"Topic of {day['day']}", "summary": "s", "ids": [m["id"] for m in day["messages"]]}
            for day in batch["days"]
        ],
    }


def _status(engine, chat_id: int) -> str | None:
    return fetch_all(engine, "SELECT meta ->> 'status' AS status FROM general.chats WHERE id = %s", chat_id)[0][
        "status"
    ]


@pytest.mark.parametrize(
    "limit,max_chars,expected_sizes",
    [
        pytest.param(100, 40_000, [[2, 3]], id="all-at-once"),
        pytest.param(4, 40_000, [[2], [3]], id="whole-days-only"),
        pytest.param(2, 40_000, [[2], [2], [1]], id="day-larger-than-the-limit"),
        pytest.param(100, 12, [[2], [2], [1]], id="day-longer-than-an-agent-reads"),
        pytest.param(100, 1, [[1]] * 5, id="message-longer-than-an-agent-reads"),
    ],
)
def test_agent_sorts_a_whole_chat(client, engine, monkeypatch, archive, limit, max_chars, expected_sizes):
    monkeypatch.setattr(agent, "MAX_BATCH_CHARS", max_chars)
    url, headers = f"/v1/chats/{archive['chat_id']}/discussions", archive["token"](chat_ids=(archive["chat_id"],))

    def _sort_all() -> list[list[int]]:
        sizes: list[list[int]] = []
        while (batch := client.get(f"{url}/next", params={"limit": limit}, headers=headers).json())["days"]:
            sizes.append([len(day["messages"]) for day in batch["days"]])
            resp = client.post(url, json=_answer(batch), headers=headers)
            assert resp.status_code == HTTPStatus.CREATED, resp.text
            assert resp.json() == {"saved": len(batch["days"]), "is_sorted": batch["remaining_messages"] == 0}
        return sizes

    assert _sort_all() == expected_sizes
    assert _status(engine, archive["chat_id"]) == "done"

    # A later export adds a message to a day already sorted: only that one is left
    late = _message(archive["chat_id"], archive["sender_id"], day=0, minute=9)
    with engine.cursor() as cur:
        insert_many(cur, "general.chat_messages", [late])
    engine.commit()
    assert _sort_all() == [[1]]
    links = fetch_all(
        engine,
        """
        SELECT l.msg_id, m.sent_at::date::text = g.meta ->> 'day' AS same_day, k.internal_code
        FROM ai.message_group_chats l
                 JOIN ai.message_groups g ON g.id = l.group_id
                 JOIN ai.message_group_methods k ON k.id = g.group_method_id
                 JOIN general.chat_messages m ON m.id = l.msg_id
        """,
    )
    assert sorted(link["msg_id"] for link in links) == sorted([*archive["text_ids"], late["id"]])
    assert {(link["same_day"], link["internal_code"]) for link in links} == {(True, "agent")}


def test_chat_without_text_is_sorted_at_once(client, engine, archive):
    resp = client.get(f"/v1/chats/{archive['empty_id']}/discussions/next", headers=archive["token"]())
    assert resp.json() == {"chat_id": archive["empty_id"], "days": [], "remaining_messages": 0}
    assert _status(engine, archive["empty_id"]) == "done"


def _move(answer: dict, source: int, target: int) -> None:
    answer["discussions"][target]["ids"].append(answer["discussions"][source]["ids"].pop())


@pytest.mark.parametrize(
    "change,expected_status,expected_reason",
    [
        pytest.param(
            lambda a, _: a["discussions"][1]["ids"].pop(),
            HTTPStatus.UNPROCESSABLE_CONTENT,
            "messages in no discussion: [",
            id="message-left-out",
        ),
        pytest.param(
            lambda a, _: a["discussions"].append(a["discussions"][0]),
            HTTPStatus.UNPROCESSABLE_CONTENT,
            "messages used more than once: [",
            id="message-used-twice",
        ),
        pytest.param(
            lambda a, env: a["discussions"][0]["ids"].append(env["foreign_message_id"]),
            HTTPStatus.UNPROCESSABLE_CONTENT,
            "messages not in this batch: [",
            id="message-of-someone-else",
        ),
        pytest.param(
            lambda a, _: _move(a, source=1, target=0),
            HTTPStatus.UNPROCESSABLE_CONTENT,
            "discussions over several days (by position, from 1): [1]",
            id="two-days-in-one",
        ),
        pytest.param(lambda a, _: a["days"][0].update(after_id=1), HTTPStatus.CONFLICT, "outdated", id="other-start"),
        pytest.param(
            lambda a, _: a["days"][1].update(last_id=a["days"][1]["last_id"] + 1),
            HTTPStatus.CONFLICT,
            "outdated",
            id="other-end",
        ),
        pytest.param(lambda a, _: a["days"].append(a["days"][0]), HTTPStatus.CONFLICT, "outdated", id="day-twice"),
        pytest.param(
            lambda a, _: a["days"][0].update(day="2000-01-01"),
            HTTPStatus.CONFLICT,
            "outdated",
            id="day-without-message",
        ),
    ],
)
def test_wrong_answer_saves_nothing(client, engine, archive, change, expected_status, expected_reason):
    url, headers = f"/v1/chats/{archive['chat_id']}/discussions", archive["token"]()
    answer = _answer(client.get(f"{url}/next", headers=headers).json())
    change(answer, archive)
    resp = client.post(url, json=answer, headers=headers)
    assert resp.status_code == expected_status, resp.text
    assert expected_reason in resp.json()["reason"]
    assert "Topic" not in resp.text
    assert fetch_all(engine, "SELECT id FROM ai.message_groups") == []


@pytest.mark.parametrize(
    "scopes,restricted_to,chat,expected_status",
    [
        pytest.param(("read",), None, "chat_id", HTTPStatus.FORBIDDEN, id="no-index-scope"),
        pytest.param(("index",), None, "chat_id", HTTPStatus.FORBIDDEN, id="no-read-scope"),
        pytest.param(INDEX, "empty_id", "chat_id", HTTPStatus.NOT_FOUND, id="token-for-another-chat"),
        pytest.param(INDEX, None, "foreign_id", HTTPStatus.NOT_FOUND, id="chat-of-someone-else"),
    ],
)
def test_sorting_needs_scopes_and_the_chat(client, archive, scopes, restricted_to, chat, expected_status):
    headers = archive["token"](scopes, chat_ids=(archive[restricted_to],) if restricted_to else None)
    url = f"/v1/chats/{archive[chat]}/discussions"
    answer = {
        "days": [{"day": DEFAULT_DATETIME.date().isoformat(), "after_id": 0, "last_id": archive["text_ids"][0]}],
        "discussions": [{"title": "t", "summary": "s", "ids": [1]}],
    }
    assert client.get(f"{url}/next", headers=headers).status_code == expected_status
    assert client.post(url, json=answer, headers=headers).status_code == expected_status


@pytest.mark.parametrize(
    "scopes,restricted,chat_status,expected_status,expected_sorter",
    [
        pytest.param(INDEX, False, None, HTTPStatus.OK, "polarsen", id="changed"),
        pytest.param(INDEX, False, "processing", HTTPStatus.CONFLICT, "agent", id="while-polarsen-sorts"),
        pytest.param(INDEX, True, None, HTTPStatus.FORBIDDEN, "agent", id="chat-restricted-token"),
        pytest.param(("read",), False, None, HTTPStatus.FORBIDDEN, "agent", id="no-index-scope"),
    ],
)
def test_set_sorter(
    client, engine, loop, aengine, archive, scopes, restricted, chat_status, expected_status, expected_sorter
):
    url = f"/v1/chats/{archive['chat_id']}/discussions/next"
    headers = archive["token"](scopes, chat_ids=(archive["chat_id"],) if restricted else None)
    if chat_status == "processing":
        loop.run_until_complete(DbChat.set_is_processing(aengine, [archive["chat_id"]]))
        assert client.get(url, headers=headers).status_code == HTTPStatus.CONFLICT

    resp = client.put("/v1/me/sorter", json={"sorter": "polarsen"}, headers=headers)
    assert resp.status_code == expected_status, resp.text
    me = client.get("/v1/me", headers=headers).json()
    assert me["sorter"] == expected_sorter
    if expected_sorter == "polarsen":
        assert client.get(url, headers=headers).status_code == HTTPStatus.CONFLICT


async def _prepare_save(conn: asyncpg.Connection, archive: dict) -> Callable[[], Coroutine[object, object, bool]]:
    """Take the next batch and return the call that saves its answer."""
    batch = await agent.get_next_batch(conn, archive["chat_id"], archive["owner_id"], limit=100)
    return lambda: agent.save_batch(
        conn,
        archive["chat_id"],
        archive["owner_id"],
        days=batch["days"],
        discussions=[{"title": "t", "summary": "s", "ids": [m["id"] for m in d["messages"]]} for d in batch["days"]],
    )


async def _run_after[T](first: Transaction, action: Callable[[], Coroutine[object, object, T]]) -> T:
    """Start `action` while `first` is still open, check that it waits, then commit and let it end."""
    task = asyncio.create_task(action())
    await asyncio.sleep(0.3)
    assert not task.done()
    await first.commit()
    return await task


@pytest.mark.parametrize(
    "first,expected_exc",
    [
        pytest.param("save", pytest.raises(agent.SortingConflictError, match="already saved"), id="same-batch-twice"),
        pytest.param("import", nullcontext(False), id="messages-imported-meanwhile"),
        pytest.param("switch", pytest.raises(agent.SortingConflictError, match="Polarsen sorts"), id="sorter-changed"),
    ],
)
def test_save_waits_for_concurrent_writers(engine, loop, archive, first, expected_exc):
    async def _run() -> object:
        async with get_conn(PG_URL) as a, get_conn(PG_URL) as b:
            save_a, save_b = await _prepare_save(a, archive), await _prepare_save(b, archive)
            await (tx := a.transaction()).start()
            if first == "save":
                await save_a()
            elif first == "import":
                # As an upload does: the chat is locked before its messages are written
                await a.execute("UPDATE general.chats SET name = name WHERE id = $1", archive["chat_id"])
                late = _message(archive["chat_id"], archive["sender_id"], day=2)
                await a.execute(
                    "INSERT INTO general.chat_messages (id, chat_user_id, chat_id, message, internal_code, sent_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6)",
                    *(late[k] for k in ("id", "chat_user_id", "chat_id", "message", "internal_code", "sent_at")),
                )
            else:
                assert await User.set_sorter(a, archive["owner_id"], "polarsen")
            return await _run_after(tx, save_b)

    with expected_exc as expected:
        assert loop.run_until_complete(_run()) is expected
    assert _status(engine, archive["chat_id"]) == ("done" if first == "save" else None)


@pytest.mark.parametrize(
    "first", [pytest.param("worker", id="worker-first"), pytest.param("switch", id="switch-first")]
)
def test_worker_and_switch_exclude_each_other(engine, loop, aengine, archive, first):
    async def _claim(conn: asyncpg.Connection) -> list[int]:
        chats = await _get_chats_not_grouped(conn, ["mistral"], limit=10, only_with_keys=False)
        await DbChat.set_is_processing(conn, ids := [chat["id"] for chat in chats if chat["id"] == archive["chat_id"]])
        return ids

    async def _run() -> tuple[list[int], bool]:
        assert await User.set_sorter(aengine, archive["owner_id"], "polarsen")
        async with get_conn(PG_URL) as a, get_conn(PG_URL) as b:
            await (tx := a.transaction()).start()
            if first == "worker":
                claimed = await _claim(a)
                return claimed, await _run_after(tx, lambda: User.set_sorter(b, archive["owner_id"], "agent"))
            switched = await User.set_sorter(a, archive["owner_id"], "agent")
            return await _run_after(tx, lambda: _claim(b)), switched

    claimed, switched = loop.run_until_complete(_run())
    assert (claimed, switched) == (([archive["chat_id"]], False) if first == "worker" else ([], True))


def test_agent_progress_clears_worker_failures(client, engine, loop, aengine, archive):
    """A chat the worker gave up on goes back to it with the messages the agent left."""
    failure = {
        "status": "failed",
        "attempts": 5,
        "error_message": "boom",
        "retry_after": "2999-01-01T00:00:00+00:00",
        "has_new_messages": True,
    }
    loop.run_until_complete(
        aengine.execute(
            "UPDATE general.chats SET meta = $2::text::jsonb WHERE id = $1", archive["chat_id"], json.dumps(failure)
        )
    )
    url, headers = f"/v1/chats/{archive['chat_id']}/discussions", archive["token"]()

    def _save_next(limit: int) -> bool:
        batch = client.get(f"{url}/next", params={"limit": limit}, headers=headers).json()
        return client.post(url, json=_answer(batch), headers=headers).json()["is_sorted"]

    assert _save_next(limit=2) is False

    async def _worker_candidates() -> list[int]:
        async with get_conn(PG_URL) as conn:
            assert await User.set_sorter(conn, archive["owner_id"], "polarsen")
            chats = await _get_chats_not_grouped(conn, ["mistral"], limit=10, only_with_keys=False)
            assert await User.set_sorter(conn, archive["owner_id"], "agent")
            return [chat["id"] for chat in chats]

    assert archive["chat_id"] in loop.run_until_complete(_worker_candidates())
    assert _save_next(limit=100) is True
    [chat] = fetch_all(engine, "SELECT meta FROM general.chats WHERE id = %s", archive["chat_id"])
    assert chat["meta"].keys() == {"status", "processing_done_at"} and chat["meta"]["status"] == "done"


def _answer_as_model(
    monkeypatch, during: Callable[[], Coroutine[object, object, None]], *, between_days: bool = False
) -> list[int]:
    """
    Replace the model by one that puts each day in one discussion, and list the messages each call received.

    `during` runs once: while the model answers for the first day, or `between_days`.
    """
    calls: list[int] = []
    reads: list[int] = []
    read_messages = v2.get_messages_by_dates

    async def _read(*args, **kwargs):
        reads.append(len(reads))
        if between_days and len(reads) == 2:
            await during()
        return await read_messages(*args, **kwargs)

    async def _fetch(*, messages, **_kwargs):
        calls.append(len(messages))
        if not between_days and len(calls) == 1:
            await during()
        reply = [{"title": "t", "summary": "s", "ids": [msg["id"] for msg in messages]}]
        return json.dumps(reply), {"total": 1, "input": 1, "output": 0}

    monkeypatch.setattr(v2, "get_messages_by_dates", _read)
    monkeypatch.setattr(v2, "_fetch_segmentation", _fetch)
    return calls


FIRST_DAY = [DEFAULT_DATETIME.date()]


OWN_AGENT = pytest.raises(v2.SortingConflictError, match="own agent")
SOMEONE_ELSE = pytest.raises(v2.SortingConflictError, match="someone else")


@pytest.mark.parametrize(
    "sorter,during,between_days,days,force,expected_exc,expected_calls,nb_sorted",
    [
        pytest.param("polarsen", [], False, None, False, nullcontext(), [2, 3], 5, id="alone"),
        pytest.param("agent", [], False, None, False, OWN_AGENT, [], 0, id="agent-account"),
        pytest.param(
            "polarsen", ["fail"], False, None, False, pytest.raises(RuntimeError, match="boom"), [2], 0, id="crash"
        ),
        pytest.param("polarsen", ["agent"], False, None, False, OWN_AGENT, [2], 0, id="switched-during-a-day"),
        pytest.param("polarsen", ["agent"], True, None, False, OWN_AGENT, [2], 2, id="switched-between-days"),
        *(
            pytest.param(
                "polarsen", ["agent", "save", "polarsen"], False, days, force, SOMEONE_ELSE, [2], 5, id=f"saved-{name}"
            )
            for name, days, force in (
                ("pending", None, False),
                ("chosen-days", FIRST_DAY, False),
                ("force", None, True),
            )
        ),
    ],
)
def test_manual_sorting_gives_way_to_the_agent(
    engine,
    loop,
    aengine,
    monkeypatch,
    archive,
    sorter,
    during,
    between_days,
    days,
    force,
    expected_exc,
    expected_calls,
    nb_sorted,
):
    async def _during() -> None:
        async with get_conn(PG_URL) as other:
            for step in during:
                if step == "fail":
                    raise RuntimeError("boom")
                if step == "save":
                    await (await _prepare_save(other, archive))()
                else:
                    assert await User.set_sorter(other, archive["owner_id"], step)

    calls = _answer_as_model(monkeypatch, _during, between_days=between_days)
    assert loop.run_until_complete(User.set_sorter(aengine, archive["owner_id"], sorter))
    with expected_exc:
        loop.run_until_complete(
            run_gen_discussions(
                pg_url=PG_URL,
                force=force,
                show_progress=False,
                lang=None,
                chat_id=archive["chat_id"],
                model_name=v2.SEGMENTATION_MODEL,
                from_date=None,
                days=days,
                temperature=None,
                agent_name=None,
                enable_thinking=False,
                timeout=5,
            )
        )
    assert calls == expected_calls
    links = [link["msg_id"] for link in fetch_all(engine, "SELECT msg_id FROM ai.message_group_chats")]
    assert len(links) == len(set(links)) == nb_sorted
    # Nothing is left reserved
    assert loop.run_until_complete(User.set_sorter(aengine, archive["owner_id"], "agent"))


def test_two_runs_of_polarsen_do_not_sort_twice(engine, loop, aengine, monkeypatch, archive):
    async def _during() -> None: ...

    _answer_as_model(monkeypatch, _during)

    async def _run() -> None:
        assert await User.set_sorter(aengine, archive["owner_id"], "polarsen")

        async def _sort(conn: asyncpg.Connection) -> None:
            await v2.run_group_messages(
                conn, chat_id=archive["chat_id"], user_id=archive["owner_id"], model_name=v2.SEGMENTATION_MODEL
            )

        async with get_conn(PG_URL) as a, get_conn(PG_URL) as b:
            await v2.GROUPING_V2.upsert(aengine)
            await (tx := a.transaction()).start()
            await _sort(a)
            with pytest.raises(v2.SortingConflictError, match="someone else"):
                await _run_after(tx, lambda: _sort(b))

    loop.run_until_complete(_run())
    links = [link["msg_id"] for link in fetch_all(engine, "SELECT msg_id FROM ai.message_group_chats")]
    assert len(links) == len(set(links)) == 5


def test_worker_conflict_is_not_a_failure(engine, loop, aengine, monkeypatch, archive):
    """One failure away from giving up, the worker goes on with the day that someone else left."""

    async def _sort_first_day() -> None:
        async with get_conn(PG_URL) as other:
            await v2.run_group_messages(
                other,
                chat_id=archive["chat_id"],
                user_id=archive["owner_id"],
                model_name=v2.SEGMENTATION_MODEL,
                days=FIRST_DAY,
            )

    calls = _answer_as_model(monkeypatch, _sort_first_day)

    async def _run() -> None:
        await aengine.execute(
            'UPDATE general.chats SET meta = \'{"status": "error", "attempts": 4}\' WHERE id = $1',
            archive["chat_id"],
        )
        assert await User.set_sorter(aengine, archive["owner_id"], "polarsen")
        async with get_pool(PG_URL) as pool:
            await process_chat_groups_worker(pool, params={}, sleep_no_data=0, run_forever=False, only_with_keys=False)

    loop.run_until_complete(_run())
    # The worker's first day, the other run's, then the worker's second day
    assert calls == [2, 2, 3]
    assert _status(engine, archive["chat_id"]) == "done"
    links = [link["msg_id"] for link in fetch_all(engine, "SELECT msg_id FROM ai.message_group_chats")]
    assert len(links) == len(set(links)) == 5
