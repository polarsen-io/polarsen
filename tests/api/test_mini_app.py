import base64
import datetime as dt
import json
from http import HTTPStatus
from urllib.parse import urlencode

import msgspec
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tracktolib.pg_sync import insert_many

from polarsen import env
from polarsen.api import mini_app
from tests.data.db import (
    DEFAULT_DATETIME,
    gen_chat,
    gen_chat_message,
    gen_chat_user,
    gen_message_group,
    gen_message_group_method,
    gen_user,
    load_chat_types,
)

BOT_ID = 123456
ALLOWED_USER = 42
_KEY = Ed25519PrivateKey.generate()


@pytest.fixture
def mini_app_on(monkeypatch):
    monkeypatch.setattr(mini_app, "TELEGRAM_PUBLIC_KEY", _KEY.public_key())
    monkeypatch.setattr(env, "TELEGRAM_BOT_ID", BOT_ID)
    monkeypatch.setattr(env, "MINI_APP_USERS", frozenset({ALLOWED_USER}))


def _init_data(
    *,
    bot_id: int = BOT_ID,
    user_id: int = ALLOWED_USER,
    age: dt.timedelta = dt.timedelta(),
    auth_date: int | None = None,
) -> str:
    """Sign what Telegram would send for user_id."""
    user = {"id": user_id, "first_name": "Zoé & Co", "language_code": "fr", "allows_write_to_pm": True}
    fields = {
        "auth_date": str(auth_date or int((dt.datetime.now(dt.UTC) - age).timestamp())),
        "query_id": "AAE",
        "user": msgspec.json.encode(user).decode(),
    }
    signed = f"{bot_id}:WebAppData\n" + "\n".join(f"{name}={fields[name]}" for name in sorted(fields))
    signature = base64.urlsafe_b64encode(_KEY.sign(signed.encode())).decode().rstrip("=")
    return urlencode(fields | {"hash": "0" * 64, "signature": signature})


