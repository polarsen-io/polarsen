import datetime as dt
from http import HTTPStatus
import json

from mcp.types import CallToolResult, TextContent
import pytest
from tracktolib.pg_sync import insert_many

from polarsen import env
from polarsen.api.mcp import MAX_MCP_TEXT_BYTES, MCP_PROTOCOL_VERSION, _tool_ok, truncate_mcp_text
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
        "chat_b": chat_b,
        "quarantined": quarantined,
        "foreign": foreign,
        "read_only": read_only_tok,
        "full": full_tok,
    }


def _rpc(client, token: str | None, body: object, extra_headers: dict[str, str] | None = None):
    headers: dict[str, str] = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/mcp", json=body, headers=headers)


def _tool_text(res: CallToolResult) -> str:
    block = res.content[0]
    assert isinstance(block, TextContent)
    return block.text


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


def test_mcp_tools_list_and_happy_paths(client, mcp_env, monkeypatch):
    """tools/list filters by scope and tools/call omits isError on success while honoring allowlists."""

    async def _fake_embed(_q, **_kwargs):
        return [_vec(1.0, 0.0)], {"total": 1, "input": 1, "output": 0}

    monkeypatch.setitem(search_module._EMBEDDINGS_FNS, "mistral", _fake_embed)
    monkeypatch.setattr(env, "MISTRAL_API_KEY", "sk-mistral-server")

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
            return "mcp answer", {"results": []}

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
                "arguments": {"chat_id": mcp_env["chat_a"]["id"], "question": "hello", "model": "gpt-4.1"},
            },
        },
        extra_headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
    ).json()["result"]
    assert not ask_res.get("isError") and json.loads(ask_res["content"][0]["text"])["response"] == "mcp answer"


def test_truncate_mcp_text_and_record_boundary_json_cap():
    """Oversized outputs stay valid UTF-8 and valid JSON below 64 KiB while preserving cursors, anchors, and summaries."""
    huge = "é" * (MAX_MCP_TEXT_BYTES + 1000)
    truncated = truncate_mcp_text(huge)
    assert len(truncated.encode("utf-8")) <= MAX_MCP_TEXT_BYTES < 65_536
    assert truncated.endswith("...[truncated]")

    page = {
        "chat_id": 1,
        "messages": [{"id": i, "message": "a" * 9900} for i in range(1, 9)],
        "has_more": False,
        "next_cursor": None,
    }
    decoded = json.loads(_tool_text(_tool_ok(page, list_key="messages", preserve_message_cursor=True)))
    assert decoded["truncated"] is True and decoded["has_more"] is True
    assert decoded["next_cursor"] == decoded["messages"][-1]["id"]

    around_decoded = json.loads(
        _tool_text(_tool_ok(page, list_key="messages", preserve_message_cursor=True, anchor_id=8))
    )
    assert any(m["id"] == 8 for m in around_decoded["messages"])

    big_search = {
        "query": "hello",
        "results": [
            {
                "chat_id": 1,
                "chat_name": "Alpha",
                "group_id": 10,
                "title": "Topic",
                "summary": "Summary kept",
                "day": "2026-12-22",
                "distance": 0.1,
                "messages": [
                    {"id": i, "user": "a", "message": "x" * 9200, "sent_at": "2026-12-22T00:00:00Z"} for i in range(7)
                ],
            }
        ],
    }
    sr_decoded = json.loads(_tool_text(_tool_ok(big_search, list_key="results")))
    assert len(sr_decoded["results"]) == 1 and sr_decoded["results"][0]["summary"] == "Summary kept"
    assert sr_decoded["results"][0]["messages_truncated"] is True and len(sr_decoded["results"][0]["messages"]) < 7

    big_answer = {"response": 'line "quote"\n' * 6000, "results": [], "question_id": 1}
    ans_text = _tool_text(_tool_ok(big_answer, list_key="results"))
    assert len(ans_text.encode("utf-8")) <= MAX_MCP_TEXT_BYTES < 65_536
    ans_decoded = json.loads(ans_text)
    assert (
        ans_decoded["truncated"] is True
        and ans_decoded["response"].endswith("...[truncated]")
        and len(ans_decoded["response"]) > 1000
    )
