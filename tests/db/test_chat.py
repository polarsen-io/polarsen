import json

import pytest
from tracktolib.pg_sync import fetch_all, insert_many, insert_one

from tests.conftest import PG_URL
from tests.data import gen_telegram_group, gen_user
from tests.data.db import gen_chat

USER = gen_user()
SIMPLE_TELEGRAM_GROUP = gen_telegram_group()

EXPECTED_SIMPLE_TELEGRAM_GROUP = {
    "chat_users": 2,
    "chats": 1,
    "messages": [m["text"] for m in SIMPLE_TELEGRAM_GROUP["messages"]],
}

FORMATTED_TEXT = [
    {"type": "text_link", "text": "the site", "href": "https://example.com"},
    "or",
    {"type": "pre", "text": "print()", "language": "python"},
    {"type": "blockquote", "text": "quoted", "collapsed": False},
]
FORMATTED_TELEGRAM_GROUP = {
    **gen_telegram_group(),
    "messages": [
        {"id": 1, "type": "service", "date": "2022-01-23T12:00:00", "action": "create_group", "actor": "A", "text": ""},
        {
            "id": 2,
            "type": "message",
            "date": "2022-01-23T12:00:01",
            "from": "A",
            "from_id": "user1",
            "text": FORMATTED_TEXT,
            "text_entities": FORMATTED_TEXT,
        },
        {"id": 3, "type": "unsupported"},
        {
            "id": 4,
            "type": "message",
            "date": "2022-01-23T12:00:02",
            "from": "A",
            "from_id": "user1",
            "rich_message": {
                "rtl": False,
                "blocks": [
                    {"type": "paragraph", "text": {"type": "bold", "text": {"type": "plain", "text": "rich"}}},
                    {"type": "paragraph", "text": {"type": "concat", "text": [{"type": "plain", "text": "text"}]}},
                ],
            },
        },
    ],
}


@pytest.fixture(autouse=True)
def setup(engine):
    insert_one(engine, "general.users", USER)


@pytest.mark.parametrize(
    "data,expected",
    [
        pytest.param(SIMPLE_TELEGRAM_GROUP, EXPECTED_SIMPLE_TELEGRAM_GROUP, id="simple"),
        pytest.param(
            FORMATTED_TELEGRAM_GROUP,
            {"chat_users": 1, "chats": 1, "messages": ["the site or print() quoted", "rich text"]},
            id="formatted-service-unsupported-rich",
        ),
    ],
)
def test_load_save_telegram_group(data, expected, loop, aengine, engine, monkeypatch):
    from polarsen.db.chat import TelegramGroup

    monkeypatch.setattr("polarsen.db.chat.MESSAGES_BATCH_SIZE", 2)
    group = TelegramGroup.load(json.dumps(data).encode())

    loop.run_until_complete(group.save(aengine, created_by=USER["id"]))
    chat_users_db = fetch_all(engine, "SELECT * FROM general.chat_users")
    assert len(chat_users_db) == expected["chat_users"]
    chats_db = fetch_all(engine, "SELECT * FROM general.chats")
    assert len(chats_db) == expected["chats"]
    messages_db = fetch_all(engine, "SELECT message FROM general.chat_messages ORDER BY sent_at")
    assert [m["message"] for m in messages_db] == expected["messages"]


FAILED = {"status": "failed", "attempts": 5, "retry_after": None}
REQUEUE_CHATS = {
    "keyed": (True, False, FAILED),
    "keyless": (False, False, FAILED),
    "quarantined": (True, True, FAILED),
    "done": (True, False, {"status": "done"}),
    "processing": (True, False, {"status": "processing", "attempts": 4}),
    "backed-off": (True, False, {"status": "error", "attempts": 2, "retry_after": "2099-01-01T00:00:00Z"}),
    "waiting": (True, False, None),
}


@pytest.mark.parametrize(
    "apply,target,requeued",
    [
        pytest.param(False, None, ["keyed", "keyless"], id="report-only"),
        pytest.param(True, None, ["keyed", "keyless"], id="all"),
        pytest.param(True, "keyless", ["keyless"], id="one-chat"),
        pytest.param(True, "quarantined", [], id="quarantined-chat"),
        pytest.param(True, "processing", [], id="processing-chat"),
    ],
)
def test_requeue_failed_command(apply, target, requeued, loop, engine, capsys):
    from polarsen.cli.db import _requeue_failed

    keyed, keyless = gen_user(api_keys={"mistral": "sk-secret"}), gen_user(api_keys={"mistral": "  "})
    chats = {
        label: gen_chat(created_by=(keyed if has_key else keyless)["id"], quarantined=quarantined, meta=meta)
        for label, (has_key, quarantined, meta) in REQUEUE_CHATS.items()
    }
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [keyed, keyless])
        insert_many(cur, "general.chats", list(chats.values()))
    engine.commit()

    def run() -> str:
        loop.run_until_complete(_requeue_failed(pg_url=PG_URL, apply=apply, chat_id=target and chats[target]["id"]))
        return capsys.readouterr().out

    output = run()
    ids = sorted(chats[label]["id"] for label in requeued)
    listed = f": {len(ids)}" + (f" (chat ids: {', '.join(map(str, ids))})" if ids else "")
    assert f"{'Requeued' if apply else 'Would requeue'}{listed}\n" in output
    waiting = int("keyless" in requeued)
    assert f"save an AI key: {waiting}" in output
    assert not any(secret in output for secret in ("sk-secret", *(c["name"] for c in chats.values())))

    expected = {c["id"]: c["meta"] for c in chats.values()}
    if apply:
        expected |= {chat_id: {} for chat_id in ids}
    stored = {c["id"]: c["meta"] for c in fetch_all(engine, "SELECT id, meta FROM general.chats")}
    assert stored == expected

    second = run()
    assert ("Requeued: 0\n" if apply else output) in second


def test_retry_failed_needs_a_scope(loop, aengine):
    from polarsen.db.chat import DbChat

    with pytest.raises(ValueError, match="created_by or chat_ids"):
        loop.run_until_complete(DbChat.retry_failed(aengine))
