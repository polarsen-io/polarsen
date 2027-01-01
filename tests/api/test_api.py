from contextlib import nullcontext
from io import BytesIO
import json
import re
from http import HTTPStatus
from typing import LiteralString, cast

from cryptography.fernet import Fernet
import niquests
from psycopg.errors import LockNotAvailable
import pytest
from tracktolib.pg_sync import fetch_all, fetch_one, insert_many

from polarsen import env
from polarsen.cli.db import rotate_user_api_keys
from polarsen.db.crypto import ENC_PREFIX, decrypt_secret, encrypt_secret, is_encrypted
from polarsen.pg import get_conn
from polarsen.s3_utils import s3_delete_object
from tests.api.conftest import USERS
from tests.conftest import PG_URL
from tests.data.db import (
    DEFAULT_DATETIME,
    gen_chat,
    gen_chat_message,
    gen_chat_upload,
    gen_chat_user,
    gen_message_group,
    gen_message_group_chat,
    gen_message_group_method,
    gen_user,
    load_chat_types,
)
from tests.utils import generate_large_file

FILE_1MB = generate_large_file(1 * 1024 * 1024)
FILE_6MB = generate_large_file(6 * 1024 * 1024)
PUBLIC_ROUTES = {"/version", "/health"}
# Checks what Telegram signed instead of a token, see test_mini_app.py
SIGN_IN_ROUTES = {"/v1/telegram/session"}


def _internal_routes():
    from polarsen.api.main import app

    routes = [
        pytest.param(method.upper(), re.sub(r"{\w+}", "1", path), id=f"{method.upper()} {path}")
        for path, ops in sorted(app.openapi()["paths"].items())
        if path not in PUBLIC_ROUTES | SIGN_IN_ROUTES
        for method in sorted(ops)
    ]
    if not routes:
        raise RuntimeError("No internal routes discovered from OpenAPI schema")
    return routes


class TestAuth:
    @pytest.mark.parametrize("method,path", _internal_routes())
    def test_rejects_missing_token(self, anon_client, method, path):
        assert anon_client.request(method, path).status_code == HTTPStatus.UNAUTHORIZED

    @pytest.mark.parametrize(
        "headers,unset_server_token,expected",
        [
            pytest.param({"Authorization": "Bearer wrong-token"}, False, HTTPStatus.UNAUTHORIZED, id="wrong-token"),
            pytest.param({"Authorization": "Basic dXNlcjpwYXNz"}, False, HTTPStatus.UNAUTHORIZED, id="wrong-scheme"),
            pytest.param({}, False, HTTPStatus.OK, id="valid-token"),
            pytest.param(
                {"Authorization": "Bearer anything"}, True, HTTPStatus.INTERNAL_SERVER_ERROR, id="missing-server-token"
            ),
        ],
    )
    def test_token(self, client, monkeypatch, headers, unset_server_token, expected):
        if unset_server_token:
            monkeypatch.delenv("INTERNAL_API_TOKEN")
        assert client.get("/models", headers=headers).status_code == expected

    @pytest.mark.parametrize("path", [pytest.param(p, id=p) for p in sorted(PUBLIC_ROUTES)])
    def test_public_routes_need_no_token(self, anon_client, path):
        assert anon_client.get(path).status_code == HTTPStatus.OK


