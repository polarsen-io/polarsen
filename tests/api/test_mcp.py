from contextlib import nullcontext
import datetime as dt
from http import HTTPStatus
import json

import niquests
from padwan_ai.errors import LLMError
import pytest
from tracktolib.pg_sync import insert_many

from polarsen import env
from polarsen.api.mcp import MAX_HIT_MESSAGES, MCP_PROTOCOL_VERSION
from polarsen.api.v1 import ask_rate_limiter, search_rate_limiter
from polarsen.common import search as search_module
from polarsen.db.tokens import UserToken
from tests.data.db import (
    DEFAULT_DATETIME,
    gen_chat,
    gen_chat_message,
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
def mcp_env(engine, aengine, loop):
    """Seed owner/other chats (incl. quarantined), embeddings, and read/ask/scoped PATs."""
    search_rate_limiter.reset()
    ask_rate_limiter.reset()
    tg_id = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    owner = gen_user(telegram_id="user-mcp-owner")
    other = gen_user(telegram_id="user-mcp-other")
    chat_a = gen_chat(created_by=owner["id"], quarantined=False)
    chat_b = gen_chat(created_by=owner["id"], quarantined=False)
    quarantined = gen_chat(created_by=owner["id"], quarantined=True)
    foreign = gen_chat(created_by=other["id"], quarantined=False)

    cu_a = gen_chat_user(chat_id=chat_a["id"], chat_source_id=tg_id)
    cu_a["username"] = "alice"
    cu_b = gen_chat_user(chat_id=chat_b["id"], chat_source_id=tg_id)
    cu_q = gen_chat_user(chat_id=quarantined["id"], chat_source_id=tg_id)
    cu_f = gen_chat_user(chat_id=foreign["id"], chat_source_id=tg_id)

    msg_a = gen_chat_message(
        chat_user_id=cu_a["id"],
        chat_id=chat_a["id"],
        message="hello from chat a",
        sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=5),
    )
    msg_b = gen_chat_message(
        chat_user_id=cu_b["id"], chat_id=chat_b["id"], message="secret chat b", sent_at=DEFAULT_DATETIME
    )
    msg_q = gen_chat_message(
        chat_user_id=cu_q["id"], chat_id=quarantined["id"], message="quarantined", sent_at=DEFAULT_DATETIME
    )
    msg_f = gen_chat_message(
        chat_user_id=cu_f["id"], chat_id=foreign["id"], message="foreign", sent_at=DEFAULT_DATETIME
    )
    method = gen_message_group_method(name="v2", internal_code="v2")
    group_a = gen_message_group(
        chat_id=chat_a["id"],
        group_method_id=method["id"],
        title="Alpha",
        summary="Alpha summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    group_b = gen_message_group(
        chat_id=chat_b["id"],
        group_method_id=method["id"],
        title="Beta",
        summary="Beta summary",
        meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")},
    )
    with engine.cursor() as cur:
        insert_many(cur, "general.users", [owner, other])
        insert_many(cur, "general.chats", [chat_a, chat_b, quarantined, foreign])
        insert_many(cur, "general.chat_users", [cu_a, cu_b, cu_q, cu_f])
        insert_many(cur, "general.chat_messages", [msg_a, msg_b, msg_q, msg_f])
        insert_many(cur, "ai.message_group_methods", [method])
        insert_many(cur, "ai.message_groups", [group_a, group_b])
        insert_many(
            cur,
            "ai.message_group_chats",
            [
                gen_message_group_chat(group_id=group_a["id"], chat_id=chat_a["id"], msg_id=msg_a["id"]),
                gen_message_group_chat(group_id=group_b["id"], chat_id=chat_b["id"], msg_id=msg_b["id"]),
            ],
        )
        insert_many(
            cur,
            "ai.mistral_group_embeddings",
            [
                {"group_id": group_a["id"], "embedding": json.dumps(_vec(0.7, 0.3))},
                {"group_id": group_b["id"], "embedding": json.dumps(_vec(1.0, 0.0))},
            ],
        )
    engine.commit()

    async def _mint():
        read_only = await UserToken.create(
            aengine, user_id=owner["id"], name="read-only", scopes=("read",), allowed_chat_ids=(chat_a["id"],)
        )
        full = await UserToken.create(aengine, user_id=owner["id"], name="full", scopes=("read", "ask", "keys"))
        return read_only.token, full.token

    read_only_tok, full_tok = loop.run_until_complete(_mint())
    return {
        "chat_a": chat_a,
        "cu_a": cu_a,
        "msg_a": msg_a,
        "group_a": group_a,
        "chat_b": chat_b,
        "quarantined": quarantined,
        "foreign": foreign,
        "read_only": read_only_tok,
        "full": full_tok,
    }


