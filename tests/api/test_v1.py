from contextlib import nullcontext
import datetime as dt
from http import HTTPStatus
import json

import pytest
from tracktolib.pg_sync import insert_many

from polarsen import env
from polarsen.api.v1 import SlidingWindowRateLimiter, ask_rate_limiter, search_rate_limiter
from polarsen.common import search as search_module
from polarsen.db.tokens import UserToken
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


def _vec(x: float, y: float = 0.0) -> list[float]:
    return [x, y] + [0.0] * 1022


@pytest.fixture
def v1_env(engine, aengine, loop):
    """Seed two users, four chats (incl. empty-name & quarantined), messages, embeddings, uploads, and PATs."""
    search_rate_limiter.reset()
    ask_rate_limiter.reset()
    tg_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    owner = gen_user(telegram_id="user-v1-owner")
    other = gen_user(telegram_id="user-v1-other")
    chat_a = gen_chat(created_by=owner["id"], quarantined=False)
    chat_b = gen_chat(created_by=owner["id"], quarantined=False)
    chat_b["name"] = ""  # DB allows empty chat names; listing must serialize them cleanly
    quarantined = gen_chat(created_by=owner["id"], quarantined=True)
    foreign_chat = gen_chat(created_by=other["id"], quarantined=False)

    cu_a = gen_chat_user(chat_id=chat_a["id"], chat_source_id=tg_id)
    cu_a["username"] = "alice"
    cu_b = gen_chat_user(chat_id=chat_b["id"], chat_source_id=tg_id)
    cu_b["username"] = "bob"
    cu_q = gen_chat_user(chat_id=quarantined["id"], chat_source_id=tg_id)
    cu_f = gen_chat_user(chat_id=foreign_chat["id"], chat_source_id=tg_id)

    # Deliberately insert an older backfilled message with a higher ID to verify (sent_at, id) ordering
    msgs_a = [
        gen_chat_message(
            chat_user_id=cu_a["id"],
            chat_id=chat_a["id"],
            message=text,
            sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=offset),
        )
        for offset, text in (
            (10, "hello world"),
            (20, "100% literal match"),
            (30, "third message"),
            (5, "backfilled oldest"),
        )
    ]
    msg_b = gen_chat_message(
        chat_user_id=cu_b["id"], chat_id=chat_b["id"], message="SECOND_OWNED", sent_at=DEFAULT_DATETIME
    )
    msg_q = gen_chat_message(
        chat_user_id=cu_q["id"], chat_id=quarantined["id"], message="QUARANTINED_SECRET", sent_at=DEFAULT_DATETIME
    )
    msg_f = gen_chat_message(
        chat_user_id=cu_f["id"], chat_id=foreign_chat["id"], message="FOREIGN_SECRET", sent_at=DEFAULT_DATETIME
    )
    method = gen_message_group_method(name="v2", internal_code="v2")
    group_a = gen_message_group(
        chat_id=chat_a["id"],
        group_method_id=method["id"],
        title="Alpha topic",
        summary="Alpha summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    group_b = gen_message_group(
        chat_id=chat_b["id"],
        group_method_id=method["id"],
        title="Beta topic",
        summary="Beta summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    group_q = gen_message_group(
        chat_id=quarantined["id"],
        group_method_id=method["id"],
        title="Quarantined topic",
        summary="Quarantined summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    group_f = gen_message_group(
        chat_id=foreign_chat["id"],
        group_method_id=method["id"],
        title="Foreign topic",
        summary="Foreign summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    links = [
        gen_message_group_chat(group_id=group_a["id"], chat_id=chat_a["id"], msg_id=msgs_a[0]["id"]),
        gen_message_group_chat(group_id=group_b["id"], chat_id=chat_b["id"], msg_id=msg_b["id"]),
        gen_message_group_chat(group_id=group_q["id"], chat_id=quarantined["id"], msg_id=msg_q["id"]),
        gen_message_group_chat(group_id=group_f["id"], chat_id=foreign_chat["id"], msg_id=msg_f["id"]),
    ]

    up_a = {**gen_chat_upload(user_id=owner["id"], chat_type_id=tg_id, chat_id=chat_a["id"]), "superseded": False}
    up_a["processed_at"] = DEFAULT_DATETIME
    up_b = {**gen_chat_upload(user_id=owner["id"], chat_type_id=tg_id, chat_id=chat_b["id"]), "superseded": False}
    up_b["processed_at"] = DEFAULT_DATETIME
    up_sup = {**gen_chat_upload(user_id=owner["id"], chat_type_id=tg_id, chat_id=quarantined["id"]), "superseded": True}
    up_sup["processed_at"] = DEFAULT_DATETIME

    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", [chat_a, chat_b, quarantined, foreign_chat])
        insert_many(cur, "general.chat_users", [cu_a, cu_b, cu_q, cu_f])
        insert_many(cur, "general.chat_messages", [*msgs_a, msg_b, msg_q, msg_f])
        insert_many(cur, "general.chat_uploads", [up_a, up_b, up_sup])
        insert_many(cur, "ai.message_group_methods", [method])
        insert_many(cur, "ai.message_groups", [group_a, group_b, group_q, group_f])
        insert_many(cur, "ai.message_group_chats", links)
        insert_many(
            cur,
            "ai.mistral_group_embeddings",
            [
                {"group_id": group_a["id"], "embedding": json.dumps(_vec(0.7, 0.3))},
                {"group_id": group_b["id"], "embedding": json.dumps(_vec(0.9, 0.1))},
                {"group_id": group_q["id"], "embedding": json.dumps(_vec(1.0, 0.0))},
                {"group_id": group_f["id"], "embedding": json.dumps(_vec(1.0, 0.0))},
            ],
        )
    engine.commit()

    async def _mint():
        full = await UserToken.create(
            aengine, user_id=owner["id"], name="full", scopes=("read", "ask", "upload", "keys", "tokens")
        )
        expiring = await UserToken.create(
            aengine,
            user_id=owner["id"],
            name="expiring",
            scopes=("read", "tokens"),
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=5),
        )
        scoped = await UserToken.create(
            aengine,
            user_id=owner["id"],
            name="read-chat-a",
            scopes=("read", "ask", "upload"),
            allowed_chat_ids=(chat_a["id"],),
        )
        other_tok = await UserToken.create(aengine, user_id=other["id"], name="other", scopes=("read", "tokens"))
        return full, expiring, scoped, other_tok

    full, expiring, scoped, other_tok = loop.run_until_complete(_mint())
    return {
        "owner": owner,
        "other": other,
        "chat_a": chat_a,
        "chat_b": chat_b,
        "quarantined": quarantined,
        "foreign_chat": foreign_chat,
        "msgs_a": msgs_a,
        "full": full.token,
        "full_id": full.record.id,
        "expiring": expiring.token,
        "expiring_id": expiring.record.id,
        "expiring_at": expiring.record.expires_at,
        "scoped": scoped.token,
        "other_tok_id": other_tok.record.id,
    }


