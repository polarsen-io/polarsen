import asyncio
import datetime as dt
from http import HTTPStatus
import logging

import pytest
from tracktolib.pg_sync import fetch_all, insert_many

from polarsen import env
from polarsen.api.models import MODELS
from polarsen.api.v1 import ask_rate_limiter
from polarsen.db.identities import LINK_CODE_MAX_ATTEMPTS, IdentityLinkCode, UserIdentity
from polarsen.db.tokens import UserToken
from polarsen.slack_bot import app as app_module, slack as slack_module
from polarsen.slack_bot.app import SlackApp
from polarsen.slack_bot.data import ApiResponse, PolarsenApi
from polarsen.slack_bot.slack import SlackClient
from tests.data.db import gen_chat, gen_user
from tests.slack_bot.fakes import APP_TOKEN, BOT_TOKEN, FakeSlack, dm, slash

_TEAM = "T0TEAM"
_ASKER = {"team_id": _TEAM, "slack_user_id": "U0ASKER"}
_STRANGER = {"team_id": _TEAM, "slack_user_id": "U0STRANGER"}
_ANSWER = "Per **Ada** & <@U0VICTIM>: see [the doc](https://docs.example/a)"


@pytest.fixture
def slack_env(engine, aengine, loop, monkeypatch):
    """Seed an owner with two chats, another user with one, their tokens, and a stubbed LLM recording its calls."""
    ask_rate_limiter.reset()
    owner = gen_user(telegram_id="user-slack-owner", meta={"selected_chat_id": None})
    other = gen_user(telegram_id="user-slack-other")
    chat_a = gen_chat(created_by=owner["id"], quarantined=False)
    chat_b = gen_chat(created_by=owner["id"], quarantined=False)
    foreign_chat = gen_chat(created_by=other["id"], quarantined=False)
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", [chat_a, chat_b, foreign_chat])
    engine.commit()

    async def _mint() -> dict[str, str]:
        scopes = ("read", "ask", "tokens", "keys")
        full = await UserToken.create(aengine, user_id=owner["id"], name="full", scopes=scopes)
        restricted = await UserToken.create(
            aengine, user_id=owner["id"], name="one-chat", scopes=scopes, allowed_chat_ids=(chat_a["id"],)
        )
        no_tokens = await UserToken.create(aengine, user_id=owner["id"], name="no-tokens", scopes=("read", "ask"))
        expiring = await UserToken.create(
            aengine,
            user_id=owner["id"],
            name="expiring",
            scopes=scopes,
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=5),
        )
        other_full = await UserToken.create(aengine, user_id=other["id"], name="other", scopes=scopes)
        return {
            "full": full.token,
            "restricted": restricted.token,
            "no_tokens": no_tokens.token,
            "expiring": expiring.token,
            "other": other_full.token,
        }

    asked: list[int] = []

    class _FakeChatSession:
        async def ask_rag(self, *, chat_id: int, **_kwargs: object):
            asked.append(chat_id)
            return _ANSWER, {"results": []}

    monkeypatch.setattr("polarsen.api.v1.ChatSession.get_session", lambda **_kwargs: _FakeChatSession())
    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")
    return {
        "owner": owner,
        "other": other,
        "chat_a": chat_a,
        "chat_b": chat_b,
        "foreign_chat": foreign_chat,
        "tokens": loop.run_until_complete(_mint()),
        "asked": asked,
    }


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _new_code(client, who: dict[str, str] = _ASKER) -> str:
    resp = client.post("/slack/link-codes", params=who, json={"workspace_name": "Acme", "account_name": "asker"})
    assert resp.status_code == HTTPStatus.CREATED, resp.text
    return resp.json()["code"]


def _wrong_code(code: str) -> str:
    """Return a code with the same prefix as code and another secret part."""
    return code[:-1] + ("B" if code[-1] == "A" else "A")


def _linked_users(engine) -> dict[str, int]:
    rows = fetch_all(engine, "SELECT external_id, user_id FROM general.user_identities WHERE provider = 'slack'")
    return {row["external_id"]: row["user_id"] for row in rows}


