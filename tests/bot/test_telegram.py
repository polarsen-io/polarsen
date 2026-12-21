import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import cast

import msgspec
import niquests
import pytest

from polarsen.bot import bot
from polarsen.bot.data import download_telegram_file
from polarsen.bot.telegram import (
    TelegramBadRequest,
    TelegramClient,
    TelegramError,
    TgCallbackQuery,
    TgChat,
    TgDocument,
    TgMessage,
    TgUpdate,
    TgUser,
    inline_keyboard,
)

_TOKEN = "123456:SECRET_TOKEN_XYZ"


@dataclass
class _FakeResponse:
    status_code: int | None
    content: bytes | None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_redirect(self) -> bool:
        return self.status_code is not None and 300 <= self.status_code < 400

    def raise_for_status(self) -> None:
        if self.status_code is not None and self.status_code >= 400:
            raise niquests.HTTPError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, outcomes: list[_FakeResponse | Exception]) -> None:
        self.max_redirects: int = 10
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, object], float, bool]] = []

    async def post(
        self,
        url: str,
        *,
        json: dict[str, object],
        timeout: float,
        allow_redirects: bool,
    ) -> _FakeResponse:
        self.calls.append((url, json, timeout, allow_redirects))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def get(self, url: str, *, stream: bool, allow_redirects: bool) -> _FakeResponse:
        self.calls.append((url, {"stream": stream}, 0.0, allow_redirects))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _ok_msg(message_id: int = 7, chat_id: int = 42) -> _FakeResponse:
    body = msgspec.json.encode({"ok": True, "result": {"message_id": message_id, "chat": {"id": chat_id}, "date": 1}})
    return _FakeResponse(status_code=200, content=body)


@pytest.mark.parametrize(
    "outcomes,expectation,expected_calls",
    [
        pytest.param([_ok_msg()], nullcontext(), 1, id="ok-send-message"),
        pytest.param(
            [
                _FakeResponse(
                    400,
                    msgspec.json.encode(
                        {"ok": False, "error_code": 400, "description": "Bad Request: file is too big"}
                    ),
                )
            ],
            pytest.raises(TelegramBadRequest, match="file is too big"),
            1,
            id="bad-request-400",
        ),
        pytest.param(
            [
                _FakeResponse(
                    429,
                    msgspec.json.encode(
                        {
                            "ok": False,
                            "error_code": 429,
                            "description": "Too Many Requests",
                            "parameters": {"retry_after": 1},
                        }
                    ),
                ),
                _ok_msg(),
            ],
            nullcontext(),
            2,
            id="rate-limit-429-retry",
        ),
        pytest.param(
            [niquests.ConnectionError(f"failed https://api.telegram.org/bot{_TOKEN}/sendMessage")],
            pytest.raises(TelegramError, match=r"bot<redacted>"),
            1,
            id="network-error-redacts-token",
        ),
        pytest.param(
            [_FakeResponse(302, b"<html>redirect</html>")],
            pytest.raises(TelegramError, match="HTTP 302"),
            1,
            id="redirect-non-json",
        ),
    ],
)
def test_telegram_client_calls_and_errors(monkeypatch, outcomes, expectation, expected_calls):
    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    session = _FakeSession(outcomes)
    client = TelegramClient(_TOKEN, session=session)
    assert session.max_redirects == 0

    markup = inline_keyboard([[("Cancel", "cancel")]])

    async def _run() -> TgMessage:
        return await client.send_message(42, "<b>hi</b>", parse_mode="HTML", reply_markup=markup)

    with expectation as exc_info:
        msg = asyncio.run(_run())
        assert msg.message_id == 7
        assert session.calls[0][1] == {
            "chat_id": 42,
            "text": "<b>hi</b>",
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "Cancel", "callback_data": "cancel"}]]},
        }
        assert session.calls[0][3] is False

    if exc_info is not None:
        assert _TOKEN not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

    assert len(session.calls) == expected_calls


