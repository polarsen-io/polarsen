import json
from http import HTTPStatus

import pytest
from tracktolib.pg_sync import fetch_one, insert_many

from tests.data.db import gen_chat, gen_chat_user, gen_telegram_group, gen_user, load_chat_types
from tests.data.utils import Fake
from tests.utils import generate_large_file


@pytest.fixture
def chat_access(engine):
    chat_types = load_chat_types(engine, as_dict=True)
    owner = gen_user(telegram_id=f"owner-{Fake.id()}")
    other = gen_user(telegram_id=f"other-{Fake.id()}")
    chat = gen_chat(created_by=owner["id"])
    chat_user = gen_chat_user(chat_id=chat["id"], chat_source_id=chat_types["telegram"]["id"])
    owner["telegram_id"] = chat_user["internal_code"]
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [chat_user])
        insert_many(
            cur,
            "general.user_chats",
            [{"user_id": owner["id"], "chat_id": chat["id"], "chat_user_id": chat_user["id"]}],
        )
    engine.commit()
    return owner, other, chat


class _FakeChatSession:
    async def ask_rag(self, **kwargs):
        return "Test answer", {"results": []}


def _upload(client, user_id: int, content: bytes, chat_id: int | None = None, declared_length: int | None = None):
    params: dict[str, object] = {
        "user_id": user_id,
        "filename": "chat.json",
        "mime_type": "application/json",
        "chat_type": "telegram",
    }
    if chat_id is not None:
        params["chat_id"] = chat_id
    return client.post(
        "/chats/upload",
        params=params,
        headers={"X-Content-Length": str(len(content) if declared_length is None else declared_length)},
        content=content,
    )


@pytest.mark.parametrize(
    "is_owner,expected_status,expected_body",
    [
        pytest.param(False, HTTPStatus.FORBIDDEN, {"error_code": "forbidden"}, id="non-member-rejected"),
        pytest.param(True, HTTPStatus.OK, {"response": "Test answer"}, id="owner-allowed"),
    ],
)
def test_ask_chat_access(client, chat_access, monkeypatch, is_owner, expected_status, expected_body):
    monkeypatch.setattr("polarsen.api.main.ChatSession.get_session", lambda **kwargs: _FakeChatSession())
    owner, other, chat = chat_access
    user = owner if is_owner else other

    resp = client.get(
        f"/chats/{chat['id']}/ask",
        params={"api_key": "test-key", "question": "What happened?", "user_id": user["id"], "model": "gpt-4.1"},
    )
    assert resp.status_code == expected_status, resp.text
    body = resp.json()
    for key, value in expected_body.items():
        assert body[key] == value


@pytest.mark.parametrize(
    "is_owner,expected_status",
    [
        pytest.param(False, HTTPStatus.FORBIDDEN, id="non-member-rejected"),
        pytest.param(True, HTTPStatus.OK, id="owner-allowed"),
    ],
)
def test_upload_chat_access(client, chat_access, is_owner, expected_status):
    owner, other, chat = chat_access
    resp = _upload(client, (owner if is_owner else other)["id"], generate_large_file(1024), chat_id=chat["id"])
    assert resp.status_code == expected_status, resp.text


@pytest.mark.parametrize(
    "target_exists,expected_status,expected_uploads",
    [
        pytest.param(True, HTTPStatus.FORBIDDEN, 0, id="existing-chat-without-access"),
        pytest.param(False, HTTPStatus.OK, 1, id="new-chat-allowed"),
    ],
)
def test_upload_export_target_access(client, chat_access, engine, target_exists, expected_status, expected_uploads):
    owner, other, _ = chat_access
    group = gen_telegram_group()
    if target_exists:
        target_chat = gen_chat(created_by=owner["id"])
        target_chat["internal_code"] = str(group["id"])
        with engine.cursor() as cur:
            insert_many(cur, "general.chats", [target_chat])
        engine.commit()

    resp = _upload(client, other["id"], json.dumps(group).encode())
    assert resp.status_code == expected_status, resp.text
    uploads = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_uploads")
    assert uploads is not None and uploads["count"] == expected_uploads


@pytest.mark.parametrize(
    "declared_length",
    [
        pytest.param(None, id="declared-length-matches-body"),
        pytest.param(10, id="declared-length-understates-body"),
    ],
)
def test_upload_rejects_export_over_size_limit(client, chat_access, engine, monkeypatch, declared_length):
    from polarsen import env

    owner, _, _ = chat_access
    monkeypatch.setattr(env, "CHAT_UPLOAD_MAX_BYTES", 1024)

    resp = _upload(client, owner["id"], generate_large_file(2048), declared_length=declared_length)
    assert resp.status_code == HTTPStatus.CONTENT_TOO_LARGE
    uploads = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_uploads")
    assert uploads is not None and uploads["count"] == 0