class TestUpload:
    @pytest.fixture(autouse=True)
    def _setup(self, engine):
        with engine.cursor() as cur:
            insert_many(cur, "general.users", USERS)
        engine.commit()

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(FILE_1MB, id="single-put"),
            pytest.param(FILE_6MB, id="multipart"),
        ],
    )
    def test_upload(self, client, content, minio_client, engine):
        from polarsen import env

        params = {
            "user_id": USERS[0]["id"],
            "filename": "toto.txt",
            "mime_type": "application/json",
            "chat_type": "telegram",
        }
        resp = client.post(
            "/chats/upload", headers={"X-Content-Length": str(len(content))}, params=params, content=content
        )
        assert resp.status_code == HTTPStatus.OK, resp.text
        resp_data = resp.json()
        s3_files = minio_client.list_objects(bucket_name=env.CHAT_UPLOADS_S3_BUCKET, prefix=resp_data["file_path"])
        assert len(list(s3_files)) == 1
        assert fetch_one(engine, "SELECT * from general.chat_uploads WHERE id = %s", resp_data["file_id"])

    def test_upload_again_after_definitive_failure(self, client, engine, monkeypatch):
        """The bot endpoint also accepts the bytes of an upload that has definitively failed."""
        import hashlib

        from polarsen import env

        monkeypatch.setattr(env, "MAX_INGESTION_RETRIES", 5)
        content = b'{"id": 3, "name": "Bot", "messages": []}'
        failed = {**gen_chat_upload(user_id=USERS[0]["id"]), "md5": hashlib.md5(content).hexdigest(), "error_count": 5}
        with engine.cursor() as cur:
            insert_many(cur, "general.chat_uploads", [failed])
        engine.commit()
        params = {"user_id": USERS[0]["id"], "filename": "bot.json", "mime_type": "application/json"}
        resp = client.post(
            "/chats/upload",
            headers={"X-Content-Length": str(len(content))},
            params={**params, "chat_type": "telegram"},
            content=content,
        )
        assert resp.status_code == HTTPStatus.OK, resp.text
        row = fetch_one(engine, "SELECT superseded FROM general.chat_uploads WHERE id = %s", failed["id"])
        assert row is not None and row["superseded"] is True


