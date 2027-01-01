import asyncio
import datetime as dt
import json
import unittest.mock
from contextlib import nullcontext

from padwan_ai import GeminiClient, GrokClient, MistralClient, OpenAIClient
import psycopg
import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen.ai.conversations import v2
from polarsen.api.models import MODELS as OFFERED_MODELS
from polarsen.common.models import gemini, grok, mistral, openai
from polarsen.common.utils import get_source_from_model
from polarsen.db import ChatArchive
from polarsen.db.crypto import ENC_PREFIX, encrypt_api_keys, encrypt_secret
from tests.conftest import PG_URL
from tests.data.db import DEFAULT_DATETIME, gen_chat, gen_chat_message, gen_chat_user, gen_user, load_chat_types

MODELS = v2.SEGMENTATION_MODELS
NO_KEY = {"api_keys": {"gemini": "   "}}
GEMINI_KEY = {"api_keys": {"gemini": "1234"}}


def _insert_chats(
    engine: psycopg.Connection, owners: list[dict], chat_meta: dict | None = None, quarantined: bool = False
):
    """Insert one chat per owner, given as `gen_user` kwargs with plaintext keys."""
    users = []
    for owner in owners:
        api_keys = {k: encrypt_secret(v) if v.strip() else v for k, v in owner["api_keys"].items()}
        users.append(gen_user(api_keys=api_keys, meta=owner.get("meta"), sorter=owner.get("sorter", "polarsen")))
    if not users:
        return
    chats = [gen_chat(created_by=u["id"], meta=chat_meta, quarantined=quarantined) for u in users]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", users)
        insert_many(cur, "general.chats", chats)
    engine.commit()


def _owner(selected_model: str | None = None, **api_keys: str) -> dict:
    return {"api_keys": api_keys, "meta": {"selected_model": selected_model} if selected_model else None}


@pytest.mark.parametrize(
    "owners,model_name,chat_meta,quarantined,only_with_keys,error,expected_calls,expected_statuses",
    [
        pytest.param([], "gemini", None, False, True, None, [], [], id="no-data"),
        pytest.param(
            [NO_KEY, GEMINI_KEY],
            "gemini",
            None,
            False,
            True,
            None,
            [("gemini", "1234")],
            [None, "done"],
            id="only-with-keys",
        ),
        pytest.param(
            [NO_KEY, GEMINI_KEY],
            "gemini",
            None,
            False,
            False,
            None,
            [("gemini", None), ("gemini", "1234")],
            ["done", "done"],
            id="all-chats",
        ),
        pytest.param(
            [NO_KEY, GEMINI_KEY],
            "gemini",
            {"status": "processing"},
            False,
            False,
            None,
            [],
            ["processing", "processing"],
            id="processing-ignored",
        ),
        pytest.param(
            [NO_KEY, GEMINI_KEY], "gemini", None, True, False, None, [], [None, None], id="quarantined-ignored"
        ),
        pytest.param(
            [NO_KEY, GEMINI_KEY],
            "gemini",
            None,
            False,
            False,
            RuntimeError("boom"),
            [("gemini", None)],
            ["error", None],
            id="error-recorded",
        ),
        pytest.param([_owner(mistral="m")], "gemini", None, False, True, None, [], [None], id="model-needs-its-source"),
        pytest.param(
            [{**_owner(gemini="g"), "sorter": "agent"}, GEMINI_KEY],
            "gemini",
            None,
            False,
            True,
            None,
            [("gemini", "1234")],
            [None, "done"],
            id="own-agent-skipped",
        ),
        pytest.param(
            [_owner(gemini="g"), _owner(mistral="m"), _owner(openai="o"), _owner(grok="x")],
            None,
            None,
            False,
            True,
            None,
            [(MODELS["gemini"], "g"), (MODELS["mistral"], "m"), (MODELS["openai"], "o"), (MODELS["grok"], "x")],
            ["done"] * 4,
            id="each-provider",
        ),
        pytest.param(
            [_owner("gpt-5.4", gemini="g", openai="o")],
            None,
            None,
            False,
            True,
            None,
            [(MODELS["openai"], "o")],
            ["done"],
            id="selected-model-source",
        ),
        pytest.param(
            [_owner("gpt-5.4", grok="x", mistral="m")],
            None,
            None,
            False,
            True,
            None,
            [(MODELS["mistral"], "m")],
            ["done"],
            id="selected-source-without-key",
        ),
        pytest.param(
            [_owner("gpt-5.4", gemini="g", openai="o")],
            None,
            {"status": "error", "attempts": 1},
            False,
            True,
            None,
            [(MODELS["gemini"], "g")],
            ["done"],
            id="next-key-after-failure",
        ),
        pytest.param(
            [_owner("gone-model", grok="x", openai="o")],
            None,
            None,
            False,
            True,
            None,
            [(MODELS["openai"], "o")],
            ["done"],
            id="unknown-selected-model",
        ),
        pytest.param(
            [NO_KEY, _owner(other="k"), _owner(self_hosted="k")],
            None,
            None,
            False,
            True,
            None,
            [],
            [None, None, None],
            id="unusable-keys",
        ),
        pytest.param(
            [NO_KEY], None, None, False, False, None, [(MODELS["gemini"], None)], ["done"], id="all-chats-default-model"
        ),
    ],
)
def test_segmentation_listener(
    loop,
    engine,
    monkeypatch,
    owners,
    model_name,
    chat_meta,
    quarantined,
    only_with_keys,
    error,
    expected_calls,
    expected_statuses,
):
    _insert_chats(engine, owners, chat_meta=chat_meta, quarantined=quarantined)

    mock_fn = unittest.mock.AsyncMock(side_effect=error)
    monkeypatch.setattr("polarsen.cli.listener.v2.run_group_messages", mock_fn)
    from polarsen.cli.listener import process_chat_groups_worker
    from polarsen.pg import get_pool

    async def _run():
        async with get_pool(PG_URL) as pool:
            await process_chat_groups_worker(
                pool=pool,
                worker_id=0,
                params={"model_name": model_name} if model_name else {},
                sleep_no_data=0,
                run_forever=False,
                only_with_keys=only_with_keys,
            )

    with nullcontext() if error is None else pytest.raises(RuntimeError, match="boom"):
        loop.run_until_complete(_run())

    assert [(c.kwargs["model_name"], c.kwargs["api_key"]) for c in mock_fn.await_args_list] == expected_calls
    chats = fetch_all(engine, "SELECT meta FROM general.chats ORDER BY id")
    assert [c["meta"]["status"] if c["meta"] else None for c in chats] == expected_statuses


