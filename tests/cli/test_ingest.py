import asyncio
import datetime as dt
import io
import json
import os

import asyncpg
import pytest
from minio import Minio
from tracktolib.pg_sync import fetch_all, fetch_one, insert_many

from polarsen import env
from tests.data.db import (
    gen_chat,
    gen_chat_upload,
    gen_chat_user,
    gen_telegram_group,
    gen_user,
    load_chat_types,
)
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


def test_process_uploads_rejects_inaccessible_existing_chat(engine, minio_client: Minio, upload_bucket, loop, aengine):
    """Regression #25: worker rejects an upload merging into an existing chat the uploader cannot access."""
    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"owner-{Fake.id()}")
    other = gen_user(telegram_id=f"other-{Fake.id()}")
    group = gen_telegram_group()
    chat = gen_chat(created_by=owner["id"])
    chat["internal_code"] = str(group["id"])
    chat_user = gen_chat_user(chat_id=chat["id"], chat_source_id=chat_types["telegram"]["id"])
    upload = gen_chat_upload(user_id=other["id"], chat_type_id=chat_types["telegram"]["id"])

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [chat_user])
        insert_many(
            cur,
            "general.user_chats",
            [{"user_id": owner["id"], "chat_id": chat["id"], "chat_user_id": chat_user["id"]}],
        )
        insert_many(cur, "general.chat_uploads", [upload])
    engine.commit()
    _put_json(minio_client, upload_bucket, upload["file_path"], group)

    async def run():
        import niquests
        from polarsen.cli.ingest import process_uploads
        from polarsen.s3_utils import get_s3_client

        async with niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                return await process_uploads(session, aengine, s3)

    assert loop.run_until_complete(run()) == []
    messages = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_messages")
    pending = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_uploads WHERE processed_at IS NULL")
    assert messages is not None and messages["count"] == 0
    assert pending is not None and pending["count"] == 0


def test_process_uploads_serializes_concurrent_new_chat(engine, minio_client: Minio, upload_bucket, loop, monkeypatch):
    """Regression #25: advisory lock serializes first-chat creation and links uploader in user_chats."""
    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"owner-{Fake.id()}")
    other = gen_user(telegram_id=f"other-{Fake.id()}")
    internal_code = str(Fake.id())

    def group_for(prefix: str) -> dict:
        group = gen_telegram_group()
        group["id"] = int(internal_code)
        for index, message in enumerate(group["messages"]):
            message["text"] = f"{prefix} message {index}"
            message["text_entities"] = [{"type": "plain", "text": message["text"]}]
        return group

    owner_group = group_for("owner")
    owner["telegram_id"] = str(owner_group["messages"][0]["from_id"])
    other_group = group_for("other")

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
        from polarsen.cli import ingest
        from polarsen.s3_utils import get_s3_client

        conn_owner = await asyncpg.connect(**pg_kwargs)
        conn_other = await asyncpg.connect(**pg_kwargs)
        original_get_ids = ingest.DbChat.get_ids
        calls = 0
        owner_holds_lock = asyncio.Event()
        other_started = asyncio.Event()

        async def coordinated_get_ids(conn, internal_codes):
            nonlocal calls
            calls += 1
            if calls == 1:
                owner_holds_lock.set()
                await other_started.wait()
            return await original_get_ids(conn, internal_codes)

        monkeypatch.setattr(ingest.DbChat, "get_ids", coordinated_get_ids)

        async def worker(conn):
            async with niquests.AsyncSession() as session:
                with get_s3_client() as s3:
                    async with conn.transaction():
                        return await ingest.process_uploads(session, conn, s3, limit=1)

        try:
            owner_task = asyncio.create_task(worker(conn_owner))
            await owner_holds_lock.wait()
            other_task = asyncio.create_task(worker(conn_other))
            other_started.set()
            return await owner_task, await other_task
        finally:
            await conn_owner.close()
            await conn_other.close()

    owner_chats, other_chats = loop.run_until_complete(run())
    assert len(owner_chats) == 1 and other_chats == []
    chat_row = fetch_one(engine, "SELECT id, created_by FROM general.chats WHERE internal_code = %s", internal_code)
    assert chat_row is not None and chat_row["created_by"] == owner["id"]
    chat_id = chat_row["id"]
    messages = fetch_all(engine, "SELECT message FROM general.chat_messages WHERE chat_id = %s", chat_id)
    assert {row["message"] for row in messages} == {f"owner message {i}" for i in range(3)}
    user_chats = fetch_all(engine, "SELECT user_id FROM general.user_chats WHERE chat_id = %s", chat_id)
    assert {row["user_id"] for row in user_chats} == {owner["id"]}


@pytest.mark.parametrize(
    "failure_mode,max_retries,passes,expected_errors",
    [
        pytest.param("missing-s3-object", 2, 3, 2, id="missing-s3-stops-at-cap"),
        pytest.param("db-savepoint-rollback", 5, 1, 1, id="db-failure-rolls-back-savepoint"),
    ],
)
def test_process_uploads_isolates_failures_and_caps_retries(
    engine, minio_client: Minio, upload_bucket, loop, monkeypatch, failure_mode, max_retries, passes, expected_errors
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
    if failure_mode == "db-savepoint-rollback":
        oversized = gen_telegram_group()
        oversized_text = "x" * 10_001
        oversized["messages"][0]["text"] = oversized_text
        oversized["messages"][0]["text_entities"] = [{"type": "plain", "text": oversized_text}]
        _put_json(minio_client, upload_bucket, bad["file_path"], oversized)

    monkeypatch.setattr("polarsen.cli.ingest.env.MAX_INGESTION_RETRIES", max_retries)

    async def _run_once():
        async with get_conn(PG_URL) as conn, niquests.AsyncSession() as session:
            with get_s3_client() as s3:
                async with conn.transaction():
                    return await process_uploads(session, conn, s3)

    results = [loop.run_until_complete(_run_once()) for _ in range(passes)]
    assert len(results[0]) == 1 and all(r == [] for r in results[1:])

    uploads = {
        r["id"]: r
        for r in fetch_all(engine, "SELECT id, processed_at, error_count, error_at FROM general.chat_uploads")
    }
    assert uploads[good["id"]]["processed_at"] is not None and uploads[good["id"]]["error_count"] == 0
    assert uploads[bad["id"]]["processed_at"] is None and uploads[bad["id"]]["error_count"] == expected_errors
    assert len(fetch_all(engine, "SELECT id FROM general.chats")) == 1
    assert len(fetch_all(engine, "SELECT id FROM general.chat_messages")) == 3