def _hdr(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}" if token else ""}


@pytest.mark.parametrize(
    "token_key,path,expected_status",
    [
        pytest.param(None, "/v1/me", HTTPStatus.UNAUTHORIZED, id="missing-bearer"),
        pytest.param("internal", "/v1/me", HTTPStatus.UNAUTHORIZED, id="internal-token-rejected"),
        pytest.param("scoped", "/v1/keys", HTTPStatus.FORBIDDEN, id="missing-scope-rejected"),
        pytest.param("scoped", "/v1/me", HTTPStatus.OK, id="valid-pat-me"),
        pytest.param("scoped", "/v1/models", HTTPStatus.OK, id="valid-pat-models"),
    ],
)
def test_v1_auth_and_scopes(client, v1_env, token_key, path, expected_status):
    headers = {} if token_key == "internal" else _hdr(None if token_key is None else v1_env[token_key])
    resp = client.get(path, headers=headers)
    assert resp.status_code == expected_status, resp.text


@pytest.mark.parametrize(
    "token_key,chat_key,expected_status",
    [
        pytest.param("scoped", "chat_a", HTTPStatus.OK, id="scoped-allowed-chat"),
        pytest.param("scoped", "chat_b", HTTPStatus.NOT_FOUND, id="scoped-excluded-owned-chat"),
        pytest.param("scoped", "quarantined", HTTPStatus.NOT_FOUND, id="scoped-quarantined-chat"),
        pytest.param("scoped", "foreign_chat", HTTPStatus.NOT_FOUND, id="scoped-foreign-chat"),
        pytest.param("full", "chat_b", HTTPStatus.OK, id="full-empty-name-chat"),
        pytest.param("full", "quarantined", HTTPStatus.NOT_FOUND, id="full-quarantined-chat"),
        pytest.param("full", "foreign_chat", HTTPStatus.NOT_FOUND, id="full-foreign-chat"),
    ],
)
def test_v1_chat_detail_isolation(client, v1_env, token_key, chat_key, expected_status):
    resp = client.get(f"/v1/chats/{v1_env[chat_key]['id']}", headers=_hdr(v1_env[token_key]))
    assert resp.status_code == expected_status