def _expire(engine, _client, code: str) -> str:
    with engine.cursor() as cur:
        cur.execute("UPDATE general.identity_link_codes SET expires_at = now() - interval '1 second'")
    engine.commit()
    return code


def _use_up(_engine, client, code: str, token: str) -> str:
    resp = client.post("/v1/link", json={"code": code, "confirm": True}, headers=_hdr(token))
    assert resp.status_code == HTTPStatus.OK and resp.json()["linked"] is True
    client.delete("/slack/link", params=_ASKER)
    return code


def _guess_too_often(_engine, client, code: str, token: str) -> str:
    for _ in range(LINK_CODE_MAX_ATTEMPTS):
        resp = client.post("/v1/link", json={"code": _wrong_code(code), "confirm": True}, headers=_hdr(token))
        assert resp.status_code == HTTPStatus.NOT_FOUND
    return code


def _link_to_other(engine, _client, code: str, other_id: int) -> str:
    with engine.cursor() as cur:
        insert_many(
            cur,
            "general.user_identities",
            [{"user_id": other_id, "provider": "slack", "external_id": f"{_TEAM}:U0ASKER"}],
        )
    engine.commit()
    return code


@pytest.mark.parametrize(
    "token,prepare,expected_status,expected_owner",
    [
        pytest.param("full", None, HTTPStatus.OK, "owner", id="ok"),
        pytest.param(
            "full", lambda e, c, code, env_: code.replace("-", " ").lower(), HTTPStatus.OK, "owner", id="typed"
        ),
        pytest.param("full", lambda e, c, code, env_: _expire(e, c, code), HTTPStatus.NOT_FOUND, None, id="expired"),
        pytest.param(
            "full",
            lambda e, c, code, env_: _use_up(e, c, code, env_["tokens"]["full"]),
            HTTPStatus.NOT_FOUND,
            None,
            id="reused",
        ),
        pytest.param("full", lambda e, c, code, env_: _wrong_code(code), HTTPStatus.NOT_FOUND, None, id="wrong-code"),
        pytest.param("full", lambda e, c, code, env_: "not a code", HTTPStatus.NOT_FOUND, None, id="malformed-code"),
        pytest.param(
            "full",
            lambda e, c, code, env_: _guess_too_often(e, c, code, env_["tokens"]["other"]),
            HTTPStatus.NOT_FOUND,
            None,
            id="too-many-attempts",
        ),
        pytest.param("restricted", None, HTTPStatus.FORBIDDEN, None, id="chat-restricted-token"),
        pytest.param("no_tokens", None, HTTPStatus.FORBIDDEN, None, id="token-without-tokens-scope"),
        pytest.param("expiring", None, HTTPStatus.FORBIDDEN, None, id="expiring-token"),
        pytest.param(
            "full",
            lambda e, c, code, env_: _link_to_other(e, c, code, env_["other"]["id"]),
            HTTPStatus.CONFLICT,
            "other",
            id="slack-user-linked-to-someone-else",
        ),
    ],
)
def test_link_slack_account(client, engine, slack_env, token, prepare, expected_status, expected_owner):
    code = _new_code(client)
    stored = fetch_all(engine, "SELECT code_prefix, code_hash FROM general.identity_link_codes")
    # Only a hash of the code is kept
    assert [(row["code_prefix"], row["code_hash"]) for row in stored] == [
        (code[:4], IdentityLinkCode.hash_code(code.replace("-", "")))
    ]
    submitted = prepare(engine, client, code, slack_env) if prepare else code
    headers = _hdr(slack_env["tokens"][token])

    # Looking at who a code belongs to never links anything
    preview = client.post("/v1/link", json={"code": submitted}, headers=headers)
    assert preview.status_code == expected_status, preview.text
    if expected_status == HTTPStatus.OK:
        assert preview.json() == {
            "provider": "slack",
            "workspace_id": _TEAM,
            "workspace_name": "Acme",
            "account_id": "U0ASKER",
            "account_name": "asker",
            "linked": False,
        }
        assert _linked_users(engine) == {}

    confirmed = client.post("/v1/link", json={"code": submitted, "confirm": True}, headers=headers)
    assert confirmed.status_code == expected_status, confirmed.text
    expected = {f"{_TEAM}:U0ASKER": slack_env[expected_owner]["id"]} if expected_owner else {}
    assert _linked_users(engine) == expected
    if expected_status != HTTPStatus.OK:
        return
    assert confirmed.json()["linked"] is True
    # A used code is gone, and a linked Slack user is not handed another one
    assert client.post("/v1/link", json={"code": submitted}, headers=headers).status_code == HTTPStatus.NOT_FOUND
    assert client.post("/slack/link-codes", params=_ASKER, json={}).status_code == HTTPStatus.CONFLICT

    # The owner sees and removes the link without Slack; nobody else does
    tokens = slack_env["tokens"]
    path = f"/v1/links/slack/{_TEAM}/U0ASKER"
    listed = client.get("/v1/links", headers=_hdr(tokens["no_tokens"]))
    assert listed.status_code == HTTPStatus.OK
    assert [{k: v for k, v in link.items() if k != "created_at"} for link in listed.json()] == [
        {
            "provider": "slack",
            "workspace_id": _TEAM,
            "workspace_name": "Acme",
            "account_id": "U0ASKER",
            "account_name": "asker",
        }
    ]
    assert client.get("/v1/links", headers=_hdr(tokens["other"])).json() == []
    for method, url, token_name, status_code in (
        ("GET", "/v1/links", "restricted", HTTPStatus.FORBIDDEN),
        ("DELETE", path, "restricted", HTTPStatus.FORBIDDEN),
        ("DELETE", path, "no_tokens", HTTPStatus.FORBIDDEN),
        ("DELETE", path, "other", HTTPStatus.NOT_FOUND),
        ("DELETE", f"/v1/links/slack/{_TEAM}/U0NOBODY", "full", HTTPStatus.NOT_FOUND),
    ):
        resp = client.request(method, url, headers=_hdr(tokens[token_name]))
        assert resp.status_code == status_code, (method, url, token_name)
    assert _linked_users(engine) == expected
    assert client.delete(path, headers=headers).status_code == HTTPStatus.OK
    assert _linked_users(engine) == {} and client.get("/v1/links", headers=headers).json() == []
    assert client.get("/slack/chats", params=_ASKER).status_code == HTTPStatus.NOT_FOUND