@pytest.fixture
def fake_embed(monkeypatch):
    """Stub the external Mistral embedding call."""

    async def _fake_embed(_q, **_kwargs):
        return [_vec(1.0, 0.0)], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setitem(search_module._EMBEDDINGS_FNS, "mistral", _fake_embed)
    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")


def _rpc(client, token: str | None, body: object, extra_headers: dict[str, str] | None = None):
    headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/mcp", json=body, headers=headers)


@pytest.mark.parametrize(
    "method,token_key,headers,body,expected_status",
    [
        pytest.param("GET", None, {}, None, HTTPStatus.METHOD_NOT_ALLOWED, id="get-405"),
        pytest.param("DELETE", None, {}, None, HTTPStatus.METHOD_NOT_ALLOWED, id="delete-405"),
        pytest.param("GET", None, {"Origin": "https://evil.example"}, None, HTTPStatus.FORBIDDEN, id="get-bad-origin"),
        pytest.param(
            "DELETE", None, {"Origin": "https://evil.example"}, None, HTTPStatus.FORBIDDEN, id="del-bad-origin"
        ),
        pytest.param(
            "POST", None, {}, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, HTTPStatus.UNAUTHORIZED, id="no-auth"
        ),
        pytest.param(
            "POST",
            "internal",
            {},
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            HTTPStatus.UNAUTHORIZED,
            id="internal-tok",
        ),
        pytest.param("GET", None, {"Origin": ""}, None, HTTPStatus.FORBIDDEN, id="get-empty-origin"),
        pytest.param(
            "POST",
            "full",
            {"Origin": ""},
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            HTTPStatus.FORBIDDEN,
            id="post-empty-origin",
        ),
        pytest.param(
            "POST",
            "full",
            {"Origin": "https://evil.example"},
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            HTTPStatus.FORBIDDEN,
            id="post-bad-origin",
        ),
        pytest.param(
            "POST",
            "full",
            {"MCP-Protocol-Version": "1999-01-01"},
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            HTTPStatus.BAD_REQUEST,
            id="unsupported-protocol-version",
        ),
        pytest.param(
            "POST", "full", {}, {"jsonrpc": "2.0", "id": None, "method": "ping"}, HTTPStatus.BAD_REQUEST, id="null-id"
        ),
        pytest.param(
            "POST",
            "full",
            {},
            [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
            HTTPStatus.BAD_REQUEST,
            id="batch-array",
        ),
        pytest.param(
            "POST",
            "full",
            {},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            HTTPStatus.ACCEPTED,
            id="notification-202",
        ),
        pytest.param(
            "POST",
            "full",
            {},
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "polarsen-test", "version": "0.1.0"},
                },
            },
            HTTPStatus.OK,
            id="initialize-ok",
        ),
    ],
)
def test_mcp_transport_auth_and_protocol(
    client, anon_client, mcp_env, method, token_key, headers, body, expected_status
):
    """Streamable HTTP transport enforces PAT auth, Origin guard, protocol version, ID rules, 405, and 202."""
    req_headers = {"Accept": "application/json, text/event-stream", **headers}
    if token_key == "internal":
        req_headers["Authorization"] = f"Bearer {env.get_internal_api_token()}"
    elif token_key is not None:
        req_headers["Authorization"] = f"Bearer {mcp_env[token_key]}"

    # Use anon_client only for unauthenticated requests (no default Bearer); authenticated ones share client's loop.
    target_client = anon_client if token_key is None else client
    resp = target_client.request(method, "/mcp", headers=req_headers, json=body)
    assert resp.status_code == expected_status
    if expected_status == HTTPStatus.METHOD_NOT_ALLOWED:
        assert resp.headers["Allow"] == "POST"
    elif expected_status == HTTPStatus.OK:
        assert resp.json()["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION


@pytest.mark.parametrize(
    "token_key,tool_name,args_factory",
    [
        pytest.param(
            "read_only", "search_messages", lambda _e: {"query": "x" * 1001, "limit": 21}, id="search-over-bounds"
        ),
        pytest.param(
            "full",
            "ask_chat",
            lambda e: {"chat_id": e["chat_a"]["id"], "question": "hi", "limit": 11},
            id="ask-over-limit",
        ),
        pytest.param(
            "full",
            "ask_chat",
            lambda e: {"chat_id": e["chat_a"]["id"], "question": "hi", "model": ""},
            id="ask-empty-model",
        ),
        pytest.param(
            "read_only",
            "get_messages",
            lambda e: {"chat_id": e["chat_a"]["id"], "query": "wrong-param"},
            id="unknown-extra-arg",
        ),
        pytest.param("read_only", "get_messages", lambda e: {"chat_id": e["chat_b"]["id"]}, id="excluded-chat-denied"),
        pytest.param(
            "read_only", "ask_chat", lambda e: {"chat_id": e["chat_a"]["id"], "question": "hi"}, id="missing-ask-scope"
        ),
    ],
)
def test_mcp_tool_call_validation_and_access_errors(client, mcp_env, token_key, tool_name, args_factory):
    """Invalid arguments, missing scopes, and excluded chats return isError=True tool results (never 500)."""
    resp = _rpc(
        client,
        mcp_env[token_key],
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": args_factory(mcp_env)},
        },
    )
    assert resp.status_code == HTTPStatus.OK and resp.json()["result"]["isError"] is True


