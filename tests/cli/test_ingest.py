import asyncio
import copy
import datetime as dt
import io
import json
import os

import asyncpg
import pytest
from minio import Minio
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen import env, sources
from polarsen.sources.base import ArchiveMessage, ChatExport, ChatRef
from polarsen.db.chat import check_access_to_chat
from tests.conftest import PG_URL
from tests.data.db import (
    gen_chat_upload,
    gen_telegram_group,
    gen_user,
    load_chat_types,
)
from tests.data.slack import gen_slack_export, make_zip, slack_message
from tests.data.utils import Fake


@pytest.fixture
def upload_bucket(minio_client: Minio) -> str:
    bucket = os.getenv("CHAT_UPLOADS_S3_BUCKET", "test-bucket")
    os.environ["CHAT_UPLOADS_S3_BUCKET"] = bucket
    env.CHAT_UPLOADS_S3_BUCKET = bucket
    if not minio_client.bucket_exists(bucket):
        minio_client.make_bucket(bucket)
    return bucket


def _put_json(minio_client: Minio, bucket: str, path: str, payload: dict) -> None:
    content = json.dumps(payload).encode()
    minio_client.put_object(bucket, path, io.BytesIO(content), len(content))


def _put_bytes(minio_client: Minio, bucket: str, path: str, content: bytes) -> None:
    minio_client.put_object(bucket, path, io.BytesIO(content), len(content))


def test_process_uploads_isolates_duplicate_telegram_groups_across_owners(
    engine, minio_client: Minio, upload_bucket, loop
):
    """Two owners importing the exact same Telegram group get fully isolated archives, senders, and reply chains."""
    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"owner-{Fake.id()}")
    other = gen_user(telegram_id=f"other-{Fake.id()}")

    base_group = gen_telegram_group()
    # Add a 2nd-level reply (msg1 <- msg3 <- msg4) and make `other` match a participant in the export
    msg1_id = base_group["messages"][0]["id"]
    msg3_id = base_group["messages"][2]["id"]
    other["telegram_id"] = base_group["messages"][2]["from_id"]
    msg4_id = Fake.id()
    base_group["messages"].append(
        {
            "id": msg4_id,
            "type": "message",
            "date": "2022-01-30T12:00:00",
            "date_unixtime": "1643544000",
            "from": base_group["messages"][0]["from"],
            "from_id": base_group["messages"][0]["from_id"],
            "reply_to_message_id": msg3_id,
            "text": "chained reply",
            "text_entities": [{"type": "plain", "text": "chained reply"}],
        }
    )

    owner_group = copy.deepcopy(base_group)
    other_group = copy.deepcopy(base_group)
    owner_group["messages"][0]["text"] = "owner private msg1"
    other_group["messages"][0]["text"] = "other private msg1"

    owner_upload = gen_chat_upload(user_id=owner["id"], chat_type_id=chat_types["telegram"]["id"])
    other_upload = gen_chat_upload(user_id=other["id"], chat_type_id=chat_types["telegram"]["id"])
    owner_upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 0)
    other_upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 1)

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chat_uploads", [owner_upload, other_upload])
    engine.commit()
    _put_json(minio_client, upload_bucket, owner_upload["file_path"], owner_group)
    _put_json(minio_client, upload_bucket, other_upload["file_path"], other_group)

    pg_kwargs = {
        "database": os.environ["PG_DATABASE"],
        "user": os.environ["PG_USER"],
        "password": os.environ["PG_PASSWORD"],
        "host": os.environ["PG_HOST"],
        "port": 5432,
    }

    async def run():
        import niquests
        from polarsen.cli.ingest import process_uploads
        from polarsen.s3_utils import get_s3_client

        conn_a = await asyncpg.connect(**pg_kwargs)
        conn_b = await asyncpg.connect(**pg_kwargs)

        async def worker(conn):
            async with niquests.AsyncSession() as session:
                with get_s3_client() as s3:
                    return await process_uploads(session, conn, s3, limit=1)

        try:
            res_a, res_b = await asyncio.gather(worker(conn_a), worker(conn_b))
            chats = await conn_a.fetch("SELECT id, created_by FROM general.chats ORDER BY id")
            by_owner = {r["created_by"]: r["id"] for r in chats}
            access = {
                "owner_own": await check_access_to_chat(conn_a, by_owner[owner["id"]], owner["id"]),
                "owner_other": await check_access_to_chat(conn_a, by_owner[other["id"]], owner["id"]),
                "other_own": await check_access_to_chat(conn_a, by_owner[other["id"]], other["id"]),
                "other_owner": await check_access_to_chat(conn_a, by_owner[owner["id"]], other["id"]),
            }
            return res_a, res_b, by_owner, access
        finally:
            await conn_a.close()
            await conn_b.close()

    res_a, res_b, by_owner, access = loop.run_until_complete(run())
    assert len(res_a) == 1 and len(res_b) == 1
    assert set(by_owner) == {owner["id"], other["id"]}
    assert by_owner[owner["id"]] != by_owner[other["id"]]
    assert access == {"owner_own": True, "owner_other": False, "other_own": True, "other_owner": False}

    # Verify strict per-archive message, sender, user_chats, and reply-chain isolation
    for user_id, expected_msg1 in ((owner["id"], "owner private msg1"), (other["id"], "other private msg1")):
        cid = by_owner[user_id]
        msgs = {
            r["internal_code"]: r
            for r in fetch_all(
                engine,
                "SELECT id, internal_code, message, reply_to_id, chat_id FROM general.chat_messages WHERE chat_id = %s",
                cid,
            )
        }
        assert len(msgs) == 4
        assert msgs[str(msg1_id)]["message"] == expected_msg1
        assert msgs[str(msg3_id)]["reply_to_id"] == msgs[str(msg1_id)]["id"]
        assert msgs[str(msg4_id)]["reply_to_id"] == msgs[str(msg3_id)]["id"]
        uc = fetch_all(engine, "SELECT user_id FROM general.user_chats WHERE chat_id = %s", cid)
        assert {r["user_id"] for r in uc} == {user_id}


