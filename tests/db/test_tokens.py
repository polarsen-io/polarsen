import datetime as dt
from contextlib import nullcontext

import pytest
from tracktolib.pg_sync import fetch_one, insert_many

from polarsen.db.tokens import (
    TOKEN_PREFIX,
    create_user_token,
    hash_token,
    list_user_tokens,
    revoke_user_token,
    verify_user_token,
)
from tests.data.db import gen_user


@pytest.mark.parametrize(
    "case,expected_valid",
    [
        pytest.param("active", True, id="active-token"),
        pytest.param("expired", False, id="expired-token"),
        pytest.param("revoked", False, id="revoked-token"),
        pytest.param("non-pat", False, id="non-pat-rejected"),
        pytest.param("unknown-pat", False, id="unknown-pat-rejected"),
    ],
)
def test_token_verification(engine, aengine, loop, case, expected_valid):
    owner = gen_user(telegram_id="user-tok-owner")
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner])
    engine.commit()

    async def _run():
        expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1) if case == "expired" else None
        created = await create_user_token(
            aengine,
            user_id=owner["id"],
            name="cli-laptop",
            scopes=("read", "ask"),
            allowed_chat_ids=(10, 20),
            expires_at=expires_at,
        )
        assert created.token.startswith(TOKEN_PREFIX)
        if case == "revoked":
            assert await revoke_user_token(aengine, created.record.id, user_id=owner["id"]) is True
        candidate = (
            "internal-shared-secret"
            if case == "non-pat"
            else f"{TOKEN_PREFIX}{'x' * 40}"
            if case == "unknown-pat"
            else created.token
        )
        auth = await verify_user_token(aengine, candidate)
        return created, auth

    created, auth = loop.run_until_complete(_run())
    row = fetch_one(
        engine,
        "SELECT token_hash, token_prefix, last_used_at FROM general.user_tokens WHERE id = %s",
        created.record.id,
    )
    assert row is not None
    assert row["token_hash"] == hash_token(created.token)
    assert created.token not in row["token_hash"] and created.token != row["token_prefix"]

    if expected_valid:
        assert auth is not None
        assert auth.user_id == owner["id"]
        assert auth.has_scope("read") and auth.has_scope("ask") and not auth.has_scope("upload")
        assert auth.allows_chat(10) and not auth.allows_chat(99)
        assert row["last_used_at"] is not None
    else:
        assert auth is None


def test_revoke_and_list_enforce_owner(engine, aengine, loop):
    owner = gen_user(telegram_id="user-tok-a")
    other = gen_user(telegram_id="user-tok-b")
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
    engine.commit()

    async def _run():
        created = await create_user_token(aengine, user_id=owner["id"], name="mcp")
        assert await revoke_user_token(aengine, created.record.id, user_id=other["id"]) is False
        assert await verify_user_token(aengine, created.token) is not None
        assert await revoke_user_token(aengine, created.record.id, user_id=owner["id"]) is True
        active = await list_user_tokens(aengine, owner["id"])
        all_tokens = await list_user_tokens(aengine, owner["id"], include_revoked=True)
        return active, all_tokens

    active, all_tokens = loop.run_until_complete(_run())
    assert active == []
    assert len(all_tokens) == 1 and all_tokens[0].revoked_at is not None


@pytest.mark.parametrize(
    "name,scopes,allowed_chat_ids,expect_error",
    [
        pytest.param("ok", ("read",), None, False, id="valid"),
        pytest.param("   ", ("read",), None, True, id="blank-name"),
        pytest.param("bad-scope", ("admin",), None, True, id="unknown-scope"),
        pytest.param("no-scope", (), None, True, id="empty-scopes"),
        pytest.param("empty-chats", ("read",), (), True, id="empty-chat-allowlist"),
    ],
)
def test_create_user_token_validation(engine, aengine, loop, name, scopes, allowed_chat_ids, expect_error):
    owner = gen_user(telegram_id="user-tok-val")
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner])
    engine.commit()

    ctx = pytest.raises(ValueError) if expect_error else nullcontext()
    with ctx:
        loop.run_until_complete(
            create_user_token(aengine, user_id=owner["id"], name=name, scopes=scopes, allowed_chat_ids=allowed_chat_ids)
        )
