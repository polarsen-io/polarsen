from collections.abc import Mapping
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
import stat
from typing import BinaryIO

import msgspec
import niquests
import pytest

from polarsen_cli.auth import StoredToken, clear_token, load_token, save_token
from polarsen_cli.client import PolarsenAPIError, PolarsenClient
from polarsen_cli.config import ENV_BASE_URL, ENV_TOKEN, resolve_base_url, token_path
from polarsen_cli.mcp_bridge import run_stdio_bridge
from polarsen_cli.models import Discussions


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes = b"") -> None:
        self.status_code = status_code
        self.content = content


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse | Exception]) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[dict[str, object]] = []
        self._responses = list(responses)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | list[str]] | None = None,
        data: bytes | BinaryIO | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> _FakeResponse:
        payload = data.read() if data is not None and not isinstance(data, bytes) else data
        self.calls.append({"method": method, "url": url, "params": params, "data": payload, "headers": headers})
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def close(self) -> None:
        pass


def test_token_storage_permissions_and_precedence(tmp_path: Path, monkeypatch):
    """save_token writes 0600 credentials; POLARSEN_TOKEN overrides stored secret while keeping stored base_url."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv(ENV_TOKEN, raising=False)
    monkeypatch.delenv(ENV_BASE_URL, raising=False)
    assert load_token() is None

    save_token(StoredToken(access_token="pls_saved_secret", base_url="https://custom.polarsen.test"))
    mode = stat.S_IMODE(token_path().stat().st_mode)
    assert mode == 0o600

    loaded = load_token()
    assert loaded == StoredToken(access_token="pls_saved_secret", base_url="https://custom.polarsen.test")
    assert resolve_base_url(None, loaded.base_url) == "https://custom.polarsen.test"

    monkeypatch.setenv(ENV_TOKEN, "pls_env_override")
    overridden = load_token()
    assert overridden == StoredToken(access_token="pls_env_override", base_url=None)
    assert clear_token() is True and clear_token() is False


def test_client_refuses_sending_stored_token_to_different_origin(tmp_path: Path, monkeypatch):
    """Stored tokens (including legacy token.json without base_url) must not be sent to another host."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv(ENV_TOKEN, raising=False)
    token_path().parent.mkdir(parents=True, exist_ok=True)
    token_path().write_text('{"access_token":"pls_legacy"}')
    legacy = load_token()
    assert legacy is not None and legacy.base_url == "https://api.polarsen.io"
    with pytest.raises(ValueError, match="different origin"):
        PolarsenClient(token=legacy, base_url="https://evil.example")


@pytest.mark.parametrize(
    "status_code,body,expected_exc",
    [
        pytest.param(
            200,
            b'{"user_id":1,"first_name":"Ada","last_name":null,"token_id":9,"scopes":["read"],"allowed_chat_ids":null}',
            nullcontext(),
            id="me-ok",
        ),
        pytest.param(
            401,
            b'{"detail":"Invalid token"}',
            pytest.raises(PolarsenAPIError, match="Invalid token"),
            id="unauthorized-error",
        ),
        pytest.param(
            400,
            b'{"reason":"No Mistral API key","error_code":"missing_api_key"}',
            pytest.raises(PolarsenAPIError, match="No Mistral API key"),
            id="api-error-code",
        ),
    ],
)
def test_client_decodes_responses_and_errors(status_code: int, body: bytes, expected_exc):
    fake = _FakeSession([_FakeResponse(status_code, body)])
    client = PolarsenClient(
        token=StoredToken(access_token="pls_test"),
        base_url="https://api.example/",
        session=fake,
    )
    assert fake.headers["Authorization"] == "Bearer pls_test"
    with expected_exc:
        info = client.me()
        assert info.user_id == 1 and info.scopes == ["read"]


def test_cli_valid_key_sources_match_api():
    """CLI key commands accept all five /v1/keys providers including grok and self_hosted."""
    from polarsen_cli.cli import _VALID_SOURCES

    assert _VALID_SOURCES == frozenset({"openai", "mistral", "gemini", "grok", "self_hosted"})