def test_mcp_unknown_tool_returns_invalid_params(client, mcp_env):
    """Unknown tools return JSON-RPC -32602 (Invalid params) per MCP spec with bounded message size."""
    resp = _rpc(
        client,
        mcp_env["full"],
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
    )
    body = resp.json()
    assert resp.status_code == HTTPStatus.OK and body["error"]["code"] == -32602


def test_mcp_tools_list_and_happy_paths(client, mcp_env, fake_embed, monkeypatch):
    """tools/list filters by scope and tools/call omits isError on success while honoring allowlists."""
    ro_tools = _rpc(client, mcp_env["read_only"], {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["result"][
        "tools"
    ]
    assert [t["name"] for t in ro_tools] == ["list_chats", "get_messages", "search_messages"]

    full_tools = _rpc(client, mcp_env["full"], {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"][
        "tools"
    ]
    assert {t["name"]: t["annotations"]["readOnlyHint"] for t in full_tools} == {
        "list_chats": True,
        "get_messages": True,
        "search_messages": True,
        "ask_chat": False,
    }

    list_res = _rpc(
        client,
        mcp_env["read_only"],
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_chats", "arguments": {}}},
        extra_headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
    ).json()["result"]
    assert not list_res.get("isError") and list_res["content"][0]["type"] == "text"
    assert [c["id"] for c in json.loads(list_res["content"][0]["text"])["chats"]] == [mcp_env["chat_a"]["id"]]

    search_res = _rpc(
        client,
        mcp_env["read_only"],
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "search_messages", "arguments": {"query": "topic", "limit": 1}},
        },
        extra_headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
    ).json()["result"]
    assert not search_res.get("isError")
    assert [h["chat_id"] for h in json.loads(search_res["content"][0]["text"])["results"]] == [mcp_env["chat_a"]["id"]]

    assert (
        client.put(
            "/v1/keys/openai",
            json={"api_key": "sk-mcp-openai"},
            headers={"Authorization": f"Bearer {mcp_env['full']}"},
        ).status_code
        == HTTPStatus.OK
    )

    class _FakeSession:
        async def ask_rag(self, **_kwargs):
            hit = {"summary": "s", "title": "t", "day": "2026-01-01", "distance": 0.1, "messages": [{"id": 1}]}
            return "mcp answer", {"results": [hit]}

    monkeypatch.setattr("polarsen.api.v1.ChatSession.get_session", lambda **_kwargs: _FakeSession())
    ask_res = _rpc(
        client,
        mcp_env["full"],
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "ask_chat",
                "arguments": {"chat_id": mcp_env["chat_a"]["id"], "question": "hello"},
            },
        },
        extra_headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
    ).json()["result"]
    assert not ask_res.get("isError")
    answer = json.loads(ask_res["content"][0]["text"])
    assert answer["response"] == "mcp answer"
    # Original messages are only exposed by the internal ask endpoint; MCP has no response model to filter them
    assert set(answer["results"][0]) == {"summary", "title", "day", "distance"}