class TestDeleteChat:
    @pytest.fixture(autouse=True)
    def setup(self, clean_pg, engine, minio_client):
        """Two owners of the same group; the first also has another chat."""
        self.tables = (
            "general.chats",
            "general.chat_users",
            "general.chat_messages",
            "general.chat_uploads",
            "general.user_chats",
            "general.user_questions",
            "ai.message_groups",
            "ai.message_group_chats",
        )
        self.tg_type = load_chat_types(engine, as_dict=True)["telegram"]["id"]
        self.owner, self.other = gen_user(), gen_user()
        method = gen_message_group_method(name="v2", internal_code="v2")
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [self.owner, self.other])
            insert_many(cur, "ai.message_group_methods", [method])
            self.chat, self.kept, self.other_chat = [
                self._add_chat(cur, minio_client, owner, method["id"], code)
                for owner, code in ((self.owner, "group"), (self.owner, "another"), (self.other, "group"))
            ]
            # Linked to no chat: a question stored before it was recorded, and an upload that failed for good
            for user in (self.owner, self.other):
                failed = gen_chat_upload(user_id=user["id"], chat_type_id=self.tg_type)
                insert_many(cur, "general.user_questions", [{"user_id": user["id"], "question": "q"}])
                insert_many(cur, "general.chat_uploads", [{**failed, "error_count": env.MAX_INGESTION_RETRIES}])
                self._store_file(minio_client, failed["file_path"])
            # A file that also produced the kept chat, and one replaced before it was ever processed
            several = gen_chat_upload(
                user_id=self.owner["id"], processed_at=DEFAULT_DATETIME, chat_type_id=self.tg_type
            )
            replaced = gen_chat_upload(user_id=self.owner["id"], chat_type_id=self.tg_type)
            links = [{"upload_id": several["id"], "chat_id": chat_id} for chat_id in (self.chat, self.kept)]
            insert_many(cur, "general.chat_uploads", [several])
            insert_many(cur, "general.chat_uploads", [{**replaced, "superseded": True}])
            for upload in (several, replaced):
                self._store_file(minio_client, upload["file_path"])
            insert_many(cur, "general.chat_upload_chats", links)
        engine.commit()

    @staticmethod
    def _store_file(minio_client, file_path: str) -> None:
        minio_client.put_object(
            env.CHAT_UPLOADS_S3_BUCKET, file_path, BytesIO(b"{}"), length=2, content_type="application/json"
        )

    def _add_chat(self, cur, minio_client, owner, method_id: int, code: str) -> int:
        chat = gen_chat(created_by=owner["id"])
        chat_id = chat["id"]
        sender = gen_chat_user(chat_id=chat_id, chat_source_id=self.tg_type)
        first = gen_chat_message(sender["id"], chat_id, "hello")
        reply = gen_chat_message(sender["id"], chat_id, "hi")
        upload = gen_chat_upload(
            user_id=owner["id"], chat_id=chat_id, processed_at=DEFAULT_DATETIME, chat_type_id=self.tg_type
        )
        group = gen_message_group(chat_id=chat_id, group_method_id=method_id)
        usage = {"request_type": "completion", "total_tokens": 1, "input_tokens": 1, "output_tokens": 0}
        insert_many(cur, "general.chats", [{**chat, "internal_code": code}])
        insert_many(cur, "general.chat_users", [sender])
        insert_many(cur, "general.chat_messages", [first])
        insert_many(cur, "general.chat_messages", [{**reply, "reply_to_id": first["id"]}])
        insert_many(cur, "general.chat_uploads", [upload])
        insert_many(
            cur,
            "general.user_chats",
            [{"user_id": owner["id"], "chat_id": chat_id, "chat_user_id": sender["id"]}],
        )
        insert_many(cur, "general.user_questions", [{"user_id": owner["id"], "question": "q", "chat_id": chat_id}])
        insert_many(cur, "ai.message_groups", [group])
        insert_many(
            cur,
            "ai.message_group_chats",
            [gen_message_group_chat(group["id"], chat_id, msg_id) for msg_id in (first["id"], reply["id"])],
        )
        insert_many(
            cur,
            "ai.mistral_group_embeddings",
            [{"group_id": group["id"], "embedding": json.dumps([1.0] + [0.0] * 1023)}],
        )
        insert_many(
            cur,
            "ai.requests",
            [
                {
                    **usage,
                    "user_id": owner["id"],
                    "payload": json.dumps({"messages": ["hello"]}),
                    "meta": json.dumps({"thinking_text": "hello", "model_name": "m"}),
                }
            ],
        )
        self._store_file(minio_client, upload["file_path"])
        return chat_id

    def _stored(self, engine, minio_client) -> dict[int | None, set[str]]:
        """Map each chat id to the places that still know it; None gathers what is linked to no chat."""
        found: dict[int | None, set[str]] = {}
        for table in self.tables:
            column = "id" if table == "general.chats" else "chat_id"
            for row in fetch_all(engine, cast(LiteralString, f"SELECT DISTINCT {column} AS chat_id FROM {table}")):
                found.setdefault(row["chat_id"], set()).add(table)
        groups = (
            "SELECT DISTINCT g.chat_id FROM ai.mistral_group_embeddings e JOIN ai.message_groups g ON g.id = e.group_id"
        )
        for row in fetch_all(engine, groups):
            found[row["chat_id"]].add("embeddings")
        objects = {o.object_name for o in minio_client.list_objects(env.CHAT_UPLOADS_S3_BUCKET, recursive=True)}
        for row in fetch_all(engine, "SELECT chat_id, file_path FROM general.chat_uploads"):
            if row["file_path"] in objects:
                found[row["chat_id"]].add("file")
        self.nb_files = len(objects)
        engine.commit()
        return found

    def _delete(self, client, user):
        return client.delete(f"/chats/{self.chat}", params={"user_id": user["id"]})

    def test_deletes_everything_about_one_chat(self, client, engine, minio_client):
        before = self._stored(engine, minio_client)
        everywhere = {*self.tables, "embeddings", "file"}
        assert all(before[c] == everywhere for c in (self.chat, self.kept, self.other_chat))
        nb_files = self.nb_files

        assert self._delete(client, self.owner).status_code == HTTPStatus.OK

        after = self._stored(engine, minio_client)
        assert self.chat not in after and self.nb_files == nb_files - 4
        assert after[self.kept] == after[self.other_chat] == everywhere
        # Usage survives without its prompt; the other owner keeps theirs
        requests = fetch_all(engine, "SELECT user_id, payload, meta FROM ai.requests ORDER BY id")
        owned = [r for r in requests if r["user_id"] == self.owner["id"]]
        assert [(r["payload"], r["meta"]) for r in owned] == [(None, {"model_name": "m"})] * 2
        assert [r["payload"] for r in requests if r not in owned] == [{"messages": ["hello"]}]
        for table in ("general.user_questions", "general.chat_uploads"):
            unlinked = fetch_all(engine, f"SELECT user_id FROM {table} WHERE chat_id IS NULL")
            assert unlinked == [{"user_id": self.other["id"]}]
        assert self._delete(client, self.owner).status_code == HTTPStatus.NOT_FOUND

    def test_deletes_every_slack_export_of_the_owner(self, client, engine, minio_client):
        """The same ZIP can be sent again to import other channels: each copy holds the messages of the deleted chat."""
        slack = load_chat_types(engine, as_dict=True)["slack"]["id"]
        uploads = []
        with engine.cursor() as cur:
            for user, code in ((self.owner, "C1"), (self.owner, "C2"), (self.other, "C1")):
                chat = gen_chat(created_by=user["id"])
                upload = gen_chat_upload(
                    user_id=user["id"], chat_id=chat["id"], processed_at=DEFAULT_DATETIME, chat_type_id=slack
                )
                insert_many(cur, "general.chats", [{**chat, "internal_code": code, "chat_type_id": slack}])
                insert_many(cur, "general.chat_uploads", [{**upload, "chat_codes": [code]}])
                self._store_file(minio_client, upload["file_path"])
                uploads.append(upload)
        engine.commit()
        nb_telegram = len(fetch_all(engine, "SELECT id FROM general.chat_uploads WHERE chat_id = %s", self.kept))

        resp = client.delete(f"/chats/{uploads[0]['chat_id']}", params={"user_id": self.owner["id"]})
        assert resp.status_code == HTTPStatus.OK

        kept = fetch_all(engine, "SELECT id FROM general.chat_uploads WHERE chat_type_id = %s", slack)
        assert [u["id"] for u in kept] == [uploads[2]["id"]]
        files = {o.object_name for o in minio_client.list_objects(env.CHAT_UPLOADS_S3_BUCKET, recursive=True)}
        assert [u["file_path"] in files for u in uploads] == [False, False, True]
        chats = {c["id"] for c in fetch_all(engine, "SELECT id FROM general.chats")}
        assert uploads[0]["chat_id"] not in chats and {uploads[1]["chat_id"], self.kept} <= chats
        kept = fetch_all(engine, "SELECT id FROM general.chat_uploads WHERE chat_id = %s", self.kept)
        assert len(kept) == nb_telegram

    @pytest.mark.parametrize(
        "case,expected",
        [
            pytest.param("not-the-owner", HTTPStatus.NOT_FOUND, id="not-the-owner"),
            pytest.param("pending-upload", HTTPStatus.CONFLICT, id="pending-upload"),
            pytest.param("claimed-retry", HTTPStatus.CONFLICT, id="claimed-last-retry"),
            pytest.param("storage-refuses", None, id="storage-refuses"),
        ],
    )
    def test_refuses_without_losing_the_chat(
        self, client, engine, minio_client, monkeypatch, case: str, expected: HTTPStatus | None
    ):
        """A refused or failed deletion leaves every row, so it can be tried again."""
        upload = gen_chat_upload(user_id=self.owner["id"], chat_type_id=self.tg_type)
        state = {
            "pending-upload": {},
            "claimed-retry": {"error_count": env.MAX_INGESTION_RETRIES, "claimed_at": DEFAULT_DATETIME},
        }.get(case)
        if state is not None:
            with engine.cursor() as cur:
                insert_many(cur, "general.chat_uploads", [{**upload, **state}])
            engine.commit()

        with monkeypatch.context() as patch:
            if case == "storage-refuses":
                patch.setattr(env, "CHAT_UPLOADS_S3_BUCKET", "missing-bucket")
            # The error ends up in the logs: it must not quote the signed URL or the file name
            refused = pytest.raises(niquests.HTTPError, match=r"^S3 delete_object failed \(404\)$")
            with refused if expected is None else nullcontext():
                resp = self._delete(client, self.other if case == "not-the-owner" else self.owner)
                assert resp.status_code == expected

        assert self._stored(engine, minio_client)[self.chat] == {*self.tables, "embeddings", "file"}

    def test_nothing_is_added_while_files_are_erased(self, client, engine, monkeypatch):
        """An upload that finishes meanwhile waits, instead of leaving a chat whose files are already gone."""
        waited = []

        async def _s3_delete(**kwargs):
            upload = gen_chat_upload(
                user_id=self.owner["id"], chat_id=self.chat, processed_at=DEFAULT_DATETIME, chat_type_id=self.tg_type
            )
            with engine.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout = '100ms'")
                with pytest.raises(LockNotAvailable):
                    insert_many(cur, "general.chat_uploads", [upload])
            engine.rollback()
            waited.append(True)
            return await s3_delete_object(**kwargs)

        monkeypatch.setattr("polarsen.api.main.s3_delete_object", _s3_delete)
        assert self._delete(client, self.owner).status_code == HTTPStatus.OK
        assert waited == [True] * 4
        assert fetch_all(engine, "SELECT id FROM general.chats WHERE id = %s", self.chat) == []