def test_v1_chats_list_and_messages_pagination(client, v1_env):
    scoped_hdr = _hdr(v1_env["scoped"])
    full_hdr = _hdr(v1_env["full"])
    chat_a_id = v1_env["chat_a"]["id"]
    chat_b_id = v1_env["chat_b"]["id"]

    chats = client.get("/v1/chats", headers=scoped_hdr).json()
    assert [c["id"] for c in chats] == [chat_a_id]
    assert chats[0]["message_count"] == 4 and chats[0]["embedded_group_count"] == 1
    assert sorted(c["id"] for c in client.get("/v1/chats", headers=full_hdr).json()) == sorted([chat_a_id, chat_b_id])

    # Chronological (sent_at, id) pagination places backfilled oldest message last in DESC order
    page1 = client.get(f"/v1/chats/{chat_a_id}/messages", params={"limit": 2}, headers=scoped_hdr).json()
    assert [m["message"] for m in page1["messages"]] == ["third message", "100% literal match"]
    assert page1["has_more"] is True and page1["next_cursor"] is not None
    page2 = client.get(
        f"/v1/chats/{chat_a_id}/messages", params={"limit": 2, "before_id": page1["next_cursor"]}, headers=scoped_hdr
    ).json()
    assert [m["message"] for m in page2["messages"]] == ["hello world", "backfilled oldest"]
    assert page2["has_more"] is False

    literal_pct = client.get(f"/v1/chats/{chat_a_id}/messages", params={"q": "100%"}, headers=scoped_hdr).json()
    assert [m["message"] for m in literal_pct["messages"]] == ["100% literal match"]

    anchor_id = v1_env["msgs_a"][0]["id"]  # "hello world" (offset 10, between offset 5 and offset 20)
    around = client.get(
        f"/v1/chats/{chat_a_id}/messages", params={"around_id": anchor_id, "window": 1}, headers=scoped_hdr
    ).json()
    assert [m["message"] for m in around["messages"]] == ["backfilled oldest", "hello world", "100% literal match"]
    assert (
        client.get(
            f"/v1/chats/{chat_a_id}/messages", params={"around_id": anchor_id, "q": "hello"}, headers=scoped_hdr
        ).status_code
        == HTTPStatus.UNPROCESSABLE_CONTENT
    )


def test_v1_search_scoping_missing_key_and_rate_limit(client, v1_env, monkeypatch):
    async def _fake_embed(_q, **_kwargs):
        return [_vec(1.0, 0.0)], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setitem(search_module._EMBEDDINGS_FNS, "mistral", _fake_embed)
    monkeypatch.setattr(search_rate_limiter, "max_requests", 3)
    search_rate_limiter.reset()

    full_hdr = _hdr(v1_env["full"])
    scoped_hdr = _hdr(v1_env["scoped"])

    monkeypatch.setattr(env, "MISTRAL_API_KEY", None)
    missing = client.post("/v1/search", json={"query": "alpha"}, headers=full_hdr)
    assert missing.status_code == HTTPStatus.BAD_REQUEST and missing.json()["error_code"] == "missing_api_key"

    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")
    assert (
        client.post(
            "/v1/search", json={"query": "secret", "chat_id": v1_env["foreign_chat"]["id"]}, headers=full_hdr
        ).status_code
        == HTTPStatus.NOT_FOUND
    )
    assert (
        client.post(
            "/v1/search", json={"query": "secret", "chat_id": v1_env["quarantined"]["id"]}, headers=full_hdr
        ).status_code
        == HTTPStatus.NOT_FOUND
    )

    all_hits = client.post("/v1/search", json={"query": "topic"}, headers=full_hdr).json()["results"]
    assert [h["chat_id"] for h in all_hits] == [v1_env["chat_b"]["id"], v1_env["chat_a"]["id"]]

    scoped_hits = client.post("/v1/search", json={"query": "topic", "limit": 1}, headers=scoped_hdr).json()["results"]
    assert [h["chat_id"] for h in scoped_hits] == [v1_env["chat_a"]["id"]]

    limited = client.post("/v1/search", json={"query": "topic"}, headers=full_hdr)
    assert limited.status_code == HTTPStatus.TOO_MANY_REQUESTS and int(limited.headers["Retry-After"]) >= 1