def test_link_code_is_dropped_when_linked_meanwhile(client, engine, slack_env, monkeypatch):
    create = IdentityLinkCode.create

    async def _create_then_link(conn, **kwargs) -> str:
        code = await create(conn, **kwargs)
        _link_to_other(engine, client, code, slack_env["other"]["id"])
        return code

    monkeypatch.setattr(IdentityLinkCode, "create", _create_then_link)
    resp = client.post("/slack/link-codes", params=_ASKER, json={})
    assert resp.status_code == HTTPStatus.CONFLICT and resp.json()["error_code"] == "already_exists", resp.text
    assert fetch_all(engine, "SELECT code_prefix FROM general.identity_link_codes") == []


def test_slack_user_only_reaches_its_own_archives(client, anon_client, engine, slack_env, monkeypatch):
    owner, other = slack_env["owner"], slack_env["other"]
    chat_a, chat_b, foreign_chat = slack_env["chat_a"], slack_env["chat_b"], slack_env["foreign_chat"]
    ask = {"question": "What happened?"}

    # The routes need the internal token, and an unlinked Slack user gets nothing from them
    assert anon_client.get("/slack/chats", params=_ASKER).status_code == HTTPStatus.UNAUTHORIZED
    for method, path, body in (
        ("GET", "/slack/chats", None),
        ("GET", "/slack/models", None),
        ("PUT", "/slack/chats/selected", {"chat_id": chat_a["id"]}),
        ("POST", "/slack/ask", ask),
        ("DELETE", "/slack/link", None),
    ):
        # A user id sent by the caller is not an identity
        resp = client.request(method, path, params={**_ASKER, "user_id": owner["id"]}, json=body)
        assert resp.status_code == HTTPStatus.NOT_FOUND and resp.json()["error_code"] == "user_not_found", path
    assert client.get("/slack/chats", params={"team_id": "T0TEAM", "slack_user_id": "u0 asker"}).status_code == (
        HTTPStatus.UNPROCESSABLE_CONTENT
    )

    with engine.cursor() as cur:
        insert_many(
            cur,
            "general.user_identities",
            [
                {"user_id": owner["id"], "provider": "slack", "external_id": f"{_TEAM}:U0ASKER"},
                {"user_id": other["id"], "provider": "slack", "external_id": f"{_TEAM}:U0STRANGER"},
            ],
        )
    engine.commit()
    for token in ("full", "other"):
        resp = client.put("/v1/keys/openai", json={"api_key": "sk-test"}, headers=_hdr(slack_env["tokens"][token]))
        assert resp.status_code == HTTPStatus.OK

    listed = client.get("/slack/chats", params={**_ASKER, "user_id": other["id"]}).json()
    assert {chat["id"] for chat in listed["chats"]} == {chat_a["id"], chat_b["id"]}
    assert listed["selected_chat_id"] is None
    assert [chat["id"] for chat in client.get("/slack/chats", params=_STRANGER).json()["chats"]] == [foreign_chat["id"]]

    # Another user's chat can neither be chosen nor asked, even when a stale selection points at it
    resp = client.put("/slack/chats/selected", params=_ASKER, json={"chat_id": foreign_chat["id"]})
    assert resp.status_code == HTTPStatus.NOT_FOUND
    assert client.put("/slack/models/selected", params=_ASKER, json={"model": "nope"}).status_code == 422
    keyless = next(model["name"] for model in MODELS if model["source"] == "gemini")
    resp = client.put("/slack/models/selected", params=_ASKER, json={"model": keyless})
    assert resp.status_code == HTTPStatus.BAD_REQUEST and resp.json()["error_code"] == "missing_api_key"
    assert (
        client.put("/slack/models/selected", params=_ASKER, json={"model": "gpt-6-luna"}).status_code == HTTPStatus.OK
    )
    with engine.cursor() as cur:
        cur.execute(
            "UPDATE general.users SET meta = meta || jsonb_build_object('slack_selected_chat_id', %s::bigint) "
            "WHERE id = %s",
            (foreign_chat["id"], owner["id"]),
        )
    engine.commit()
    resp = client.post("/slack/ask", params=_ASKER, json=ask)
    assert resp.status_code == HTTPStatus.CONFLICT and resp.json()["payload"] == {"missing": "chat"}
    assert slack_env["asked"] == []

    assert client.put("/slack/chats/selected", params=_ASKER, json={"chat_id": chat_b["id"]}).status_code == 200
    resp = client.post("/slack/ask", params=_ASKER, json=ask)
    assert resp.status_code == HTTPStatus.OK and resp.json()["response"] == _ANSWER
    assert slack_env["asked"] == [chat_b["id"]]

    # A link re-made for someone else after the caller was resolved is not removed
    async def _previous_owner(*_: object) -> int:
        return other["id"]

    with monkeypatch.context() as patch:
        patch.setattr(UserIdentity, "get_user_id", _previous_owner)
        resp = client.delete("/slack/link", params=_ASKER)
    assert resp.status_code == HTTPStatus.NOT_FOUND and resp.json()["error_code"] == "user_not_found"
    assert _linked_users(engine)[f"{_TEAM}:U0ASKER"] == owner["id"]
    # The Telegram bot's own selection is left alone
    meta = fetch_all(engine, "SELECT meta FROM general.users WHERE id = %s", owner["id"])[0]["meta"]
    assert meta == {
        "selected_chat_id": None,
        "slack_selected_chat_id": chat_b["id"],
        "slack_selected_model": "gpt-6-luna",
    }

    # Same limiter as /v1: once it is used up there, Slack is refused too
    while ask_rate_limiter.check(owner["id"]) is None:
        pass
    resp = client.post("/slack/ask", params=_ASKER, json=ask)
    assert resp.status_code == HTTPStatus.TOO_MANY_REQUESTS and int(resp.headers["Retry-After"]) >= 1
    assert slack_env["asked"] == [chat_b["id"]]