@pytest.mark.parametrize(
    "worker, params",
    [
        pytest.param("process_chat_groups_worker", {"params": {}}, id="sorting"),
        pytest.param("process_embeddings_worker", {}, id="embeddings"),
    ],
)
def test_idle_listener_holds_no_transaction(loop, engine, worker, params):
    """An open one keeps chats locked and blocks migrations."""
    from polarsen.cli import listener
    from polarsen.pg import get_conn, get_pool

    async def _run() -> int:
        async with get_pool(PG_URL) as pool, get_conn(PG_URL) as other, asyncio.TaskGroup() as tasks:
            tasks.create_task(getattr(listener, worker)(pool, sleep_no_data=1, run_forever=False, **params))
            await asyncio.sleep(0.5)
            return await other.fetchval(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND state = 'idle in transaction' AND query ILIKE '%general.%'"
            )

    assert loop.run_until_complete(_run()) == 0


@pytest.mark.parametrize("source,model_name", [pytest.param(s, m, id=s) for s, m in MODELS.items()])
def test_default_segmentation_model(source, model_name):
    catalogues = {
        "gemini": gemini.GEMINI_MODELS,
        "mistral": mistral.MISTRAL_MODELS,
        "openai": openai.OPENAI_MODELS,
        "grok": grok.GROK_MODELS,
    }
    assert get_source_from_model(model_name) == source
    assert model_name in catalogues[source]
    assert model_name in {m["name"] for m in OFFERED_MODELS}


_MAIN_LANG = "the main language of the messages"