@pytest.mark.parametrize(
    "token_key,params,expected_status",
    [
        pytest.param("scoped", {"filename": "export.json"}, HTTPStatus.FORBIDDEN, id="chat-restricted-pat-forbidden"),
        pytest.param(
            "full",
            {"filename": "bad-mime.json", "mime_type": "a" * 100},
            HTTPStatus.UNPROCESSABLE_CONTENT,
            id="mime-type-100-rejected",
        ),
        pytest.param(
            "full",
            {"filename": "dir/export.json", "mime_type": "a" * 99},
            HTTPStatus.CREATED,
            id="mime-type-99-created",
        ),
    ],
)
def test_v1_upload_validation_and_real_s3_roundtrip(client, minio_client, v1_env, token_key, params, expected_status):
    """Upload validation, S3 storage, duplicate 409 cleanup, and allowlist listing run against real PG + MinIO S3."""
    bucket = env.CHAT_UPLOADS_S3_BUCKET
    assert bucket is not None
    prefix = f"{v1_env['owner']['id']}/"
    keys_before = {obj.object_name for obj in minio_client.list_objects(bucket, prefix=prefix, recursive=True)}

    payload = b'{"id": 1, "name": "Test", "type": "private_group", "messages": []}'
    resp = client.post("/v1/uploads", params=params, content=payload, headers=_hdr(v1_env[token_key]))
    assert resp.status_code == expected_status

    keys_after = {obj.object_name for obj in minio_client.list_objects(bucket, prefix=prefix, recursive=True)}
    if expected_status != HTTPStatus.CREATED:
        assert keys_after == keys_before
        return

    assert resp.json()["filename"] == "export.json"
    new_keys = keys_after - keys_before
    assert len(new_keys) == 1
    created_key = next(iter(new_keys))

    # Duplicate payload hits real PG UniqueViolationError -> 409 and deletes the duplicate object on real S3
    dup = client.post("/v1/uploads", params={"filename": "export.json"}, content=payload, headers=_hdr(v1_env["full"]))
    assert dup.status_code == HTTPStatus.CONFLICT
    keys_after_dup = {obj.object_name for obj in minio_client.list_objects(bucket, prefix=prefix, recursive=True)}
    assert keys_after_dup == keys_after

    stored_obj = minio_client.get_object(bucket, created_key)
    try:
        assert stored_obj.read() == payload
    finally:
        stored_obj.close()
        stored_obj.release_conn()

    assert [u["chat_id"] for u in client.get("/v1/uploads", headers=_hdr(v1_env["scoped"])).json()] == [
        v1_env["chat_a"]["id"]
    ]
    full_ups = client.get("/v1/uploads", headers=_hdr(v1_env["full"])).json()
    assert len(full_ups) == 3 and full_ups[0]["status"] == "pending"


def test_v1_keys_and_ask_isolation(client, v1_env, monkeypatch):
    full_hdr = _hdr(v1_env["full"])
    scoped_hdr = _hdr(v1_env["scoped"])
    chat_a_id = v1_env["chat_a"]["id"]

    monkeypatch.setattr(env, "MISTRAL_API_KEY", None)
    assert client.get("/v1/keys", headers=full_hdr).json()["keys"]["openai"] is False
    assert (
        client.post(
            f"/v1/chats/{chat_a_id}/ask", json={"question": "hi", "model": "gpt-6-luna"}, headers=full_hdr
        ).status_code
        == HTTPStatus.BAD_REQUEST
    )
    assert (
        client.put("/v1/keys/openai", json={"api_key": "sk-v1-secret"}, headers=full_hdr).status_code == HTTPStatus.OK
    )
    keys_body = client.get("/v1/keys", headers=full_hdr).json()
    assert keys_body["keys"]["openai"] is True and "sk-v1-secret" not in json.dumps(keys_body)

    no_rag = client.post(f"/v1/chats/{chat_a_id}/ask", json={"question": "hi", "model": "gpt-6-luna"}, headers=full_hdr)
    assert no_rag.status_code == HTTPStatus.BAD_REQUEST and no_rag.json()["error_code"] == "missing_api_key"

    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")
    rag_calls = 0

    class _FakeSession:
        async def ask_rag(self, **_kwargs):
            nonlocal rag_calls
            rag_calls += 1
            return "v1 answer", {"results": []}

    monkeypatch.setattr("polarsen.api.v1.ChatSession.get_session", lambda **_kwargs: _FakeSession())
    denied_ask = client.post(
        f"/v1/chats/{v1_env['chat_b']['id']}/ask", json={"question": "hi", "model": "gpt-6-luna"}, headers=scoped_hdr
    )
    assert denied_ask.status_code == HTTPStatus.NOT_FOUND and rag_calls == 0

    ask_resp = client.post(
        f"/v1/chats/{chat_a_id}/ask", json={"question": "hi", "model": "gpt-6-luna"}, headers=full_hdr
    )
    assert ask_resp.status_code == HTTPStatus.OK and ask_resp.json()["response"] == "v1 answer" and rag_calls == 1
    assert client.delete("/v1/keys/openai", headers=full_hdr).status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    "caller_key,body_factory,expected_status",
    [
        pytest.param(
            "full",
            lambda e: {"name": "typo", "scopes": ["read"], "allowedChatIds": [e["chat_a"]["id"]]},
            HTTPStatus.UNPROCESSABLE_CONTENT,
            id="extra-field-rejected",
        ),
        pytest.param(
            "full",
            lambda _e: {"name": "empty-allowlist", "scopes": ["read"], "allowed_chat_ids": []},
            HTTPStatus.UNPROCESSABLE_CONTENT,
            id="empty-allowlist-rejected",
        ),
        pytest.param(
            "expiring",
            lambda _e: {"name": "too-long", "scopes": ["read"], "expires_in_days": 30},
            HTTPStatus.FORBIDDEN,
            id="expiry-escalation-rejected",
        ),
        pytest.param(
            "expiring",
            lambda _e: {"name": "inherited", "scopes": ["read"]},
            HTTPStatus.CREATED,
            id="expiry-inherited",
        ),
    ],
)
def test_v1_token_creation_rules(client, v1_env, caller_key, body_factory, expected_status):
    resp = client.post("/v1/tokens", json=body_factory(v1_env), headers=_hdr(v1_env[caller_key]))
    assert resp.status_code == expected_status
    if expected_status == HTTPStatus.CREATED:
        assert dt.datetime.fromisoformat(resp.json()["expires_at"]) == v1_env["expiring_at"]