def test_process_uploads_reimport_for_same_owner_appends_and_links_replies(
    engine, minio_client: Minio, upload_bucket, loop, aengine
):
    """Re-importing for the same owner resolves out-of-order replies and breaks reply cycles."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.s3_utils import get_s3_client

    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"owner-{Fake.id()}")
    group_v1 = gen_telegram_group()
    group_v2 = copy.deepcopy(group_v1)
    first_msg_id = group_v1["messages"][0]["id"]
    late_parent_id = Fake.id()
    early_child_id = Fake.id()
    cycle_a_id = Fake.id()
    cycle_b_id = Fake.id()
    # Child arrives in upload 1 before its parent arrives in upload 2; cycle A <-> B arrives in upload 2
    group_v1["messages"].append(
        {
            "id": early_child_id,
            "type": "message",
            "date": "2022-01-31T12:00:00",
            "date_unixtime": "1643630400",
            "from": group_v1["messages"][0]["from"],
            "from_id": group_v1["messages"][0]["from_id"],
            "reply_to_message_id": late_parent_id,
            "text": "child before parent",
            "text_entities": [{"type": "plain", "text": "child before parent"}],
        }
    )
    group_v2["messages"] = [
        {
            "id": late_parent_id,
            "type": "message",
            "date": "2022-02-01T12:00:00",
            "date_unixtime": "1643716800",
            "from": group_v1["messages"][0]["from"],
            "from_id": group_v1["messages"][0]["from_id"],
            "reply_to_message_id": first_msg_id,
            "text": "late parent",
            "text_entities": [{"type": "plain", "text": "late parent"}],
        },
        {
            "id": cycle_a_id,
            "type": "message",
            "date": "2022-02-01T12:01:00",
            "date_unixtime": "1643716860",
            "from": group_v1["messages"][0]["from"],
            "from_id": group_v1["messages"][0]["from_id"],
            "reply_to_message_id": cycle_b_id,
            "text": "cycle a",
            "text_entities": [{"type": "plain", "text": "cycle a"}],
        },
        {
            "id": cycle_b_id,
            "type": "message",
            "date": "2022-02-01T12:02:00",
            "date_unixtime": "1643716920",
            "from": group_v1["messages"][0]["from"],
            "from_id": group_v1["messages"][0]["from_id"],
            "reply_to_message_id": cycle_a_id,
            "text": "cycle b",
            "text_entities": [{"type": "plain", "text": "cycle b"}],
        },
    ]

    u1 = gen_chat_upload(user_id=owner["id"], chat_type_id=chat_types["telegram"]["id"])
    u2 = gen_chat_upload(user_id=owner["id"], chat_type_id=chat_types["telegram"]["id"])
    u1["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 0)
    u2["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 1)

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner])
        insert_many(cur, "general.chat_uploads", [u1, u2])
    engine.commit()
    _put_json(minio_client, upload_bucket, u1["file_path"], group_v1)
    _put_json(minio_client, upload_bucket, u2["file_path"], group_v2)

    async def run():
        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, aengine, s3)

    chat_ids = loop.run_until_complete(run())
    assert len(chat_ids) == 2 and chat_ids[0] == chat_ids[1]
    cid = chat_ids[0]
    msgs = {
        r["internal_code"]: r
        for r in fetch_all(
            engine, "SELECT id, internal_code, reply_to_id FROM general.chat_messages WHERE chat_id = %s", cid
        )
    }
    assert len(msgs) == 7
    assert msgs[str(late_parent_id)]["reply_to_id"] == msgs[str(first_msg_id)]["id"]
    assert msgs[str(early_child_id)]["reply_to_id"] == msgs[str(late_parent_id)]["id"]
    assert msgs[str(cycle_a_id)]["reply_to_id"] is None and msgs[str(cycle_b_id)]["reply_to_id"] is None


def _export(*senders: dict, name: str | None = "Test Group") -> dict:
    """Telegram export whose i-th message has id i and the given sender fields."""
    message = {"type": "message", "date": "2022-01-23T12:00:00", "text": "hi", "text_entities": []}
    messages = [{**message, "id": i, **sender} for i, sender in enumerate(senders, 1)]
    return {"name": name, "id": 42, "type": "private_group", "messages": messages}


ALICE = {"from": "Alice", "from_id": "user1"}
BOB = {"from": "Bob", "from_id": "user2"}
GONE_1 = {"from": None, "from_id": "user1"}
GONE_2 = {"from": None, "from_id": "user2"}


@pytest.mark.parametrize(
    "exports,expected_chat,expected_senders",
    [
        pytest.param(
            [_export(GONE_1, GONE_1, GONE_2)],
            "Test Group",
            [("user1", ""), ("user1", ""), ("user2", "")],
            id="deleted-accounts",
        ),
        pytest.param([_export({"from_id": "user1"})], "Test Group", [("user1", "")], id="missing-from"),
        pytest.param([_export(ALICE, {})], "Test Group", [("user1", "Alice")], id="missing-from-id-skipped"),
        pytest.param(
            [_export({"from": "News", "from_id": "channel7"})], "Test Group", [("channel7", "News")], id="channel-post"
        ),
        pytest.param(
            [_export(ALICE, GONE_1)],
            "Test Group",
            [("user1", "Alice"), ("user1", "Alice")],
            id="name-kept-within-export",
        ),
        pytest.param([_export(GONE_1, name=None)], "Deleted account", [("user1", "")], id="deleted-private-chat"),
        pytest.param(
            [_export(ALICE, BOB), _export(GONE_1, BOB, name=None)],
            "Test Group",
            [("user1", "Alice"), ("user2", "Bob")],
            id="reimport-keeps-known-names",
        ),
    ],
)
def test_process_uploads_unnamed_senders(
    engine, minio_client: Minio, upload_bucket, loop, aengine, exports, expected_chat, expected_senders
):
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.s3_utils import get_s3_client

    telegram_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    user = gen_user()
    uploads = [gen_chat_upload(user_id=user["id"], chat_type_id=telegram_id) for _ in exports]
    for i, upload in enumerate(uploads):
        upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, i)
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chat_uploads", uploads)
    engine.commit()
    for upload, export in zip(uploads, exports):
        _put_json(minio_client, upload_bucket, upload["file_path"], export)

    async def run():
        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, aengine, s3)

    assert len(loop.run_until_complete(run())) == len(exports)
    assert [r["name"] for r in fetch_all(engine, "SELECT name FROM general.chats")] == [expected_chat]
    rows = fetch_all(
        engine,
        """
        SELECT cu.internal_code, cu.username
        FROM general.chat_messages cm
        JOIN general.chat_users cu ON cu.id = cm.chat_user_id
        ORDER BY cm.internal_code
        """,
    )
    assert [(r["internal_code"], r["username"]) for r in rows] == expected_senders


def test_reimport_after_quarantine_creates_fresh_archive(engine, minio_client: Minio, upload_bucket, loop, aengine):
    """Owner of a quarantined archive can re-upload the same export bytes into a new clean archive."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.s3_utils import get_s3_client
    from tests.data.db import gen_chat

    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"user{Fake.id()}")
    group = gen_telegram_group()
    quarantined = gen_chat(created_by=owner["id"], quarantined=True)
    quarantined["internal_code"] = str(group["id"])
    old_upload = gen_chat_upload(
        user_id=owner["id"], chat_type_id=chat_types["telegram"]["id"], chat_id=quarantined["id"]
    )
    old_upload["processed_at"] = dt.datetime(2024, 1, 1, 10, 0, 0)
    new_upload = gen_chat_upload(user_id=owner["id"], chat_type_id=chat_types["telegram"]["id"])
    new_upload["md5"] = old_upload["md5"]

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner])
        insert_many(cur, "general.chats", [quarantined])
        insert_many(
            cur, "general.chat_uploads", [{**old_upload, "superseded": True}, {**new_upload, "superseded": False}]
        )
    engine.commit()
    _put_json(minio_client, upload_bucket, new_upload["file_path"], group)

    async def run():
        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, aengine, s3)

    chat_ids = loop.run_until_complete(run())
    assert len(chat_ids) == 1 and chat_ids[0] != quarantined["id"]
    rows = fetch_all(engine, "SELECT id, quarantined FROM general.chats WHERE created_by = %s ORDER BY id", owner["id"])
    assert {r["id"]: r["quarantined"] for r in rows} == {quarantined["id"]: True, chat_ids[0]: False}