@pytest.mark.parametrize(
    "source,lang,nb_messages,expected_lang,expected_temperature,expected_options",
    [
        pytest.param("gemini", None, 3, _MAIN_LANG, 0, {"temperature": 0, "seed": 2604}, id="gemini"),
        pytest.param("mistral", None, 1, _MAIN_LANG, 0, {"random_seed": 2604}, id="mistral"),
        pytest.param("openai", None, 3, _MAIN_LANG, 1.0, {"seed": 2604, "reasoning_effort": "none"}, id="openai"),
        pytest.param("grok", None, 3, _MAIN_LANG, 0, {"seed": 2604, "reasoning_effort": "none"}, id="grok"),
        pytest.param("mistral", "english", 4, "english", 0, {"random_seed": 2604}, id="lang-override"),
    ],
)
def test_segmentation_request(
    loop, engine, monkeypatch, caplog, source, lang, nb_messages, expected_lang, expected_temperature, expected_options
):
    """What each default model is sent, with only the provider call stubbed; titles are chat content, never logged."""
    user = gen_user()
    chat = gen_chat(created_by=user["id"])
    chat_user = gen_chat_user(
        chat_id=chat["id"], chat_source_id=load_chat_types(engine, as_dict=True)["telegram"]["id"]
    )
    messages = [
        gen_chat_message(
            chat_user_id=chat_user["id"], chat_id=chat["id"], sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=i)
        )
        for i in range(nb_messages)
    ]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [chat_user])
        insert_many(cur, "general.chat_messages", messages)
    engine.commit()

    reply = json.dumps([{"title": "Trip", "summary": "Plan", "ids": [m["id"] for m in messages]}])
    token = {"total": 1, "input": 1, "output": 0}
    sent: list[tuple[str, float, dict | None]] = []

    async def fake_complete_chat(self, chat_messages, *, extra_params=None, **_kwargs):
        sent.append((chat_messages[0]["content"], self.temperature, extra_params))
        return {"content": reply, "finish_reason": "stop"}, token

    async def fake_complete(self, body, *_args):
        sent.append((body["systemInstruction"]["parts"][0]["text"], self.temperature, body["generationConfig"]))
        return {"candidates": [{"content": {"parts": [{"text": reply}]}}]}, token

    for client_cls in (MistralClient, OpenAIClient, GrokClient):
        monkeypatch.setattr(client_cls, "complete_chat", fake_complete_chat)
    monkeypatch.setattr(GeminiClient, "complete", fake_complete)

    from polarsen.pg import get_conn

    async def _run():
        async with get_conn(PG_URL) as conn:
            await v2.run_group_messages(
                conn,
                chat_id=chat["id"],
                user_id=user["id"],
                api_key="key",
                model_name=MODELS[source],
                **({"lang": lang} if lang else {}),
            )

    loop.run_until_complete(_run())

    [(prompt, temperature, options)] = sent
    assert f"title of the conversation in {expected_lang}." in prompt
    assert f"summary of the conversation in {expected_lang} " in prompt
    assert f"MUST NOT have less than {min(3, nb_messages)} integers" in prompt
    assert (temperature, options) == (expected_temperature, expected_options)
    assert fetch_all(engine, "SELECT title FROM ai.message_groups") == [{"title": "Trip"}]
    assert "Trip" not in caplog.text and ("less than 3 messages" in caplog.text) is (nb_messages < 3)
    # The prompt holds the messages: only the usage is kept
    assert fetch_all(engine, "SELECT payload, input_tokens FROM ai.requests") == [{"payload": None, "input_tokens": 1}]


def test_chat_deleted_while_indexed(loop, engine, monkeypatch):
    """An AI answer that arrives after its chat was deleted stores nothing about it."""
    user = gen_user()
    chat = gen_chat(created_by=user["id"])
    chat_user = gen_chat_user(
        chat_id=chat["id"], chat_source_id=load_chat_types(engine, as_dict=True)["telegram"]["id"]
    )
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [chat_user])
        insert_many(cur, "general.chat_messages", [gen_chat_message(chat_user["id"], chat["id"], "hello")])
    engine.commit()

    from polarsen.pg import get_conn

    async def _run() -> None:
        async with get_conn(PG_URL) as conn, get_conn(PG_URL) as other_conn:

            async def _delete_then_answer(*, messages, **_kwargs):
                async with other_conn.transaction():
                    archive = await ChatArchive.load(other_conn, chat["id"], user["id"])
                    assert archive is not None
                    await archive.delete(other_conn)
                reply = [{"title": "Trip", "summary": "Plan", "ids": [m["id"] for m in messages]}]
                return json.dumps(reply), {"total": 1, "input": 1, "output": 0}

            monkeypatch.setattr(v2, "_fetch_segmentation", _delete_then_answer)
            with pytest.raises(v2.SortingConflictError, match="is gone"):
                await v2.run_group_messages(conn, chat_id=chat["id"], user_id=user["id"], model_name=MODELS["mistral"])

    loop.run_until_complete(_run())
    for table in ("general.chats", "general.chat_messages", "ai.message_groups"):
        assert fetch_all(engine, f"SELECT id FROM {table}") == []
    [request] = fetch_all(engine, "SELECT payload, meta FROM ai.requests")
    assert request["payload"] is None and "chat_id" not in request["meta"]