class TestUsers:
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"telegram_id": "123456789"}, id="basic-user"),
            pytest.param(
                {
                    "telegram_id": "123456789",
                    "first_name": "Jane",
                    "last_name": "Smith",
                    "api_keys": {"openai": "sk-test123"},
                    "meta": {"selected_model": "test"},
                },
                id="user-with-api-keys-and-meta",
            ),
        ],
    )
    def test_create_user(self, client, payload, engine):
        resp = client.post("/users", json=payload)
        assert resp.status_code == HTTPStatus.OK, resp.text
        fields_str = cast(LiteralString, ", ".join(payload.keys()))
        user_in_db = fetch_one(engine, f"SELECT {fields_str} from general.users WHERE id = %s", resp.json()["id"])
        assert user_in_db is not None
        db_row = dict(user_in_db)
        if "api_keys" in payload:
            stored_keys = db_row.pop("api_keys")
            expected_keys = payload["api_keys"]
            assert stored_keys is not None
            for provider, plaintext in expected_keys.items():
                assert stored_keys[provider] != plaintext
                assert stored_keys[provider].startswith(ENC_PREFIX)
                assert is_encrypted(stored_keys[provider])
            assert resp.json()["api_keys"] == expected_keys
            assert {k: v for k, v in payload.items() if k != "api_keys"} == db_row
            # Updating the user without api_keys must preserve existing stored keys
            keep_resp = client.post("/users", json={"telegram_id": payload["telegram_id"], "first_name": "Updated"})
            assert keep_resp.status_code == HTTPStatus.OK, keep_resp.text
            assert keep_resp.json()["api_keys"] == expected_keys
        else:
            assert payload == db_row

    def test_rejects_control_char_api_key(self, client):
        resp = client.post("/users", json={"telegram_id": "bad-key-user", "api_keys": {"openai": "sk-bad\nkey"}})
        assert resp.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert "sk-bad" not in resp.text

    def test_rotate_user_api_keys(self, engine, loop, monkeypatch):
        old_key = Fernet.generate_key().decode("ascii")
        new_key = Fernet.generate_key().decode("ascii")
        monkeypatch.setenv("POLARSEN_KMS_KEY", old_key)
        users = [
            gen_user(telegram_id="rot-plain", api_keys={"openai": "sk-legacy"}),
            gen_user(telegram_id="rot-enc", api_keys={"gemini": encrypt_secret("sk-old")}),
            gen_user(telegram_id="rot-none", api_keys=None),
        ]
        with engine.cursor() as cur:
            insert_many(cur, "general.users", users)
        engine.commit()

        monkeypatch.setenv("POLARSEN_KMS_KEY", f"{new_key},{old_key}")

        async def _rotate():
            async with get_conn(PG_URL) as conn:
                async with conn.transaction():
                    return await rotate_user_api_keys(conn)

        assert loop.run_until_complete(_rotate()) == 2

        monkeypatch.setenv("POLARSEN_KMS_KEY", new_key)
        plain_row = fetch_one(engine, "SELECT api_keys FROM general.users WHERE id = %s", users[0]["id"])
        enc_row = fetch_one(engine, "SELECT api_keys FROM general.users WHERE id = %s", users[1]["id"])
        assert plain_row is not None and enc_row is not None
        assert plain_row["api_keys"]["openai"].startswith(ENC_PREFIX)
        assert decrypt_secret(plain_row["api_keys"]["openai"]) == "sk-legacy"
        assert decrypt_secret(enc_row["api_keys"]["gemini"]) == "sk-old"

    @pytest.mark.parametrize(
        "error_count,status",
        [
            pytest.param(None, None, id="without-uploads"),
            pytest.param(0, "pending", id="pending-upload"),
            pytest.param(env.MAX_INGESTION_RETRIES, "failed", id="failed-upload"),
        ],
    )
    def test_upsert_existing_user_returns_uploads(self, client, engine, error_count: int | None, status: str | None):
        user = gen_user(telegram_id="123456789")
        chat_type_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
        uploads = (
            [{**gen_chat_upload(user_id=user["id"], chat_type_id=chat_type_id), "error_count": error_count}]
            if error_count is not None
            else []
        )
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [user])
            if uploads:
                insert_many(cur, "general.chat_uploads", uploads)
        engine.commit()

        resp = client.post("/users", json={"telegram_id": user["telegram_id"]})
        assert resp.status_code == HTTPStatus.OK, resp.text
        body = resp.json()
        for item in body["uploads"]:
            assert item.pop("created_at") is not None
        expected_uploads = [
            {
                "chat_type": "Telegram",
                "file_id": u["id"],
                "filename": u["filename"],
                "file_path": u["file_path"],
                "processed_at": None,
                "status": status,
            }
            for u in uploads
        ]
        assert body == {
            "id": user["id"],
            "first_name": user["first_name"],
            "last_name": user["last_name"],
            "api_keys": user["api_keys"],
            "meta": user["meta"],
            "chats": [],
            "uploads": expected_uploads,
            "sorter": "polarsen",
        }

    @pytest.mark.parametrize(
        "query_key,expected_status",
        [
            pytest.param("first", HTTPStatus.OK, id="first-user"),
            pytest.param("second", HTTPStatus.OK, id="second-user"),
            pytest.param("unknown", HTTPStatus.OK, id="unknown"),
            pytest.param(None, HTTPStatus.UNPROCESSABLE_ENTITY, id="missing"),
        ],
    )
    def test_get_user_by_telegram_id(self, client, engine, query_key, expected_status):
        """Regression #15: GET /users must match the requested telegram_id, not the first row."""
        users = {"first": gen_user(telegram_id="userA"), "second": gen_user(telegram_id="userB")}
        with engine.cursor() as cur:
            insert_many(cur, "general.users", list(users.values()))
        engine.commit()

        params = (
            {}
            if query_key is None
            else {"telegram_id": users[query_key]["telegram_id"] if query_key in users else "user-unknown"}
        )
        resp = client.get("/users", params=params)
        assert resp.status_code == expected_status, resp.text
        if expected_status == HTTPStatus.OK:
            body = resp.json()
            expected_id = users[query_key]["id"] if query_key in users else None
            assert (body["id"] if body else None) == expected_id

    @pytest.mark.parametrize(
        "status,embeddings,expected",
        [
            pytest.param(None, [], "indexing", id="not-grouped"),
            pytest.param("done", ["done", None], "indexing", id="embeddings-pending"),
            pytest.param("done", ["done", "failed"], "ready", id="one-failed-embedding-does-not-block"),
            pytest.param("done", ["failed"], "failed", id="nothing-searchable"),
            pytest.param("failed", ["done"], "failed", id="grouping-failed"),
        ],
    )
    def test_user_chat_state(self, client, engine, status: str | None, embeddings: list[str | None], expected: str):
        """`embeddings` holds the embedding status of each discussion."""
        user = gen_user(telegram_id="user-state")
        chat = gen_chat(created_by=user["id"], meta={"status": status})
        method = gen_message_group_method(name="v2", internal_code="v2")
        groups = [
            gen_message_group(chat_id=chat["id"], group_method_id=method["id"], meta={"embeddings_status": e})
            for e in embeddings
        ]
        embedding = json.dumps([1.0] + [0.0] * 1023)
        embedded = [
            {"group_id": g["id"], "embedding": embedding}
            for g, e in zip(groups, embeddings, strict=True)
            if e == "done"
        ]
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [user])
            insert_many(cur, "general.chats", [chat])
            insert_many(cur, "ai.message_group_methods", [method])
            if groups:
                insert_many(cur, "ai.message_groups", groups)
            if embedded:
                insert_many(cur, "ai.mistral_group_embeddings", embedded)
        engine.commit()

        (listed,) = client.get("/users", params={"telegram_id": user["telegram_id"]}).json()["chats"]
        assert listed["state"] == expected

    def test_api_key_endpoints_and_bot_flush_preserve_keys(self, client, engine):
        """Dedicated key endpoints mutate atomically and bot bulk flushes without api_keys never overwrite them."""
        user = gen_user(telegram_id="user-byok")
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [user])
        engine.commit()

        assert (
            client.put(f"/users/{user['id']}/keys/openai", json={"api_key": "sk-openai-1"}).status_code == HTTPStatus.OK
        )
        assert (
            client.put(f"/users/{user['id']}/keys/mistral", json={"api_key": "sk-mistral-1"}).status_code
            == HTTPStatus.OK
        )
        assert (
            client.put(f"/users/{user['id']}/keys/openai", json={"api_key": "   "}).status_code
            == HTTPStatus.UNPROCESSABLE_ENTITY
        )
        assert client.put("/users/999999/keys/openai", json={"api_key": "sk-none"}).status_code == HTTPStatus.NOT_FOUND

        # Simulate bot shutdown User.save_all_users() flushing meta without api_keys
        bulk = client.post(
            "/users/bulk",
            json=[{"telegram_id": user["telegram_id"], "meta": {"selected_model": "gpt-6-luna"}}],
        )
        assert bulk.status_code == HTTPStatus.OK, bulk.text

        fetched = client.get("/users", params={"telegram_id": user["telegram_id"]}).json()
        assert fetched["api_keys"] == {"openai": "sk-openai-1", "mistral": "sk-mistral-1"}

        assert client.delete(f"/users/{user['id']}/keys/openai").status_code == HTTPStatus.OK
        fetched_after = client.get("/users", params={"telegram_id": user["telegram_id"]}).json()
        assert fetched_after["api_keys"] == {"mistral": "sk-mistral-1"}

    @pytest.mark.parametrize(
        "meta,owned,expected",
        [
            pytest.param({"status": "failed", "attempts": 5, "retry_after": None}, True, {}, id="failed"),
            pytest.param(
                {"status": "error", "attempts": 2, "retry_after": "2099-01-01T00:00:00Z"}, True, {}, id="backed-off"
            ),
            pytest.param({"status": "done"}, True, {"status": "done"}, id="done"),
            pytest.param({"status": "processing", "attempts": 4}, True, {"status": "processing"}, id="last-attempt"),
            pytest.param({"status": "failed"}, False, {"status": "failed"}, id="other-owner"),
        ],
    )
    def test_saving_key_requeues_failed_chats(self, client, engine, meta, owned, expected):
        from tests.data.db import gen_chat

        user, other = gen_user(telegram_id="user-retry"), gen_user(telegram_id="user-other")
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [user, other])
            insert_many(cur, "general.chats", [gen_chat(created_by=(user if owned else other)["id"], meta=meta)])
        engine.commit()

        assert client.put(f"/users/{user['id']}/keys/openai", json={"api_key": "sk-1"}).status_code == HTTPStatus.OK
        assert [c["meta"] for c in fetch_all(engine, "SELECT meta FROM general.chats")] == [expected]

    def test_ask_resolves_live_key_after_rotation_and_deletion(self, client, engine, monkeypatch):
        """Server-side key lookup honors rotation and blocks asks immediately after key deletion."""
        from tests.data.db import gen_chat

        user = gen_user(telegram_id="user-live-key")
        chat = gen_chat(created_by=user["id"])
        with engine.cursor() as cur:
            insert_many(cur, "general.users", [user])
            insert_many(cur, "general.chats", [chat])
        engine.commit()

        seen_keys: list[str] = []

        class _CaptureSession:
            async def ask_rag(self, **_kwargs):
                return "ok", {"results": []}

        def _fake_get_session(*, model_name, api_key, rag_api_key):
            seen_keys.append(api_key)
            return _CaptureSession()

        monkeypatch.setattr("polarsen.api.main.ChatSession.get_session", _fake_get_session)

        params = {"question": "hi", "user_id": user["id"], "model": "gpt-6-luna"}
        assert client.get(f"/chats/{chat['id']}/ask", params=params).status_code == HTTPStatus.BAD_REQUEST

        assert client.put(f"/users/{user['id']}/keys/openai", json={"api_key": "sk-v1"}).status_code == HTTPStatus.OK
        assert client.get(f"/chats/{chat['id']}/ask", params=params).status_code == HTTPStatus.OK
        assert client.put(f"/users/{user['id']}/keys/openai", json={"api_key": "sk-v2"}).status_code == HTTPStatus.OK
        assert client.get(f"/chats/{chat['id']}/ask", params=params).status_code == HTTPStatus.OK
        assert seen_keys == ["sk-v1", "sk-v2"]

        assert client.delete(f"/users/{user['id']}/keys/openai").status_code == HTTPStatus.OK
        deleted_resp = client.get(f"/chats/{chat['id']}/ask", params=params)
        assert deleted_resp.status_code == HTTPStatus.BAD_REQUEST
        assert deleted_resp.json()["error_code"] == "missing_api_key"