@pytest.mark.parametrize(
    "failure_mode,max_retries,passes,expected_errors",
    [
        pytest.param("missing-s3-object", 2, 3, 2, id="missing-s3-stops-at-cap"),
        pytest.param("db-savepoint-rollback", 5, 1, 1, id="db-failure-rolls-back-savepoint"),
        pytest.param("unencodable-text", 5, 2, 5, id="malformed-json-is-not-retried"),
        pytest.param("no-sender", 5, 1, 1, id="no-message-with-a-sender"),
        pytest.param("no-date", 5, 1, 1, id="message-without-a-date"),
        pytest.param("stuck", 5, 1, 1, id="stuck-upload-times-out"),
        pytest.param("slack-broken-day-file", 5, 2, 5, id="unreadable-slack-export-saves-no-chat-and-is-not-retried"),
    ],
)
def test_process_uploads_isolates_failures_and_caps_retries(
    engine,
    minio_client: Minio,
    upload_bucket,
    loop,
    monkeypatch,
    caplog,
    failure_mode,
    max_retries,
    passes,
    expected_errors,
):
    """Regression #24: failing uploads do not block siblings, roll back savepoints, and stop at retry cap."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.pg import get_conn
    from polarsen.s3_utils import get_s3_client
    from tests.conftest import PG_URL

    telegram_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    user = gen_user()
    good_group = gen_telegram_group()
    bad = gen_chat_upload(user_id=user["id"], chat_type_id=telegram_id)
    good = gen_chat_upload(user_id=user["id"], chat_type_id=telegram_id)
    bad["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 0, tzinfo=dt.timezone.utc)
    good["created_at"] = dt.datetime(2024, 1, 1, 10, 0, 1, tzinfo=dt.timezone.utc)

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chat_uploads", [bad, good])
    engine.commit()

    _put_json(minio_client, upload_bucket, good["file_path"], good_group)
    bad_group = gen_telegram_group()
    if failure_mode == "unencodable-text":
        bad_text = "xxxx\ud800"
        bad_group["messages"][0]["text"] = bad_text
        bad_group["messages"][0]["text_entities"] = [{"type": "plain", "text": bad_text}]
        _put_json(minio_client, upload_bucket, bad["file_path"], bad_group)
    elif failure_mode == "db-savepoint-rollback":
        # An over-long message is cut when saved, so an over-long sender name forces the database failure
        for msg in bad_group["messages"]:
            msg["from"] = "x" * 1000
        _put_json(minio_client, upload_bucket, bad["file_path"], bad_group)
    elif failure_mode in ("no-sender", "no-date"):
        for msg in bad_group["messages"]:
            del msg["from_id" if failure_mode == "no-sender" else "date"]
        _put_json(minio_client, upload_bucket, bad["file_path"], bad_group)

    elif failure_mode == "stuck":
        _put_json(minio_client, upload_bucket, bad["file_path"], bad_group)

        async def _stuck_lock(_conn, internal_code, **_):
            if internal_code == str(bad_group["id"]):
                await asyncio.sleep(60)

        monkeypatch.setattr("polarsen.db.chat.DbChat.lock_import", _stuck_lock)
        monkeypatch.setattr("polarsen.cli.ingest.UPLOAD_TIMEOUT", 2)

    elif failure_mode == "slack-broken-day-file":
        # #general is saved first, then the broken day of #random must roll it back
        broken = make_zip(gen_slack_export({"random/2024-01-02.json": b"[{"}))
        _put_bytes(minio_client, upload_bucket, bad["file_path"], broken)
        slack_id = load_chat_types(engine, as_dict=True)["slack"]["id"]
        with engine.cursor() as cur:
            cur.execute(
                "UPDATE general.chat_uploads SET chat_type_id = %s, chat_codes = %s WHERE id = %s",
                (slack_id, ["C1", "C2"], bad["id"]),
            )
        engine.commit()

    monkeypatch.setattr("polarsen.cli.ingest.env.MAX_INGESTION_RETRIES", max_retries)

    async def _run_once():
        async with get_conn(PG_URL) as conn, niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, conn, s3)

    results = [loop.run_until_complete(_run_once()) for _ in range(passes)]
    assert len(results[0]) == 1 and all(r == [] for r in results[1:])
    # asyncpg quotes the rejected row or argument, message text included
    expected_log = {
        "missing-s3-object": "Failed to process",
        "db-savepoint-rollback": "violates check constraint",
        "unencodable-text": "unreadable export",
        "no-sender": "no message with a sender",
        "no-date": "has no date",
        "stuck": "TimeoutError",
        "slack-broken-day-file": "unreadable export",
    }[failure_mode]
    assert expected_log in caplog.text and "xxxx" not in caplog.text
    assert bad["file_path"] not in caplog.text and "random" not in caplog.text

    uploads = {
        r["id"]: r
        for r in fetch_all(
            engine, "SELECT id, processed_at, error_count, error_at, error_message FROM general.chat_uploads"
        )
    }
    if failure_mode == "slack-broken-day-file":
        assert uploads[bad["id"]]["error_message"] == "'random/2024-01-02.json' is not valid JSON"
    assert uploads[good["id"]]["processed_at"] is not None and uploads[good["id"]]["error_count"] == 0
    assert uploads[bad["id"]]["processed_at"] is None and uploads[bad["id"]]["error_count"] == expected_errors
    assert len(fetch_all(engine, "SELECT id FROM general.chats")) == 1
    assert len(fetch_all(engine, "SELECT id FROM general.chat_messages")) == 3


@pytest.fixture
def two_uploads(engine, minio_client: Minio, upload_bucket):
    """An older and a newer valid pending upload."""
    telegram_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    user = gen_user()
    uploads = [gen_chat_upload(user_id=user["id"], chat_type_id=telegram_id) for _ in range(2)]
    for i, upload in enumerate(uploads):
        upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, i)
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user])
        insert_many(cur, "general.chat_uploads", uploads)
    engine.commit()
    for upload in uploads:
        _put_json(minio_client, upload_bucket, upload["file_path"], gen_telegram_group())
    return uploads


class WorkerKilled(BaseException):
    """Stands for a SIGKILL: no handler runs and the connection drops."""


@pytest.mark.parametrize(
    "grace,passes,expected_error_count,expected_claimed",
    [
        pytest.param(dt.timedelta(0), 4, 2, False, id="counted-up-to-the-cap"),
        pytest.param(dt.timedelta(minutes=1), 2, 0, True, id="recent-claim-left-alone"),
    ],
)
def test_upload_killing_its_worker_does_not_block_others(
    engine, two_uploads, loop, monkeypatch, grace, passes, expected_error_count, expected_claimed
):
    import niquests
    from polarsen.cli import ingest
    from polarsen.s3_utils import get_s3_client

    killer, good = two_uploads
    monkeypatch.setattr("polarsen.db.chat.CLAIM_GRACE", grace)
    mark_processed = ingest.ChatUpload.mark_processed

    async def _mark_processed(conn, upload_id, chat_ids):
        if upload_id == killer["id"]:
            conn.terminate()
            raise WorkerKilled
        await mark_processed(conn, upload_id=upload_id, chat_ids=chat_ids)

    monkeypatch.setattr(ingest.ChatUpload, "mark_processed", _mark_processed)

    async def run_worker():
        conn = await asyncpg.connect(PG_URL)
        try:
            async with niquests.AsyncSession() as session:
                with get_s3_client() as s3:
                    await ingest.process_uploads(session, conn, s3, limit=1, max_retries=2)
        except (WorkerKilled, asyncpg.InterfaceError):
            pass
        finally:
            conn.terminate()

    for _ in range(passes):
        loop.run_until_complete(run_worker())

    uploads = {r["id"]: r for r in fetch_all(engine, "SELECT * FROM general.chat_uploads")}
    assert uploads[good["id"]]["processed_at"] is not None and uploads[good["id"]]["error_count"] == 0
    assert uploads[killer["id"]]["processed_at"] is None
    assert uploads[killer["id"]]["error_count"] == expected_error_count
    assert (uploads[killer["id"]]["claimed_at"] is not None) == expected_claimed
    assert len(fetch_all(engine, "SELECT id FROM general.chats")) == 1


def test_running_upload_is_not_abandoned(two_uploads, loop, monkeypatch):
    """Neither a slow worker's lock nor its claim can be taken over."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.db.chat import ChatUpload
    from polarsen.s3_utils import get_s3_client

    monkeypatch.setattr("polarsen.db.chat.CLAIM_GRACE", dt.timedelta(0))

    async def run():
        slow, other = await asyncpg.connect(PG_URL), await asyncpg.connect(PG_URL)
        try:
            upload = await ChatUpload.claim(slow, max_retries=2)
            assert upload is not None and upload["id"] == two_uploads[0]["id"]
            async with slow.transaction():
                assert await ChatUpload.lock_claim(slow, upload["id"], upload["claimed_at"])
                assert await ChatUpload.fail_abandoned(other) == []
                assert not await ChatUpload.lock_claim(other, upload["id"], upload["claimed_at"])
                with get_s3_client() as s3, pytest.raises(RuntimeError, match="outside a transaction"):
                    await process_uploads(niquests.AsyncSession(), slow, s3)
            assert await ChatUpload.fail_abandoned(other) == [upload["id"]]
        finally:
            await slow.close()
            await other.close()

    loop.run_until_complete(run())