@pytest.mark.parametrize(
    "kwargs,expected_params",
    [
        pytest.param(
            {},
            {"filename": "result.json", "chat_type": "telegram", "mime_type": "application/json"},
            id="telegram-json",
        ),
        pytest.param(
            {"chat_type": "slack", "chats": ["general", "random"]},
            {
                "filename": "result.json",
                "chat_type": "slack",
                "mime_type": "application/zip",
                "chats": ["general", "random"],
            },
            id="slack-zip-with-chats",
        ),
    ],
)
def test_client_streams_upload_file(tmp_path: Path, kwargs, expected_params):
    export = tmp_path / "result.json"
    export.write_bytes(b'{"id": 1, "messages": []}')
    payload = msgspec.json.encode(
        {
            "file_id": 7,
            "filename": "result.json",
            "chat_id": None,
            "chat_type": "Telegram",
            "status": "pending",
            "error_count": 0,
            "created_at": "2026-12-22T00:00:00Z",
            "processed_at": None,
        }
    )
    fake = _FakeSession([_FakeResponse(201, payload)])
    client = PolarsenClient(
        token=StoredToken(access_token="pls_up"),
        base_url="https://api.example",
        session=fake,
    )
    status_obj = client.upload_file(export, **kwargs)
    assert status_obj.file_id == 7 and status_obj.status == "pending" and status_obj.chat_ids == []
    assert fake.calls[0]["data"] == b'{"id": 1, "messages": []}'
    upload_headers = fake.calls[0]["headers"]
    assert isinstance(upload_headers, Mapping) and "Content-Length" not in upload_headers
    assert upload_headers["Content-Type"] == expected_params["mime_type"]
    assert fake.calls[0]["params"] == expected_params


def test_upload_command_lists_slack_channels_to_choose_from(tmp_path: Path, monkeypatch, capsys):
    """`upload --chat-type slack` forwards each --chat and prints the channels of a refused choice."""
    from polarsen_cli import cli as cli_module

    export = tmp_path / "export.zip"
    export.write_bytes(b"PK")
    refusal = msgspec.json.encode(
        {
            "error_code": "invalid_value",
            "reason": "No conversation named 'nope' in the export",
            "payload": {"available_chats": [{"code": "C1", "name": "general"}], "available_chats_total": 3},
        }
    )
    fake = _FakeSession([_FakeResponse(422, refusal)])
    client = PolarsenClient(token=StoredToken(access_token="pls_up"), base_url="https://api.example", session=fake)
    monkeypatch.setattr(cli_module, "_require_client", lambda base_url=None: client)
    monkeypatch.setattr(
        "sys.argv", ["polarsen", "upload", str(export), "--chat-type", "slack", "--chat", "general", "--chat", "nope"]
    )
    with pytest.raises(SystemExit):
        cli_module.run()

    params = fake.calls[0]["params"]
    assert isinstance(params, Mapping) and params["chats"] == ["general", "nope"]
    error = msgspec.json.decode(capsys.readouterr().err)
    assert error["error"] == "No conversation named 'nope' in the export"
    assert error["available_chats"] == ["general (C1)", "... and 2 more"]


def test_uploads_command_shows_failure_reason(monkeypatch, capsys):
    """`uploads` prints why an unreadable export failed, and accepts servers that do not send the field."""
    from polarsen_cli import cli as cli_module

    base = {"filename": "export.zip", "chat_id": None, "chat_type": "Slack", "error_count": 5}
    base |= {"created_at": "2026-12-22T00:00:00Z", "processed_at": None}
    listing = msgspec.json.encode(
        [
            {**base, "file_id": 8, "status": "failed", "chat_ids": [], "error": "users.json is missing"},
            {**base, "file_id": 7, "status": "pending"},
        ]
    )
    fake = _FakeSession([_FakeResponse(200, listing)])
    client = PolarsenClient(token=StoredToken(access_token="pls_up"), base_url="https://api.example", session=fake)
    monkeypatch.setattr(cli_module, "_require_client", lambda base_url=None: client)
    monkeypatch.setattr("sys.argv", ["polarsen", "uploads"])
    cli_module.run()

    printed = msgspec.json.decode(capsys.readouterr().out)
    assert [(u["file_id"], u["error"], u["chat_ids"]) for u in printed] == [
        (8, "users.json is missing", []),
        (7, None, []),
    ]


def test_save_discussions_sends_no_message_text():
    """Agents may answer with the batch as received: its messages stay on the computer."""
    day = {"day": "2026-05-02", "after_id": 0, "last_id": 118}
    discussions = [{"title": "t", "summary": "s", "ids": [118]}]
    answer = {
        "chat_id": 42,
        "days": [{**day, "messages": [{"id": 118, "time": "10:00", "message": "secret"}]}],
        "discussions": discussions,
    }
    fake = _FakeSession([_FakeResponse(201, b'{"saved":1,"is_sorted":true}')])
    client = PolarsenClient(token=StoredToken(access_token="pls_t"), base_url="https://api.example", session=fake)
    saved = client.save_discussions(42, msgspec.convert(answer, Discussions))
    assert saved.is_sorted
    sent = fake.calls[0]["data"]
    assert isinstance(sent, bytes)
    assert msgspec.json.decode(sent) == {"days": [day], "discussions": discussions}


