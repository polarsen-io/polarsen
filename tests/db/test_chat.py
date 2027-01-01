import datetime as dt
import json
from contextlib import nullcontext

import pytest
from tracktolib.pg_sync import fetch_all, insert_many, insert_one

from polarsen.sources.base import ArchiveError, ArchiveMessage, ChatExport, ChatRef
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


@pytest.mark.parametrize(
    "status,new_message,expected",
    [
        pytest.param("done", True, None, id="indexed-chat-waits-again"),
        pytest.param("done", False, "done", id="same-export-changes-nothing"),
        pytest.param("processing", True, None, id="arrived-while-indexing"),
        pytest.param("processing", False, "done", id="same-export-while-indexing"),
        pytest.param("failed", True, "failed", id="failed-chat-stays-failed"),
    ],
)
def test_reimport_requeues_chat_with_new_messages(status, new_message, expected, loop, aengine, engine):
    from polarsen.db.chat import DbChat, TelegramGroup

    def save(export: dict) -> int:
        group = TelegramGroup.load(json.dumps(export).encode())
        return loop.run_until_complete(group.save(aengine, created_by=USER["id"]))

    def stored_status() -> str | None:
        (row,) = fetch_all(engine, "SELECT meta ->> 'status' AS status FROM general.chats")
        engine.commit()
        return row["status"]

    export = gen_telegram_group()
    messages = export["messages"]
    chat_id = save({**export, "messages": messages[:-1]})
    with engine.cursor() as cur:
        cur.execute("UPDATE general.chats SET meta = jsonb_build_object('status', %s::text)", [status])
    engine.commit()

    save(export if new_message else {**export, "messages": messages[:-1]})
    if status == "processing":
        assert stored_status() == "processing"
        loop.run_until_complete(DbChat.set_processing_done(aengine, [chat_id]))
    assert stored_status() == expected

    # The next run ends normally
    loop.run_until_complete(DbChat.set_is_processing(aengine, [chat_id]))
    loop.run_until_complete(DbChat.set_processing_done(aengine, [chat_id]))
    assert stored_status() == "done"


@pytest.mark.parametrize(
    "stored,new,expected",
    [
        pytest.param(
            ["01-01 Ann: a", "01-01 Bob: b", "01-02 Ann: c"],
            ["01-01 Ann: a", "01-01 Bob: b", "02-01 Ann: c", "02-13 Bob: d"],
            pytest.raises(ArchiveError, match="shares too few messages"),
            id="dates-read-in-the-other-order",
        ),
        pytest.param(
            ["01-02 Ann: a", "01-03 Bob: b"],
            ["01-02 Ann: a", "01-03 Bob: b", "01-03 Ann: c", "01-03 Bob: d", "01-03 Ann: e"],
            nullcontext(5),
            id="new-messages-in-the-last-minute",
        ),
        pytest.param(
            ["02-03 Ann: a", "02-03 Ann: b", "03-02 Ann: c", "02-03 Bob: d", "03-02 Bob: e"],
            ["02-03 Ann: a", "02-03 Ann: b", "03-02 Ann: c", "02-03 Rob: d", "03-02 Rob: e"],
            nullcontext(7),
            id="renamed-contact",
        ),
    ],
)
def test_newer_export_of_a_chat_without_id(stored, new, expected, loop, aengine, engine):
    """A longer export is added to the chat, unless it reads the dates of the stored messages differently."""
    from polarsen.db.chat import save_chat_export

    def save(lines: list[str], second: int) -> None:
        messages = [
            # "month-day sender: text", all in the same minute of the day
            ArchiveMessage(
                code=line,
                sent_at=dt.datetime(2024, int(line[:2]), int(line[3:5]), 10, 0, second),
                sender_code=line[6:9],
                sender_name=line[6:9],
                text=line[11:],
            )
            for line in lines
        ]
        export = ChatExport(ref=ChatRef("family", "Family", stable_code=False), messages=messages)
        loop.run_until_complete(save_chat_export(aengine, export, created_by=USER["id"], chat_type_id=1))

    # Android exports have no seconds, iPhone ones do
    save(stored, second=0)
    with expected as nb_messages:
        save(new, second=42)
        assert len(fetch_all(engine, "SELECT id FROM general.chat_messages")) == nb_messages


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