def test_slack_app_links_then_answers_privately(client, engine, slack_env, loop, monkeypatch, caplog):
    """From the first message of an unlinked user to a private answer, through fake Slack and the real API."""
    caplog.set_level(logging.DEBUG, logger="polarsen")
    chat_a = slack_env["chat_a"]
    full = _hdr(slack_env["tokens"]["full"])
    assert client.put("/v1/keys/openai", json={"api_key": "sk-test"}, headers=full).status_code == HTTPStatus.OK

    async def _transport(method, path, params, body) -> ApiResponse:
        resp = client.request(method, path, params=dict(params), json=body)
        return ApiResponse(resp.status_code, resp.content, resp.headers.get("Retry-After"))

    async def _no_wait(shutdown_event: asyncio.Event, _delay: float) -> bool:
        return shutdown_event.is_set()

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(app_module, "_wait_or_stop", _no_wait)
    monkeypatch.setattr(slack_module.asyncio, "sleep", _no_sleep)

    shutdown = asyncio.Event()
    slack = FakeSlack([], shutdown)

    async def _link() -> None:
        # What the user does in a terminal with the code the app just sent them
        text = str(slack.sent("chat.postMessage")[-1]["text"])
        code = text.split("`polarsen link ")[1].split("`")[0]
        assert "T0TEAM" in text and "U0ASKER" in text and "*Acme*" in text
        resp = client.post("/v1/link", json={"code": code, "confirm": True}, headers=full)
        assert resp.status_code == HTTPStatus.OK, resp.text

    question = "What did <@U0VICTIM> &amp; Ada decide?"
    slack.scripts.append(
        [
            {"type": "hello"},
            dm(question),
            _link,
            slash("ask too early"),
            slash(f"chats {chat_a['id']}"),
            slash("model gpt-6-luna"),
            slash("chats"),
            dm(question, subtype="file_share"),
            slash("ask " + "why? " * 3),
            dm("sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"),
            slash("unlink"),
            slash("ask after unlink", user="U0ASKER"),
            slash("help", user="U0STRANGER"),
            slash("chats", user="U0STRANGER"),
        ]
    )
    app = SlackApp(SlackClient(APP_TOKEN, BOT_TOKEN, session=slack), PolarsenApi(_transport))
    slack.settle = app.drain
    loop.run_until_complete(asyncio.wait_for(app.run(shutdown), timeout=30))

    dms = [str(body["text"]) for body in slack.sent("chat.postMessage")]
    commands = [body for url, body, _ in slack.posts if "/commands/" in url]
    replies = [str(body["text"]) for body in commands]
    # Direct messages are answered in the DM, commands only through the caller's ephemeral response_url
    assert {str(body["channel"]) for body in slack.sent("chat.postMessage")} == {"D0DM"}
    assert all(body["response_type"] == "ephemeral" for body in commands)
    assert len(dms) == 3 and len(replies) == 9

    escaped_answer = "Per *Ada* &amp; &lt;@U0VICTIM&gt;: see the doc (https://docs.example/a)"
    assert "polarsen link " in dms[0] and dms[1] == escaped_answer
    assert "looks like an API key" in dms[2] and "polarsen keys set" in dms[2]
    assert "/polarsen chats" in replies[0]
    assert f"`{chat_a['id']}`" in replies[1] and "gpt-6-luna" in replies[2]
    assert "← current" in replies[3] and replies[4] == escaped_answer
    assert "no longer linked" in replies[5] and "polarsen link " in replies[6]
    assert "/polarsen unlink" in replies[7] and "polarsen link " in replies[8]

    # Two questions reached the model, for the chosen chat only; the pasted key never did
    assert slack_env["asked"] == [chat_a["id"], chat_a["id"]]
    questions = [row["question"] for row in fetch_all(engine, "SELECT question FROM general.user_questions")]
    assert sorted(questions) == sorted(["What did @U0VICTIM & Ada decide?", "why? why? why?"])
    # Nobody ended up linked, no account was created, and nothing private was logged
    assert _linked_users(engine) == {}
    assert len(fetch_all(engine, "SELECT id FROM general.users")) == 2
    for private in (APP_TOKEN, BOT_TOKEN, "Ada", "why?", "sk-proj-"):
        assert private not in caplog.text