def test_mcp_stdio_bridge_handles_rpc_notifications_and_errors():
    """Bridge forwards JSON-RPC replies, propagates protocol version, consumes 202, and maps empty 503/errors."""
    fake = _FakeSession(
        [
            _FakeResponse(200, b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25"}}'),
            _FakeResponse(202, b""),
            _FakeResponse(401, b'{"detail":"Invalid personal API token"}'),
            _FakeResponse(400, b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Bad header"}}'),
            _FakeResponse(503, b""),
            niquests.RequestException("connection reset"),
        ]
    )
    client = PolarsenClient(
        token=StoredToken(access_token="pls_mcp"),
        base_url="https://api.example",
        session=fake,
    )
    stdin = StringIO(
        "\n".join(
            [
                '{"jsonrpc":"2.0","id":1,"method":"initialize"}',
                '{"jsonrpc":"2.0","method":"notifications/initialized"}',
                "{not-json",
                '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
                '{"jsonrpc":"2.0","id":9,"method":"ping"}',
                '{"jsonrpc":"2.0","id":3,"method":"ping"}',
                '{"jsonrpc":"2.0","id":4,"method":"ping"}',
            ]
        )
        + "\n"
    )
    stdout = StringIO()
    run_stdio_bridge(client, stdin, stdout)

    lines = [msgspec.json.decode(line) for line in stdout.getvalue().splitlines()]
    assert len(lines) == 6
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}
    assert lines[1]["error"]["code"] == -32700
    assert lines[2]["id"] == 2 and lines[2]["error"]["code"] == -32000 and "401" in lines[2]["error"]["message"]
    assert lines[3]["id"] == 9 and lines[3]["error"]["code"] == -32600
    assert lines[4]["id"] == 3 and lines[4]["error"]["code"] == -32000 and "503" in lines[4]["error"]["message"]
    assert (
        lines[5]["id"] == 4
        and lines[5]["error"]["code"] == -32000
        and "connection reset" in lines[5]["error"]["message"]
    )
    first_headers = fake.calls[0]["headers"]
    second_headers = fake.calls[1]["headers"]
    assert isinstance(first_headers, Mapping) and "text/event-stream" in first_headers["Accept"]
    assert isinstance(second_headers, Mapping) and second_headers["MCP-Protocol-Version"] == "2025-11-25"


_LINK_BODY = (
    b'{"provider":"slack","workspace_id":"T0TEAM","workspace_name":"Acme","account_id":"U0ASKER",'
    b'"account_name":null,"linked":%s}'
)


@pytest.mark.parametrize(
    "is_tty,answer,expected_exit,expected_confirms",
    [
        pytest.param(True, "y", None, [False, True], id="confirmed"),
        pytest.param(True, "", 1, [False], id="default-is-no"),
        pytest.param(True, "n", 1, [False], id="declined"),
        pytest.param(False, "y", 1, [], id="no-terminal-no-link"),
    ],
)
def test_link_shows_account_and_asks_before_linking(
    monkeypatch, capsys, is_tty: bool, answer: str, expected_exit: int | None, expected_confirms: list[bool]
):
    """`polarsen link` names the chat account, and only a typed yes sends the confirming request."""
    from polarsen_cli import cli as cli_module

    fake = _FakeSession([_FakeResponse(200, _LINK_BODY % b"false"), _FakeResponse(200, _LINK_BODY % b"true")])
    client = PolarsenClient(token=StoredToken(access_token="pls_link"), base_url="https://api.example", session=fake)
    monkeypatch.setattr(cli_module, "_require_client", lambda _base_url=None: client)
    monkeypatch.setattr("sys.stdin.isatty", lambda: is_tty)
    monkeypatch.setattr("builtins.input", lambda _prompt="": answer)

    with pytest.raises(SystemExit) if expected_exit else nullcontext():
        cli_module._link("ABCD-EFGH-JKMN", base_url=None, pretty=False)

    sent = [msgspec.json.decode(data) for call in fake.calls if isinstance(data := call["data"], bytes)]
    assert [body["confirm"] for body in sent] == expected_confirms
    captured = capsys.readouterr()
    if is_tty:
        assert "U0ASKER" in captured.err and "Acme (T0TEAM)" in captured.err
    assert ('"linked":true' in captured.out) is (expected_exit is None)


def test_client_lists_and_removes_links():
    listing = (
        b'[{"provider":"slack","workspace_id":"T0TEAM","workspace_name":"Acme","account_id":"U0ASKER",'
        b'"account_name":null,"created_at":"2026-12-24T00:00:00Z"}]'
    )
    fake = _FakeSession([_FakeResponse(200, listing), _FakeResponse(200, b'{"status":"ok","message":"Removed"}')])
    client = PolarsenClient(token=StoredToken(access_token="pls_links"), base_url="https://api.example", session=fake)
    links = client.list_links()
    assert [(link.provider, link.workspace_id, link.account_id) for link in links] == [("slack", "T0TEAM", "U0ASKER")]
    # Identifiers are sent as path segments, never as a way to reach another route
    assert client.remove_link("slack", "T0TEAM", "../tokens").status == "ok"
    assert [(call["method"], call["url"]) for call in fake.calls] == [
        ("GET", "https://api.example/v1/links"),
        ("DELETE", "https://api.example/v1/links/slack/T0TEAM/..%2Ftokens"),
    ]
