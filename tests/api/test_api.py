import json
import re
from http import HTTPStatus
from typing import LiteralString, cast

from cryptography.fernet import Fernet
import pytest
from tracktolib.pg_sync import fetch_all, fetch_one, insert_many

from polarsen import env
from polarsen.cli.db import rotate_user_api_keys
from polarsen.db.crypto import ENC_PREFIX, decrypt_secret, encrypt_secret, is_encrypted
from polarsen.pg import get_conn
from tests.api.conftest import USERS
from tests.conftest import PG_URL
from tests.data.db import (
    gen_chat,
    gen_chat_upload,
    gen_message_group,
    gen_message_group_method,
    gen_user,
    load_chat_types,
)
from tests.utils import generate_large_file

FILE_1MB = generate_large_file(1 * 1024 * 1024)
FILE_6MB = generate_large_file(6 * 1024 * 1024)
PUBLIC_ROUTES = {"/version", "/health"}


def _internal_routes():
    from polarsen.api.main import app

    routes = [
        pytest.param(method.upper(), re.sub(r"{\w+}", "1", path), id=f"{method.upper()} {path}")
        for path, ops in sorted(app.openapi()["paths"].items())
        if path not in PUBLIC_ROUTES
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