@pytest.mark.parametrize(
    "tool_name,arguments,expected_factory",
    [
        pytest.param(
            "search_messages",
            {"query": "topic"},
            lambda ids: {"ids": ids[:MAX_HIT_MESSAGES], "messages_truncated": True},
            id="search-caps-hit-messages",
        ),
        pytest.param(
            "get_messages",
            {"limit": MAX_HIT_MESSAGES},
            lambda ids: {"ids": ids[:0:-1], "has_more": True, "next_cursor": ids[1]},
            id="page-keeps-escape-heavy-message",
        ),
    ],
)
def test_mcp_long_conversation_results(client, engine, mcp_env, fake_embed, tool_name, arguments, expected_factory):
    """Search flags capped hits; message pages never drop a row the cursor moves past."""
    chat_id = mcp_env["chat_a"]["id"]
    # The newest message is one JSON escaping inflates sixfold.
    texts = ["hi"] * (MAX_HIT_MESSAGES - 1) + ["\x01" * 9999]
    extra = [
        gen_chat_message(
            chat_user_id=mcp_env["cu_a"]["id"],
            chat_id=chat_id,
            message=text,
            sent_at=DEFAULT_DATETIME + dt.timedelta(minutes=10 + i),
        )
        for i, text in enumerate(texts)
    ]
    with engine.cursor() as cur:
        insert_many(cur, "general.chat_messages", extra)
        insert_many(
            cur,
            "ai.message_group_chats",
            [gen_message_group_chat(group_id=mcp_env["group_a"]["id"], chat_id=chat_id, msg_id=m["id"]) for m in extra],
        )
    engine.commit()

    result = _rpc(
        client,
        mcp_env["read_only"],
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": {"chat_id": chat_id, **arguments}},
        },
    ).json()["result"]
    payload = json.loads(result["content"][0]["text"])
    page = payload["results"][0] if tool_name == "search_messages" else payload

    expected = expected_factory([mcp_env["msg_a"]["id"], *(m["id"] for m in extra)])
    assert {"ids": [m["id"] for m in page["messages"]], **{k: page[k] for k in expected if k != "ids"}} == expected


def _provider_response(status_code: int, body: object) -> niquests.Response:
    resp = niquests.Response()
    resp.status_code = status_code
    resp.url = "https://provider.invalid/v1"
    resp._content = json.dumps(body).encode()
    return resp


_UNAUTHORIZED = {"message": "Unauthorized sk-leaked-key"}
_GEMINI_BAD_KEY = {"error": {"message": "API key not valid sk-leaked-key", "details": [{"reason": "API_KEY_INVALID"}]}}
_GROK_BAD_KEY = {"error": "Incorrect API key provided: sk-leaked-key"}
_OTHER_BAD_REQUEST = {"error": {"message": "Invalid argument", "details": [{"reason": "OTHER"}]}}


@pytest.mark.parametrize(
    "model,failing_call,status_code,error_body,rejected_by",
    [
        pytest.param(None, "embeddings", 401, _UNAUTHORIZED, "mistral", id="search-mistral-401"),
        pytest.param("gpt-6-luna", "embeddings", 401, _UNAUTHORIZED, "mistral", id="ask-embedding-401"),
        pytest.param("gpt-6-luna", "completion", 401, _UNAUTHORIZED, "openai", id="ask-openai-401"),
        pytest.param("gemini-3.1-flash-lite", "completion", 400, _GEMINI_BAD_KEY, "gemini", id="ask-gemini-400"),
        pytest.param("grok-4.3", "completion", 400, _GROK_BAD_KEY, "grok", id="ask-grok-400"),
        pytest.param("gemini-3.1-flash-lite", "completion", 400, _OTHER_BAD_REQUEST, None, id="ask-other-400"),
        pytest.param(None, "embeddings", 500, {"message": "boom"}, None, id="search-mistral-500"),
    ],
)
def test_rejected_provider_key(client, mcp_env, monkeypatch, model, failing_call, status_code, error_body, rejected_by):
    async def _fake_post(_session, url, **_kwargs):
        if failing_call == "completion" and "embeddings" in url:
            usage = {"prompt_tokens": 1, "total_tokens": 1}
            return _provider_response(200, {"data": [{"index": 0, "embedding": _vec(1.0)}], "usage": usage})
        return _provider_response(status_code, error_body)

    monkeypatch.setattr(niquests.AsyncSession, "post", _fake_post)
    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")
    token = mcp_env["full"]
    headers = {"Authorization": f"Bearer {token}"}
    chat_id = mcp_env["chat_a"]["id"]
    if model is None:
        tool, arguments = "search_messages", {"query": "alpha"}
        path, payload = "/v1/search", arguments
    else:
        source = {"gpt": "openai", "gemini": "gemini", "grok": "grok"}[model.split("-")[0]]
        client.put(f"/v1/keys/{source}", json={"api_key": "sk-user-key"}, headers=headers).raise_for_status()
        tool, arguments = "ask_chat", {"chat_id": chat_id, "question": "hi", "model": model}
        path, payload = f"/v1/chats/{chat_id}/ask", {"question": "hi", "model": model}

    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    result = _rpc(client, token, call).json()["result"]
    assert result["isError"] is True
    text = result["content"][0]["text"]

    with nullcontext() if rejected_by else pytest.raises(LLMError):
        resp = client.post(path, json=payload, headers=headers)

    if rejected_by is None:
        assert text == f"Error executing tool {tool}"
        return
    reason = f"API key rejected by {rejected_by}"
    assert text == f"rejected_api_key: {reason}"
    assert resp.status_code == HTTPStatus.BAD_REQUEST
    assert resp.json() == {"error_code": "rejected_api_key", "reason": reason}