def test_v1_token_attenuation_and_revocation_envelope(client, v1_env):
    full_hdr = _hdr(v1_env["full"])
    chat_a_id = v1_env["chat_a"]["id"]

    child = client.post(
        "/v1/tokens",
        json={"name": "child", "scopes": ["read", "tokens"], "allowed_chat_ids": [chat_a_id]},
        headers=full_hdr,
    )
    assert child.status_code == HTTPStatus.CREATED
    child_hdr = _hdr(child.json()["token"])

    assert (
        client.post("/v1/tokens", json={"name": "esc-scope", "scopes": ["keys"]}, headers=child_hdr).status_code
        == HTTPStatus.FORBIDDEN
    )
    assert (
        client.post("/v1/tokens", json={"name": "esc-chats", "scopes": ["read"]}, headers=child_hdr).status_code
        == HTTPStatus.FORBIDDEN
    )
    assert {t["id"] for t in client.get("/v1/tokens", headers=child_hdr).json()} == {child.json()["id"]}
    assert client.delete(f"/v1/tokens/{v1_env['full_id']}", headers=child_hdr).status_code == HTTPStatus.NOT_FOUND
    assert client.delete(f"/v1/tokens/{v1_env['expiring_id']}", headers=child_hdr).status_code == HTTPStatus.NOT_FOUND
    assert client.delete(f"/v1/tokens/{v1_env['other_tok_id']}", headers=full_hdr).status_code == HTTPStatus.NOT_FOUND
    assert client.delete(f"/v1/tokens/{child.json()['id']}", headers=full_hdr).status_code == HTTPStatus.OK


@pytest.mark.parametrize(
    "max_requests,window_seconds,expected_exc",
    [
        pytest.param(0, 60.0, pytest.raises(ValueError), id="zero-limit"),
        pytest.param(-1, 60.0, pytest.raises(ValueError), id="negative-limit"),
        pytest.param(1, 0.0, pytest.raises(ValueError), id="zero-window"),
        pytest.param(1, -5.0, pytest.raises(ValueError), id="negative-window"),
        pytest.param(1, float("nan"), pytest.raises(ValueError), id="nan-window"),
        pytest.param(1, float("inf"), pytest.raises(ValueError), id="inf-window"),
        pytest.param(1, 1.0, nullcontext(), id="valid-minimum"),
    ],
)
def test_rate_limiter_rejects_non_positive_config(max_requests: int, window_seconds: float, expected_exc):
    """Startup rate-limiter config must reject zero/negative/non-finite limits or windows."""
    with expected_exc:
        limiter = SlidingWindowRateLimiter(max_requests=max_requests, window_seconds=window_seconds)
        assert limiter.check(1) is None
