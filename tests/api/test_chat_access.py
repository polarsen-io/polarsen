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
    lurker_owner = gen_user(telegram_id=f"lurker-{Fake.id()}")
    other = gen_user(telegram_id=f"other-{Fake.id()}")
    chat = gen_chat(created_by=owner["id"], quarantined=False)
    lurker_chat = gen_chat(created_by=lurker_owner["id"], quarantined=False)
    quarantined_chat = gen_chat(created_by=owner["id"], quarantined=True)
    chat_user = gen_chat_user(chat_id=chat["id"], chat_source_id=chat_types["telegram"]["id"])
    owner["telegram_id"] = chat_user["internal_code"]
    owner["internal_code"] = f"telegram_{owner['telegram_id']}"
    # Also simulate a legacy participant chat_user matching `other` in `owner`'s archive
    other_participant = gen_chat_user(chat_id=chat["id"], chat_source_id=chat_types["telegram"]["id"])
    other["telegram_id"] = other_participant["internal_code"]
    other["internal_code"] = f"telegram_{other['telegram_id']}"
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, lurker_owner, other])
        insert_many(cur, "general.chats", [chat, lurker_chat, quarantined_chat])
        insert_many(cur, "general.chat_users", [chat_user, other_participant])
        insert_many(
            cur,
            "general.user_chats",
            [
                {"user_id": owner["id"], "chat_id": chat["id"], "chat_user_id": chat_user["id"]},
                # Legacy non-owner membership row must NOT grant access under owner-scoped isolation
                {"user_id": other["id"], "chat_id": chat["id"], "chat_user_id": other_participant["id"]},
            ],
        )
    engine.commit()
    return owner, lurker_owner, other, chat, lurker_chat, quarantined_chat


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
    "actor,target,expected_status,expected_body",
    [
        pytest.param("other", "owner_chat", HTTPStatus.FORBIDDEN, {"error_code": "forbidden"}, id="non-owner-rejected"),
        pytest.param(
            "owner", "quarantined", HTTPStatus.FORBIDDEN, {"error_code": "forbidden"}, id="quarantined-blocked"
        ),
        pytest.param("owner", "owner_chat", HTTPStatus.OK, {"response": "Test answer"}, id="owner-allowed"),
        pytest.param("lurker", "lurker_chat", HTTPStatus.OK, {"response": "Test answer"}, id="lurker-owner-allowed"),
    ],
)
def test_ask_chat_access(client, chat_access, monkeypatch, actor, target, expected_status, expected_body):
    monkeypatch.setattr("polarsen.api.main.ChatSession.get_session", lambda **kwargs: _FakeChatSession())
    owner, lurker_owner, other, chat, lurker_chat, quarantined_chat = chat_access
    users = {"owner": owner, "lurker": lurker_owner, "other": other}
    chats = {"owner_chat": chat, "lurker_chat": lurker_chat, "quarantined": quarantined_chat}

    resp = client.get(
        f"/chats/{chats[target]['id']}/ask",
        params={
            "api_key": "test-key",
            "question": "What happened?",
            "user_id": users[actor]["id"],
            "model": "gpt-6-luna",
        },
    )
    assert resp.status_code == expected_status, resp.text
    body = resp.json()
    for key, value in expected_body.items():
        assert body[key] == value


def test_user_registration_and_listing_stay_owner_scoped(client, chat_access, engine):
    owner, lurker_owner, other, chat, lurker_chat, _ = chat_access
    before_memberships = fetch_one(
        engine, "SELECT count(*) AS count FROM general.user_chats WHERE user_id = %s", other["id"]
    )

    # Upserting a user whose telegram_id matches a participant in owner's chat must not grant access
    resp = client.post(
        "/users",
        json={"telegram_id": other["telegram_id"], "first_name": "Other", "last_name": "User"},
    )
    assert resp.status_code == HTTPStatus.OK, resp.text
    assert resp.json()["id"] == other["id"]
    assert resp.json()["chats"] == []
    after_memberships = fetch_one(
        engine, "SELECT count(*) AS count FROM general.user_chats WHERE user_id = %s", other["id"]
    )
    assert before_memberships is not None and after_memberships is not None
    assert after_memberships["count"] == before_memberships["count"]

    # Owner and lurker owner each see only their own archive
    for u, expected_chat_id in ((owner, chat["id"]), (lurker_owner, lurker_chat["id"])):
        u_resp = client.get("/users", params={"telegram_id": u["telegram_id"]})
        assert u_resp.status_code == HTTPStatus.OK, u_resp.text
        assert [c["id"] for c in u_resp.json()["chats"]] == [expected_chat_id]


@pytest.mark.parametrize(
    "is_owner,expected_status",
    [
        pytest.param(False, HTTPStatus.FORBIDDEN, id="non-owner-explicit-chat-id-rejected"),
        pytest.param(True, HTTPStatus.OK, id="owner-explicit-chat-id-allowed"),
    ],
)
def test_upload_chat_access(client, chat_access, is_owner, expected_status):
    owner, _, other, chat, _, _ = chat_access
    resp = _upload(client, (owner if is_owner else other)["id"], generate_large_file(1024), chat_id=chat["id"])
    assert resp.status_code == expected_status, resp.text


def test_upload_same_telegram_group_for_second_owner_succeeds(client, chat_access, engine):
    """Two owners can independently upload exports of the same Telegram group without colliding."""
    owner, _, other, _, _, _ = chat_access
    group = gen_telegram_group()
    target_chat = gen_chat(created_by=owner["id"])
    target_chat["internal_code"] = str(group["id"])
    with engine.cursor() as cur:
        insert_many(cur, "general.chats", [target_chat])
    engine.commit()

    resp = _upload(client, other["id"], json.dumps(group).encode())
    assert resp.status_code == HTTPStatus.OK, resp.text
    uploads = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_uploads WHERE user_id = %s", other["id"])
    assert uploads is not None and uploads["count"] == 1


@pytest.mark.parametrize(
    "declared_length",
    [
        pytest.param(None, id="declared-length-matches-body"),
        pytest.param(10, id="declared-length-understates-body"),
    ],
)
def test_upload_rejects_export_over_size_limit(client, chat_access, engine, monkeypatch, declared_length):
    from polarsen import env

    owner, _, _, _, _, _ = chat_access
    monkeypatch.setattr(env, "CHAT_UPLOAD_MAX_BYTES", 1024)

    resp = _upload(client, owner["id"], generate_large_file(2048), declared_length=declared_length)
    assert resp.status_code == HTTPStatus.CONTENT_TOO_LARGE
    uploads = fetch_one(engine, "SELECT count(*) AS count FROM general.chat_uploads")
    assert uploads is not None and uploads["count"] == 0