@pytest.mark.parametrize(
    "error_counts,expected",
    [
        pytest.param((0, 0), [0, 1], id="new-ones-run-together"),
        pytest.param((1, 0), [0], id="new-one-waits-for-the-retry"),
        pytest.param((0, 1), [0], id="retry-waits-for-the-new-one"),
        pytest.param((1, 1), [0], id="retries-one-at-a-time"),
    ],
)
def test_failed_upload_is_retried_alone(engine, two_uploads, loop, error_counts, expected):
    from polarsen.db.chat import ChatUpload

    with engine.cursor() as cur:
        for upload, error_count in zip(two_uploads, error_counts):
            cur.execute("UPDATE general.chat_uploads SET error_count = %s WHERE id = %s", (error_count, upload["id"]))
    engine.commit()

    async def run():
        conns = [await asyncpg.connect(PG_URL) for _ in range(2)]
        try:
            return await asyncio.gather(*(ChatUpload.claim(conn, max_retries=2) for conn in conns))
        finally:
            for conn in conns:
                await conn.close()

    claimed = [r["id"] for r in loop.run_until_complete(run()) if r is not None]
    assert sorted(claimed) == sorted(two_uploads[i]["id"] for i in expected)


def test_process_uploads_slack_reimport_and_owner_isolation(engine, minio_client: Minio, upload_bucket, loop, aengine):
    """Only the chosen Slack channels are imported, a newer export adds messages once, and owners stay isolated."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.s3_utils import get_s3_client

    slack_id = load_chat_types(engine, as_dict=True)["slack"]["id"]
    owner, other = gen_user(), gen_user()
    export_v1 = make_zip(gen_slack_export())
    export_v2 = make_zip(
        gen_slack_export({"general/2024-01-03.json": [slack_message("1704276000.000600", "Late answer", user="U2")]})
    )
    uploads = []
    for idx, (user, export, codes) in enumerate(
        ((owner, export_v1, ["C1", "D1"]), (other, export_v1, ["C1"]), (owner, export_v2, ["C1"]))
    ):
        upload = gen_chat_upload(user_id=user["id"], chat_type_id=slack_id)
        upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, idx)
        uploads.append({**upload, "chat_codes": codes})
        _put_bytes(minio_client, upload_bucket, upload["file_path"], export)
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chat_uploads", uploads)
    engine.commit()

    async def run():
        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                await process_uploads(session, aengine, s3)
        chats = await aengine.fetch("SELECT id, created_by, internal_code FROM general.chats")
        ids = {(r["created_by"], r["internal_code"]): r["id"] for r in chats}
        access = [await check_access_to_chat(aengine, chat_id, other["id"]) for chat_id in ids.values()]
        return ids, access

    chat_ids, other_access = loop.run_until_complete(run())
    # #random was not chosen by anyone
    assert set(chat_ids) == {(owner["id"], "C1"), (owner["id"], "D1"), (other["id"], "C1")}
    assert sorted(other_access) == [False, False, True]

    messages = fetch_all(
        engine,
        """
        SELECT cm.chat_id, cm.internal_code, cm.sent_at, cm.reply_to_id, cm.id, cu.username
        FROM general.chat_messages cm
        JOIN general.chat_users cu ON cu.id = cm.chat_user_id
        ORDER BY cm.sent_at
        """,
    )
    owner_general = [m for m in messages if m["chat_id"] == chat_ids[(owner["id"], "C1")]]
    assert [m["internal_code"] for m in owner_general] == [
        "1704103200.000100",
        "1704103260.000200",
        "1704189600.000300",
        "1704276000.000600",
    ]
    assert owner_general[0]["sent_at"] == dt.datetime(2024, 1, 1, 10, 0, 0, 100, tzinfo=dt.UTC)
    assert owner_general[1]["reply_to_id"] == owner_general[0]["id"]
    assert [m["username"] for m in owner_general] == ["ali", "Bob Stone", "ali", "Bob Stone"]
    assert len([m for m in messages if m["chat_id"] == chat_ids[(other["id"], "C1")]]) == 3
    assert len([m for m in messages if m["chat_id"] == chat_ids[(owner["id"], "D1")]]) == 1

    links = fetch_all(engine, "SELECT upload_id, chat_id FROM general.chat_upload_chats")
    assert {(r["upload_id"], r["chat_id"]) for r in links} == {
        (uploads[0]["id"], chat_ids[(owner["id"], "C1")]),
        (uploads[0]["id"], chat_ids[(owner["id"], "D1")]),
        (uploads[1]["id"], chat_ids[(other["id"], "C1")]),
        (uploads[2]["id"], chat_ids[(owner["id"], "C1")]),
    }
    single = {r["id"]: r["chat_id"] for r in fetch_all(engine, "SELECT id, chat_id FROM general.chat_uploads")}
    # chat_id is only set for an upload that produced one chat
    assert single == {
        uploads[0]["id"]: None,
        uploads[1]["id"]: chat_ids[(other["id"], "C1")],
        uploads[2]["id"]: chat_ids[(owner["id"], "C1")],
    }


class _NamedChatSource:
    """Fake reader of a source whose chat code comes from the chat name, like a WhatsApp export."""

    def list_chats(self, data: bytes, filename: str) -> list[ChatRef]:
        return [ChatRef(code="family", name="Family", stable_code=False)]

    def load(self, data: bytes, filename: str, *, codes=None):
        yield ChatExport(
            ref=ChatRef(code="family", name="Fam\x00ily", stable_code=False),
            messages=[
                ArchiveMessage(
                    code=code,
                    # One message a day, dated by the digit of its code
                    sent_at=dt.datetime(2024, 1, int(code[1:]), tzinfo=dt.UTC),
                    sender_code="mum",
                    sender_name="Mu\x00m",
                    text=text,
                )
                for code, text in json.loads(data)
            ],
        )


def test_process_uploads_cleans_messages_and_refuses_another_chat_with_the_same_name(
    engine, minio_client: Minio, upload_bucket, loop, aengine, monkeypatch
):
    """NUL characters and over-long messages never fail an upload; a namesake chat is refused, not merged."""
    import niquests
    from polarsen.cli.ingest import process_uploads
    from polarsen.s3_utils import get_s3_client

    monkeypatch.setitem(sources.SOURCES, "whatsapp", _NamedChatSource())
    monkeypatch.setattr("polarsen.cli.ingest.env.MAX_INGESTION_RETRIES", 5)
    whatsapp_id = load_chat_types(engine, as_dict=True)["whatsapp"]["id"]
    owner = gen_user()
    exports = [
        [["m1", "hel\x00lo"], ["m2", "y" * 50_000]],
        [["m1", "hello"], ["m2", "y" * 50_000], ["m3", "newer export of the same chat"], ["m4", "ok"]],
        # Another family with a short message in common, then with half of them
        [["m4", "ok"], ["x5", "another chat"]],
        [["m1", "hello"], ["x2", "another chat"], ["x3", "that is also named Family"], ["m4", "ok"]],
        # Holds all that is stored of its two days, and as many unknown messages
        [["m1", "hello"], ["x1", "unknown"], ["m2", "y"], ["x2", "unknown"]],
    ]
    uploads = []
    for idx, export in enumerate(exports):
        upload = gen_chat_upload(user_id=owner["id"], chat_type_id=whatsapp_id)
        upload["created_at"] = dt.datetime(2024, 1, 1, 10, 0, idx)
        uploads.append(upload)
        _put_bytes(minio_client, upload_bucket, upload["file_path"], json.dumps(export).encode())
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner])
        insert_many(cur, "general.chat_uploads", uploads)
    engine.commit()

    async def run():
        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, aengine, s3)

    chat_ids = loop.run_until_complete(run())
    assert len(set(chat_ids)) == 1 and len(chat_ids) == 2

    chats = fetch_all(engine, "SELECT name FROM general.chats")
    assert [c["name"] for c in chats] == ["Family"]
    assert [u["username"] for u in fetch_all(engine, "SELECT username FROM general.chat_users")] == ["Mum"]
    messages = {
        m["internal_code"]: m["message"]
        for m in fetch_all(engine, "SELECT internal_code, message FROM general.chat_messages")
    }
    assert messages == {"m1": "hello", "m2": "y" * 40_000, "m3": "newer export of the same chat", "m4": "ok"}

    rows = fetch_all(engine, "SELECT id, processed_at, error_count, error_message FROM general.chat_uploads")
    by_id = {r["id"]: r for r in rows}
    assert all(by_id[u["id"]]["processed_at"] is not None for u in uploads[:2])
    for upload in uploads[2:]:
        refused = by_id[upload["id"]]
        # Failed at once, with a reason the user can act on
        assert refused["processed_at"] is None and refused["error_count"] == 5
        assert refused["error_message"] == (
            "Another chat named 'Family' already exists and shares too few messages with this one: "
            "rename the file, or the folder of a Slack channel, to import it as a separate chat"
        )