@pytest.mark.parametrize(
    "init_data,expected",
    [
        pytest.param(_init_data(), HTTPStatus.OK, id="signed-by-telegram"),
        pytest.param(_init_data().replace("AAE", "AAF"), HTTPStatus.UNAUTHORIZED, id="altered"),
        pytest.param(
            _init_data() + "&user=%7B%22id%22%3A42%7D", HTTPStatus.UNAUTHORIZED, id="user-added-after-signing"
        ),
        pytest.param(_init_data().partition("&signature=")[0], HTTPStatus.UNAUTHORIZED, id="no-signature"),
        pytest.param(_init_data(bot_id=BOT_ID + 1), HTTPStatus.UNAUTHORIZED, id="for-another-bot"),
        pytest.param(_init_data(age=dt.timedelta(minutes=11)), HTTPStatus.UNAUTHORIZED, id="too-old"),
        pytest.param(_init_data(age=dt.timedelta(minutes=-5)), HTTPStatus.UNAUTHORIZED, id="from-the-future"),
        pytest.param(_init_data(auth_date=10**18), HTTPStatus.UNAUTHORIZED, id="impossible-date"),
        pytest.param(_init_data(user_id=ALLOWED_USER + 1), HTTPStatus.FORBIDDEN, id="account-not-allowed"),
        pytest.param("", HTTPStatus.UNPROCESSABLE_ENTITY, id="empty"),
    ],
)
def test_telegram_session(mini_app_on, client, monkeypatch, init_data: str, expected: HTTPStatus):
    """A refused sign-in never reaches the database, and an accepted one needs no token."""
    if expected != HTTPStatus.OK:
        monkeypatch.setattr(mini_app, "acquire_conn", lambda: pytest.fail("connection taken"))
    resp = client.post("/v1/telegram/session", json={"init_data": init_data}, headers={"Authorization": ""})
    assert resp.status_code == expected
    if expected == HTTPStatus.OK:
        assert resp.json() == {"first_name": "Zoé & Co", "chats": []}
        assert resp.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "api_keys,sorter,selected,waiting_state",
    [
        pytest.param({"mistral": "k"}, "polarsen", "ready", "indexing", id="ready-one-selected"),
        pytest.param({"mistral": "k"}, "polarsen", "waiting", "indexing", id="waiting-one-selected"),
        pytest.param(
            {"mistral": " ", "x": "k"},
            "polarsen",
            "other",
            "needs_ai_key",
            id="no-usable-key-and-foreign-chat-selected",
        ),
        pytest.param(None, "polarsen", None, "needs_ai_key", id="never-chose-anything"),
        pytest.param(None, "agent", None, "indexing", id="own-agent-needs-no-key"),
    ],
)
def test_session_lists_own_chats(
    mini_app_on, client, engine, api_keys, sorter: str, selected: str | None, waiting_state: str
):
    user = gen_user(telegram_id=f"user{ALLOWED_USER}", api_keys=api_keys, sorter=sorter)
    other = gen_user(telegram_id="user43")
    chats = {
        "ready": gen_chat(created_by=user["id"], meta={"status": "done"}),
        "waiting": gen_chat(created_by=user["id"]),
        "quarantined": gen_chat(created_by=user["id"], quarantined=True),
        "other": gen_chat(created_by=other["id"], meta={"status": "done"}),
    }
    if selected is not None:
        user["meta"] = {"selected_chat_id": chats[selected]["id"]}
    chat_type = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    method = gen_message_group_method()
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [user, other])
        insert_many(cur, "ai.message_group_methods", [method])
        for chat in chats.values():
            insert_many(cur, "general.chats", [chat])
        for name in ("ready", "other"):
            sender = gen_chat_user(chats[name]["id"], chat_type)
            groups = [gen_message_group(chats[name]["id"], method["id"]) for _ in range(2)]
            insert_many(cur, "general.chat_users", [sender])
            insert_many(
                cur, "general.chat_messages", [gen_chat_message(sender["id"], chats[name]["id"]) for _ in range(3)]
            )
            insert_many(cur, "ai.message_groups", groups)
            embedding = json.dumps([1.0] + [0.0] * 1023)
            insert_many(
                cur, "ai.mistral_group_embeddings", [{"group_id": g["id"], "embedding": embedding} for g in groups]
            )
    engine.commit()

    resp = client.post("/v1/telegram/session", json={"init_data": _init_data()})

    assert resp.status_code == HTTPStatus.OK, resp.text
    listed = {chat.pop("id"): chat for chat in resp.json()["chats"]}
    if selected in ("ready", "waiting"):
        assert next(iter(listed)) == chats[selected]["id"]
    assert listed == {
        chats[name]["id"]: {
            "name": chats[name]["name"],
            "cutoff_date": cutoff_date,
            "message_count": nb_messages,
            "discussion_count": nb_discussions,
            "state": state,
            "is_selected": name == selected,
        }
        for name, cutoff_date, nb_messages, nb_discussions, state in (
            ("ready", DEFAULT_DATETIME.date().isoformat(), 3, 2, "ready"),
            ("waiting", None, 0, 0, waiting_state),
        )
    }


@pytest.mark.parametrize("path", ["/app", "/app/app.js", "/app/app.css"])
def test_page_is_served_with_its_policy(mini_app_on, anon_client, path: str):
    resp = anon_client.get(path)
    assert resp.status_code == HTTPStatus.OK
    policy = resp.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy
    assert "frame-ancestors https://web.telegram.org" in policy


@pytest.mark.parametrize(
    "setting,value",
    [
        pytest.param("MINI_APP_USERS", frozenset(), id="no-account-allowed"),
        pytest.param("TELEGRAM_BOT_ID", None, id="no-bot"),
    ],
)
def test_mini_app_off(mini_app_on, anon_client, monkeypatch, setting: str, value):
    monkeypatch.setattr(env, setting, value)
    assert anon_client.get("/app").status_code == HTTPStatus.NOT_FOUND
    resp = anon_client.post("/v1/telegram/session", json={"init_data": _init_data()})
    assert resp.status_code == HTTPStatus.NOT_FOUND