def test_poll_offset_isolation_and_shutdown():
    shutdown = asyncio.Event()
    offsets: list[int | None] = []
    handled: list[int] = []

    async def _run() -> None:
        batch = [
            TgUpdate(update_id=10, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="boom")),
            TgUpdate(update_id=11, message=TgMessage(message_id=2, chat=TgChat(id=1), date=1, text="ok")),
        ]
        client = TelegramClient(_TOKEN, session=_FakeSession([]))

        async def _fake_get_updates(*, offset=None, timeout=30, allowed_updates=None) -> list[TgUpdate]:
            offsets.append(offset)
            if offset is None:
                return batch
            shutdown.set()
            await asyncio.sleep(60)
            return []

        client.get_updates = _fake_get_updates  # type: ignore[method-assign]

        async def _on_update(update: TgUpdate) -> None:
            handled.append(update.update_id)
            if update.update_id == 10:
                raise RuntimeError("poison update")

        await asyncio.wait_for(client.poll(shutdown, _on_update), timeout=2.0)

    asyncio.run(_run())
    assert handled == [10, 11]
    assert offsets == [None, 12]


@pytest.mark.parametrize(
    "update,expected_target",
    [
        pytest.param(
            TgUpdate(update_id=1, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="/help")),
            "help",
            id="command",
        ),
        pytest.param(
            TgUpdate(
                update_id=2,
                message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="/help@polarsen_bot extra"),
            ),
            "help",
            id="command-with-botname",
        ),
        pytest.param(
            TgUpdate(update_id=3, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="/unknown")),
            None,
            id="unknown-command-ignored",
        ),
        pytest.param(
            TgUpdate(update_id=4, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="hello")),
            "message",
            id="plain-text",
        ),
        pytest.param(
            TgUpdate(
                update_id=5,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    document=TgDocument(file_id="f1", file_name="chat.json", mime_type="application/json"),
                ),
            ),
            "upload",
            id="json-document",
        ),
        pytest.param(
            TgUpdate(
                update_id=6,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    document=TgDocument(file_id="f2", file_name="notes.txt", mime_type="text/plain"),
                ),
            ),
            None,
            id="non-json-document-ignored",
        ),
        pytest.param(
            TgUpdate(
                update_id=7,
                callback_query=TgCallbackQuery(id="cb1", from_=TgUser(id=9), data="cancel"),
            ),
            "callback",
            id="callback-query",
        ),
    ],
)
def test_dispatch_routing(monkeypatch, update: TgUpdate, expected_target: str | None):
    called: list[str] = []

    def _recorder(name: str):
        async def _fn(_client: TelegramClient, _update: TgUpdate) -> None:
            called.append(name)

        return _fn

    monkeypatch.setitem(bot._COMMAND_HANDLERS, "help", _recorder("help"))
    monkeypatch.setattr(bot, "handle_message", _recorder("message"))
    monkeypatch.setattr(bot, "handle_file_upload", _recorder("upload"))
    monkeypatch.setattr(bot, "handle_callback_queries", _recorder("callback"))

    client = TelegramClient(_TOKEN, session=_FakeSession([]))
    asyncio.run(bot._dispatch(client, update))
    assert called == ([expected_target] if expected_target is not None else [])


@pytest.mark.parametrize(
    "outcome,match",
    [
        pytest.param(_FakeResponse(302, b""), "redirected unexpectedly", id="redirect-rejected"),
        pytest.param(
            niquests.ConnectionError(f"boom https://api.telegram.org/file/bot{_TOKEN}/documents/a.json"),
            r"bot<redacted>",
            id="error-redacts-token",
        ),
    ],
)
def test_download_telegram_file_safety(outcome, match: str):
    session = _FakeSession([outcome])
    url = f"https://api.telegram.org/file/bot{_TOKEN}/documents/a.json"

    with pytest.raises(niquests.HTTPError, match=match) as exc_info:
        asyncio.run(download_telegram_file(cast(niquests.AsyncSession, session), url))

    assert _TOKEN not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert session.calls[0][3] is False
