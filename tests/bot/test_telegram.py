import asyncio
import io
import logging
import zipfile
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import cast

import msgspec
import niquests
import pytest

from polarsen.bot import bot
from polarsen.bot import data as bot_data
from polarsen.bot.data import FileTooBigError, User, UserState, download_telegram_file
from polarsen.bot.sources import TELEGRAM_MAX_DOWNLOAD_BYTES
from polarsen.bot.telegram import (
    TelegramBadRequest,
    TelegramClient,
    TelegramError,
    TelegramRateLimit,
    TgCallbackQuery,
    TgChat,
    TgDocument,
    TgMessage,
    TgMessageEntity,
    TgUpdate,
    TgUser,
    inline_keyboard,
)
from polarsen.bot.utils import handle_errors

_TOKEN = "123456:SECRET_TOKEN_XYZ"


@dataclass
class _FakeResponse:
    status_code: int | None
    content: bytes | None
    headers: dict[str, str] = field(default_factory=dict)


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
            id="redirect-rejected",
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
    topic_msg = TgMessage(message_id=1, chat=TgChat(id=42), date=1, message_thread_id=99, is_topic_message=True)

    async def _run() -> TgMessage:
        return await client.reply(topic_msg, "<b>hi</b>", parse_mode="HTML", reply_markup=markup)

    with expectation as exc_info:
        msg = asyncio.run(_run())
        assert msg.message_id == 7
        assert session.calls[0][1] == {
            "chat_id": 42,
            "text": "<b>hi</b>",
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "Cancel", "callback_data": "cancel"}]]},
            "message_thread_id": 99,
        }
        assert session.calls[0][3] is False

    if exc_info is not None:
        assert _TOKEN not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

    assert len(session.calls) == expected_calls


def test_poll_offset_isolation_and_cancelled_poll_shutdown_ack():
    shutdown = asyncio.Event()
    get_updates_calls: list[tuple[int | None, int]] = []
    handled: list[int] = []

    async def _run() -> None:
        batch = [
            TgUpdate(update_id=10, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="boom")),
            TgUpdate(update_id=11, message=TgMessage(message_id=2, chat=TgChat(id=1), date=1, text="ok")),
        ]
        client = TelegramClient(_TOKEN, session=_FakeSession([]))

        async def _fake_get_updates(*, offset=None, timeout=30, limit=None, allowed_updates=None) -> list[TgUpdate]:
            get_updates_calls.append((offset, timeout))
            if offset is None:
                return batch
            if timeout > 0:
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
    assert get_updates_calls == [(None, 30), (12, 30), (12, 0)]