@pytest.mark.parametrize(
    "new_messages,legacy,expected",
    [
        pytest.param([], False, [], id="nothing-new"),
        pytest.param([(0, "later that day")], False, [["later that day"]], id="day-already-grouped"),
        pytest.param([(0, "same day"), (1, "next day")], False, [["same day"], ["next day"]], id="two-days"),
        pytest.param([(0, ""), (1, "")], False, [], id="media-only"),
        pytest.param([(0, "same day")], True, [["same day"]], id="grouped-before-last-msg-id"),
    ],
)
def test_segmentation_reruns_only_on_new_messages(loop, engine, monkeypatch, new_messages, legacy, expected):
    """`new_messages` are (days after the first message, text), imported once the chat is grouped."""
    user = gen_user()
    chat = gen_chat(created_by=user["id"])
    chat_user = gen_chat_user(
        chat_id=chat["id"], chat_source_id=load_chat_types(engine, as_dict=True)["telegram"]["id"]
    )
    sent: list[list[str]] = []

    async def _fake_fetch(*, messages, **_kwargs):
        sent.append([m["m"] for m in messages])
        reply = [{"title": "Trip", "summary": "Plan", "ids": [m["id"] for m in messages]}]
        return json.dumps(reply), {"total": 1, "input": 1, "output": 0}

    monkeypatch.setattr(v2, "_fetch_segmentation", _fake_fetch)

    from polarsen.pg import get_conn

    async def _group() -> None:
        async with get_conn(PG_URL) as conn:
            await v2.run_group_messages(conn, chat_id=chat["id"], user_id=user["id"], model_name=MODELS["mistral"])

    def _import(first_id: int, items: list[tuple[int, str]]) -> None:
        messages = [
            {
                **gen_chat_message(chat_user["id"], chat["id"], text, DEFAULT_DATETIME + dt.timedelta(days=days)),
                "id": first_id + i,
            }
            for i, (days, text) in enumerate(items)
        ]
        with engine.cursor() as cur:
            if messages:
                insert_many(cur, "general.chat_messages", messages)
        engine.commit()

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [chat_user])
    _import(1, [(0, "first"), (0, "second")])
    loop.run_until_complete(_group())
    assert sent == [["first", "second"]]
    if legacy:
        with engine.cursor() as cur:
            cur.execute("UPDATE ai.message_groups SET meta = meta - 'last_msg_id'")
        engine.commit()

    sent.clear()
    _import(3, new_messages)
    loop.run_until_complete(_group())
    assert sent == expected
    sent.clear()
    loop.run_until_complete(_group())
    assert sent == []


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
    "max_retries,base_delay,passes,expected_calls,expected_status,expected_attempts",
    [
        pytest.param(2, 0, [True, True, False], 2, "failed", 2, id="stops-after-budget"),
        pytest.param(5, 3600, [True, False], 1, "error", 1, id="waits-for-backoff"),
    ],
)
def test_segmentation_retry_policy(
    loop, engine, monkeypatch, max_retries, base_delay, passes, expected_calls, expected_status, expected_attempts
):
    user = gen_user(api_keys=encrypt_api_keys({"gemini": "1234"}))
    chat = gen_chat(created_by=user["id"])
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chats", [chat])
    engine.commit()

    mock_fn = unittest.mock.AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("polarsen.cli.listener.v2.run_group_messages", mock_fn)
    monkeypatch.setattr("polarsen.cli.listener.env.MAX_INGESTION_RETRIES", max_retries)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_BASE_DELAY", base_delay)
    monkeypatch.setattr("polarsen.cli.listener.env.INGESTION_RETRY_MAX_DELAY", base_delay)

    from polarsen.cli.listener import process_chat_groups_worker
    from polarsen.pg import get_pool

    async def _run_once():
        async with get_pool(PG_URL) as pool:
            await process_chat_groups_worker(
                pool=pool, worker_id=0, params={"model_name": "gemini"}, sleep_no_data=0, run_forever=False
            )

    for expect_error in passes:
        with pytest.raises(RuntimeError) if expect_error else nullcontext():
            loop.run_until_complete(_run_once())

    chats = fetch_all(engine, "SELECT meta FROM general.chats ORDER BY id")
    assert mock_fn.await_count == expected_calls
    assert chats[0]["meta"]["status"] == expected_status
    assert chats[0]["meta"].get("attempts") == expected_attempts