@pytest.mark.parametrize(
    "update,expected_target",
    [
        pytest.param(
            TgUpdate(
                update_id=1,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    text="/help",
                    entities=[TgMessageEntity(type="bot_command", offset=0, length=5)],
                ),
            ),
            "help",
            id="command",
        ),
        pytest.param(
            TgUpdate(
                update_id=2,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    text="/help@polarsen_bot extra",
                    entities=[TgMessageEntity(type="bot_command", offset=0, length=18)],
                ),
            ),
            "help",
            id="command-for-this-bot",
        ),
        pytest.param(
            TgUpdate(
                update_id=3,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    text="/help@OtherBot",
                    entities=[TgMessageEntity(type="bot_command", offset=0, length=14)],
                ),
            ),
            None,
            id="command-for-other-bot-ignored",
        ),
        pytest.param(
            TgUpdate(
                update_id=4,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    text="/unknown",
                    entities=[TgMessageEntity(type="bot_command", offset=0, length=8)],
                ),
            ),
            "unknown",
            id="unknown-command-gets-an-answer",
        ),
        pytest.param(
            TgUpdate(
                update_id=5,
                message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="/help"),
            ),
            "message",
            id="missing-entities-falls-back-to-text",
        ),
        pytest.param(
            TgUpdate(update_id=6, message=TgMessage(message_id=1, chat=TgChat(id=1), date=1, text="hello")),
            "message",
            id="plain-text",
        ),
        pytest.param(
            TgUpdate(
                update_id=7,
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
                update_id=8,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=1),
                    date=1,
                    document=TgDocument(file_id="f2", file_name="WhatsApp Chat with Ann.txt", mime_type="text/plain"),
                ),
            ),
            "upload",
            id="other-document-gets-an-answer",
        ),
        pytest.param(
            TgUpdate(update_id=10, message=TgMessage(message_id=1, chat=TgChat(id=-100), date=1, text="hello")),
            None,
            id="group-text-ignored",
        ),
        pytest.param(
            TgUpdate(
                update_id=11,
                message=TgMessage(
                    message_id=1,
                    chat=TgChat(id=-100),
                    date=1,
                    document=TgDocument(file_id="f1", file_name="chat.json", mime_type="application/json"),
                ),
            ),
            None,
            id="group-document-ignored",
        ),
        pytest.param(
            TgUpdate(
                update_id=9,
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
    monkeypatch.setattr(bot, "unknown_command_handler", _recorder("unknown"))
    monkeypatch.setattr(bot, "handle_message", _recorder("message"))
    monkeypatch.setattr(bot, "handle_file_upload", _recorder("upload"))
    monkeypatch.setattr(bot, "handle_callback_queries", _recorder("callback"))

    client = TelegramClient(_TOKEN, session=_FakeSession([]))
    asyncio.run(bot._dispatch(client, update, bot_username="polarsen_bot"))
    assert called == ([expected_target] if expected_target is not None else [])


@pytest.mark.parametrize(
    "refused",
    [
        pytest.param(False, id="accepted"),
        pytest.param(True, id="refusal-does-not-stop-the-bot"),
    ],
)
def test_publish_commands(refused: bool):
    """Telegram's menu lists what the bot answers to; Telegram refuses the whole list over one empty description."""
    body: dict[str, object] = {"ok": False, "error_code": 400, "description": "bad"} if refused else {"ok": True}
    response = _FakeResponse(status_code=400 if refused else 200, content=msgspec.json.encode({"result": True} | body))
    session = _FakeSession([response] * 3)
    asyncio.run(bot._publish_commands(TelegramClient(_TOKEN, session=session)))
    payloads = [payload for _, payload, *_ in session.calls]
    assert [p["language_code"] for p in payloads] == ["", "fr", "en"]
    for payload in payloads:
        assert payload["scope"] == {"type": "all_private_chats"}
        commands = cast(list[dict[str, str]], payload["commands"])
        assert {c["command"] for c in commands} == bot._COMMAND_HANDLERS.keys()
        assert all(c["description"] for c in commands)


@pytest.mark.parametrize(
    "user_id,url,refused,expected",
    [
        pytest.param(42, "https://x.test/app", False, "web_app", id="allowed"),
        pytest.param(43, "https://x.test/app", False, "default", id="not-allowed"),
        pytest.param(42, None, False, "default", id="no-address"),
        pytest.param(42, "https://x.test/app", True, "web_app", id="refusal-does-not-stop-the-bot"),
    ],
)
def test_publish_menu_button(monkeypatch, user_id: int, url: str | None, refused: bool, expected: str):
    """Only an account allowed in gets the Mini App button, and only in its own chat."""
    monkeypatch.setattr(bot, "MINI_APP_USERS", frozenset({42}))
    monkeypatch.setattr(bot, "MINI_APP_URL", url)
    body: dict[str, object] = {"ok": False, "error_code": 400, "description": "bad"} if refused else {"ok": True}
    response = _FakeResponse(status_code=400 if refused else 200, content=msgspec.json.encode({"result": True} | body))
    session = _FakeSession([response])
    asyncio.run(bot._publish_menu_button(TelegramClient(_TOKEN, session=session), user_id))
    [(_, payload, *_)] = session.calls
    assert payload["chat_id"] == user_id
    assert cast(dict[str, object], payload["menu_button"])["type"] == expected


def test_callback_guards_and_rate_limit_error_handler(monkeypatch):
    user = User(telegram_id=1, id=1)
    saved: list[bool] = []
    feedback_calls: list[tuple[int, str]] = []

    async def _load_user(_tg_user: TgUser) -> User:
        return user

    async def _save() -> None:
        saved.append(True)

    async def _give_feedback(question_id: int, feedback: str):
        feedback_calls.append((question_id, feedback))
        return {"status": "ok"}

    monkeypatch.setattr(User, "load_user", staticmethod(_load_user))
    monkeypatch.setattr(user, "save", _save)
    monkeypatch.setattr(bot, "give_feedback", _give_feedback)

    ok_bool = _FakeResponse(200, msgspec.json.encode({"ok": True, "result": True}))
    session = _FakeSession([ok_bool, ok_bool, ok_bool, ok_bool])
    client = TelegramClient(_TOKEN, session=session)

    # Stale selected_chat_id must be cleared on load and ignored on callback
    async def _fetch_user(_tg_id: int):
        return {
            "id": 1,
            "first_name": "A",
            "last_name": None,
            "api_keys": {},
            "meta": {"selected_chat_id": 999},
            "chats": [{"id": 10, "name": "Mine", "cutoff_date": "2026-01-01", "state": "ready"}],
            "uploads": [],
        }

    monkeypatch.setattr(User, "fetch_user", staticmethod(_fetch_user))
    asyncio.run(user.load())
    assert user.selected_chat_id is None

    stale_chat = TgUpdate(
        update_id=4,
        callback_query=TgCallbackQuery(
            id="q4",
            from_=TgUser(id=1),
            data="select-chat-999",
            message=TgMessage(message_id=4, chat=TgChat(id=1), date=1),
        ),
    )
    asyncio.run(bot.handle_callback_queries(client, stale_chat))
    assert user.selected_chat_id is None and saved == []

    # Invalid feedback payload must not reach API
    bad_fb = TgUpdate(
        update_id=1,
        callback_query=TgCallbackQuery(
            id="q1",
            from_=TgUser(id=1),
            data="feedback-12-ok-invalid",
            message=TgMessage(message_id=1, chat=TgChat(id=1), date=1),
        ),
    )
    asyncio.run(bot.handle_callback_queries(client, bad_fb))
    assert feedback_calls == []

    # Inaccessible callback message (date=0) must clear prior AWAITING_API_KEY so next message isn't saved for new provider
    user.state = UserState.AWAITING_API_KEY
    user.selected_model = "gpt-4o"
    inaccessible_model = TgUpdate(
        update_id=2,
        callback_query=TgCallbackQuery(
            id="q2",
            from_=TgUser(id=1),
            data="select-model-mistral-small-latest",
            message=TgMessage(message_id=2, chat=TgChat(id=1), date=0),
        ),
    )
    asyncio.run(bot.handle_callback_queries(client, inaccessible_model))
    assert user.state == UserState.NORMAL and saved == [True]

    # Exhausted 429 must not trigger another sendMessage inside handle_errors
    @handle_errors
    async def _rate_limited(_client: TelegramClient, _update: TgUpdate) -> None:
        raise TelegramRateLimit("Too Many Requests", retry_after=5)

    calls_before = len(session.calls)
    asyncio.run(
        _rate_limited(client, TgUpdate(update_id=3, message=TgMessage(message_id=3, chat=TgChat(id=1), date=1)))
    )
    assert len(session.calls) == calls_before


@pytest.mark.parametrize(
    "outcome,match",
    [
        pytest.param(_FakeResponse(302, b""), "HTTP 302", id="302-without-location-rejected"),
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


def test_client_repr_and_urllib3_level_hide_token():
    client = TelegramClient(_TOKEN, session=_FakeSession([]))
    assert _TOKEN not in repr(client)
    assert logging.getLogger("urllib3._async.connectionpool").getEffectiveLevel() >= logging.ERROR


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


_WHATSAPP_TXT = "12/01/2024, 10:00 - Ann: hello\n13/01/2024, 9:05\u202fPM - Bob: hi\n".encode()
_TELEGRAM_JSON = b'{"name": "Trip", "type": "private_group", "id": 1, "messages": [{}]}'
_GET_FILE_OK = _FakeResponse(200, msgspec.json.encode({"ok": True, "result": {"file_id": "f", "file_path": "d/f"}}))
_TOO_BIG = _FakeResponse(
    400, msgspec.json.encode({"ok": False, "error_code": 400, "description": "Bad Request: file is too big"})
)


@pytest.mark.parametrize(
    "filename,content,file_size,get_file,expected_upload,expected_reply",
    [
        pytest.param(
            "WhatsApp Chat with Ann.txt",
            _WHATSAPP_TXT,
            60,
            _GET_FILE_OK,
            ("whatsapp", "text/plain"),
            "History received",
            id="whatsapp-txt",
        ),
        pytest.param(
            "WhatsApp Chat - Ann.zip",
            _zip_bytes({"_chat.txt": b"[12/01/2024, 10:00:00] Ann: hello\n", "1.jpg": b"x"}),
            None,
            _GET_FILE_OK,
            ("whatsapp", "application/zip"),
            "History received",
            id="whatsapp-zip",
        ),
        pytest.param(
            "result.json",
            _TELEGRAM_JSON,
            70,
            _GET_FILE_OK,
            ("telegram", "application/json"),
            "History received",
            id="telegram-json",
        ),
        pytest.param(
            "result.json",
            b"\xef\xbb\xbf" + b" \n" * 200 + _TELEGRAM_JSON,
            None,
            _GET_FILE_OK,
            ("telegram", "application/json"),
            "History received",
            id="telegram-json-after-bom-and-blanks",
        ),
        pytest.param(
            "WhatsApp Chat with Ann.txt",
            _TELEGRAM_JSON,
            70,
            _GET_FILE_OK,
            ("telegram", "application/json"),
            "History received",
            id="content-wins-over-name",
        ),
        pytest.param(
            "data.json", b'{"users": []}', 13, _GET_FILE_OK, None, "neither a Telegram export", id="other-json"
        ),
        pytest.param(
            "result.json",
            b'{"id": 1, "name": "T", "type": "private_supergroup", "messages": []}',
            68,
            _GET_FILE_OK,
            None,
            "neither a Telegram export",
            id="telegram-json-without-message",
        ),
        pytest.param(
            "notes.txt", b"shopping list\n", 14, _GET_FILE_OK, None, "neither a Telegram export", id="other-text"
        ),
        pytest.param(
            "slack.zip",
            _zip_bytes({"users.json": b"[]"}),
            None,
            _GET_FILE_OK,
            None,
            "neither a Telegram export",
            id="other-zip",
        ),
        pytest.param("_chat.txt", _WHATSAPP_TXT, 60, _GET_FILE_OK, None, "chat name", id="whatsapp-without-chat-name"),
        pytest.param(
            "WhatsApp Chat - Ann.zip",
            b"",
            TELEGRAM_MAX_DOWNLOAD_BYTES + 1,
            None,
            None,
            "over 20 MB",
            id="too-big-announced-size",
        ),
        pytest.param("WhatsApp Chat - Ann.zip", b"", None, _TOO_BIG, None, "over 20 MB", id="too-big-get-file"),
        pytest.param(
            "WhatsApp Chat - Ann.zip",
            FileTooBigError("big"),
            None,
            _GET_FILE_OK,
            None,
            "over 20 MB",
            id="too-big-while-downloading",
        ),
    ],
)
def test_file_upload_detects_source(
    monkeypatch, filename, content, file_size, get_file, expected_upload, expected_reply
):
    user = User(telegram_id=1, id=5)
    uploads: list[tuple[str, str, str, bytes]] = []

    async def _load_user(_tg_user: TgUser) -> User:
        return user

    async def _fetch(url: str, max_bytes: int) -> bytes:
        assert max_bytes == TELEGRAM_MAX_DOWNLOAD_BYTES
        if isinstance(content, Exception):
            raise content
        return content

    async def _upload(data: bytes, user_id: int, filename: str, mime_type: str, chat_type: str):
        uploads.append((filename, chat_type, mime_type, data))

    monkeypatch.setattr(User, "load_user", staticmethod(_load_user))
    monkeypatch.setattr(bot, "fetch_telegram_file", _fetch)
    monkeypatch.setattr(bot, "upload_chat", _upload)

    session = _FakeSession([r for r in (get_file, _ok_msg()) if r is not None])
    client = TelegramClient(_TOKEN, session=session)
    update = TgUpdate(
        update_id=1,
        message=TgMessage(
            message_id=1,
            chat=TgChat(id=1),
            date=1,
            from_=TgUser(id=1),
            document=TgDocument(file_id="f", file_name=filename, file_size=file_size),
        ),
    )
    asyncio.run(bot.handle_file_upload(client, update))

    assert [(u[1], u[2]) for u in uploads] == ([expected_upload] if expected_upload else [])
    replies = [str(call[1]["text"]) for call in session.calls if call[0].endswith("/sendMessage")]
    assert len(replies) == 1 and expected_reply in replies[0]
    assert _TOKEN not in "".join(replies)


def test_fetch_telegram_file_stops_over_the_limit(monkeypatch):
    async def _chunks():
        for _ in range(10):
            yield b"x" * 10

    async def _download(_session, _url: str, chunk_size: int = -1):
        return _chunks(), None

    monkeypatch.setattr(bot_data, "download_telegram_file", _download)
    assert asyncio.run(bot_data.fetch_telegram_file("https://example.invalid/f", 100)) == b"x" * 100
    with pytest.raises(FileTooBigError):
        asyncio.run(bot_data.fetch_telegram_file("https://example.invalid/f", 99))
