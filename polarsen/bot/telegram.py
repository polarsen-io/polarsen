import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, overload
from urllib.parse import quote

import msgspec
import niquests
from niquests import AsyncSession

from polarsen.logs import logs
from polarsen.telemetry.sentry import capture_exception

__all__ = (
    "ReplyMarkup",
    "TELEGRAM_API_BASE",
    "TelegramBadRequest",
    "TelegramClient",
    "TelegramError",
    "TelegramRateLimit",
    "TgCallbackQuery",
    "TgChat",
    "TgDocument",
    "TgFile",
    "TgMessage",
    "TgMessageEntity",
    "TgUpdate",
    "TgUser",
    "inline_keyboard",
    "redact_telegram_token",
    "reply_keyboard",
)

TELEGRAM_API_BASE = "https://api.telegram.org"
_BOT_TOKEN_RE = re.compile(r"bot\d+(?::|%3[Aa])[A-Za-z0-9_-]+")
_MAX_INLINE_RETRY_AFTER = 10

type ReplyMarkup = dict[str, object]


class TelegramError(Exception):
    """Telegram Bot API or transport failure with bot token redacted."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class TelegramBadRequest(TelegramError):
    """Telegram HTTP 400 Bad Request error."""


class TelegramRateLimit(TelegramError):
    """Telegram HTTP 429 rate-limit error with retry_after delay."""

    def __init__(self, message: str, *, retry_after: int, status_code: int | None = 429) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


def redact_telegram_token(text: str, token: str | None = None) -> str:
    """Scrub Telegram bot tokens from URLs and error strings."""
    cleaned = _BOT_TOKEN_RE.sub("bot<redacted>", text)
    if token:
        cleaned = cleaned.replace(token, "<redacted>")
    return cleaned


logging.getLogger("urllib3").setLevel(logging.ERROR)  # prevent retry warnings leaking bot<token> paths


class TgUser(msgspec.Struct):
    id: int
    first_name: str | None = None
    last_name: str | None = None
    language_code: str | None = None
    username: str | None = None


class TgChat(msgspec.Struct):
    id: int


class TgDocument(msgspec.Struct):
    file_id: str
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None


class TgMessageEntity(msgspec.Struct):
    type: str
    offset: int
    length: int


class TgMessage(msgspec.Struct, rename={"from_": "from"}):
    message_id: int
    chat: TgChat
    date: int = 0
    from_: TgUser | None = None
    text: str | None = None
    document: TgDocument | None = None
    entities: list[TgMessageEntity] | None = None
    message_thread_id: int | None = None
    is_topic_message: bool = False

    @property
    def is_accessible(self) -> bool:
        """Telegram marks inaccessible callback messages with date == 0."""
        return self.date != 0

    @property
    def reply_thread_id(self) -> int | None:
        """Forum topic thread ID when the message belongs to a topic."""
        return self.message_thread_id if self.is_topic_message else None


class TgCallbackQuery(msgspec.Struct, rename={"from_": "from"}):
    id: str
    from_: TgUser
    data: str | None = None
    message: TgMessage | None = None


class TgUpdate(msgspec.Struct):
    update_id: int
    message: TgMessage | None = None
    callback_query: TgCallbackQuery | None = None

    @property
    def effective_user(self) -> TgUser | None:
        if self.callback_query is not None:
            return self.callback_query.from_
        if self.message is not None:
            return self.message.from_
        return None

    @property
    def reply_chat_id(self) -> int | None:
        if self.message is not None:
            return self.message.chat.id
        if self.callback_query is not None and self.callback_query.message is not None:
            return self.callback_query.message.chat.id
        return None

    @property
    def reply_thread_id(self) -> int | None:
        if self.message is not None:
            return self.message.reply_thread_id
        if self.callback_query is not None and self.callback_query.message is not None:
            return self.callback_query.message.reply_thread_id
        return None


class TgFile(msgspec.Struct):
    file_id: str
    file_path: str | None = None


class _ResponseParams(msgspec.Struct):
    retry_after: int | None = None


class _ApiEnvelope(msgspec.Struct):
    ok: bool
    result: msgspec.Raw | msgspec.UnsetType = msgspec.UNSET
    description: str = ""
    error_code: int | None = None
    parameters: _ResponseParams | None = None


class _HttpResponse(Protocol):
    status_code: int | None
    content: bytes | None


class _HttpSession(Protocol):
    max_redirects: int

    async def post(
        self,
        url: str,
        *,
        json: dict[str, object],
        timeout: float,
        allow_redirects: bool,
    ) -> _HttpResponse: ...


def reply_keyboard(rows: Sequence[Sequence[str]], *, resize_keyboard: bool = True) -> ReplyMarkup:
    """Build a Telegram ReplyKeyboardMarkup payload."""
    return {
        "keyboard": [[{"text": label} for label in row] for row in rows],
        "resize_keyboard": resize_keyboard,
    }


def inline_keyboard(rows: Sequence[Sequence[tuple[str, str]]]) -> ReplyMarkup:
    """Build a Telegram InlineKeyboardMarkup payload."""
    return {
        "inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows],
    }


async def _wait_or_stop(shutdown_event: asyncio.Event, delay: float) -> bool:
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
        return True
    except TimeoutError:
        return False


@dataclass
class TelegramClient:
    """Minimal async Telegram Bot API client built on niquests and msgspec."""

    token: str = field(repr=False)
    api_base: str = field(default=TELEGRAM_API_BASE, kw_only=True)
    timeout: float = field(default=15.0, kw_only=True)
    session: _HttpSession | None = field(default=None, kw_only=True, repr=False)
    _base_url: str = field(init=False, repr=False)
    _owned_session: AsyncSession | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.token or any(ch.isspace() or ch in "/?#" for ch in self.token):
            raise ValueError("Invalid Telegram bot token")
        logging.getLogger("urllib3").setLevel(logging.ERROR)
        self.api_base = self.api_base.rstrip("/")
        self._base_url = f"{self.api_base}/bot{self.token}/"
        if self.session is not None:
            self.session.max_redirects = 0

    async def __aenter__(self) -> "TelegramClient":
        if self.session is None:
            session = AsyncSession(timeout=self.timeout)
            session.max_redirects = 0
            await session.__aenter__()
            self._owned_session = session
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._owned_session is not None:
            session = self._owned_session
            self._owned_session = None
            await session.__aexit__(None, None, None)

    def _get_session(self) -> _HttpSession | AsyncSession:
        session = self.session if self.session is not None else self._owned_session
        if session is None:
            raise RuntimeError("TelegramClient must be used inside an async with block")
        return session

    @overload
    async def _call[T](
        self,
        method: str,
        payload: dict[str, object],
        response_type: type[T],
        *,
        timeout: float | None = None,
        retry_rate_limit: bool = True,
    ) -> T: ...

    @overload
    async def _call(
        self,
        method: str,
        payload: dict[str, object],
        response_type: None = None,
        *,
        timeout: float | None = None,
        retry_rate_limit: bool = True,
    ) -> None: ...

    async def _call[T](
        self,
        method: str,
        payload: dict[str, object],
        response_type: type[T] | None = None,
        *,
        timeout: float | None = None,
        retry_rate_limit: bool = True,
    ) -> T | None:
        session = self._get_session()
        url = f"{self._base_url}{method}"
        req_timeout = self.timeout if timeout is None else timeout

        for attempt in range(2):
            try:
                resp = await session.post(url, json=payload, timeout=req_timeout, allow_redirects=False)
            except niquests.RequestException as exc:
                raise TelegramError(
                    redact_telegram_token(f"Telegram {method} request failed: {exc}", self.token)
                ) from None

            if resp.status_code is not None and 300 <= resp.status_code < 400:
                raise TelegramError(
                    f"Telegram {method} redirected unexpectedly (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                )

            try:
                envelope = msgspec.json.decode(resp.content or b"", type=_ApiEnvelope)
            except msgspec.DecodeError:
                raise TelegramError(
                    f"Telegram {method} returned HTTP {resp.status_code} with invalid JSON",
                    status_code=resp.status_code,
                ) from None

            if envelope.ok:
                if response_type is None:
                    return None
                if envelope.result is msgspec.UNSET:
                    raise TelegramError(f"Telegram {method} returned no result", status_code=resp.status_code)
                try:
                    return msgspec.json.decode(envelope.result, type=response_type)
                except msgspec.DecodeError as exc:
                    raise TelegramError(
                        f"Telegram {method} returned unexpected payload: {exc}",
                        status_code=resp.status_code,
                    ) from None

            code = envelope.error_code or resp.status_code
            desc = redact_telegram_token(envelope.description or f"HTTP {code}", self.token)
            if code == 429:
                raw_retry = envelope.parameters.retry_after if envelope.parameters else None
                retry_after = max(1, raw_retry if raw_retry is not None else 1)
                if retry_rate_limit and attempt == 0 and retry_after <= _MAX_INLINE_RETRY_AFTER:
                    await asyncio.sleep(retry_after)
                    continue
                raise TelegramRateLimit(desc, retry_after=retry_after, status_code=code)
            if code == 400:
                raise TelegramBadRequest(desc, status_code=code)
            raise TelegramError(desc, status_code=code)

        raise TelegramError(f"Telegram {method} failed after retries")  # pragma: no cover

    async def get_me(self) -> TgUser:
        return await self._call("getMe", {}, TgUser)

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> None:
        await self._call("deleteWebhook", {"drop_pending_updates": drop_pending_updates})

    async def set_chat_menu_button(self, button: Mapping[str, object], *, chat_id: int | None = None) -> None:
        """Set the menu button of one private chat, or the default one of all the others."""
        payload: dict[str, object] = {"menu_button": button}
        if chat_id is not None:
            payload["chat_id"] = chat_id
        await self._call("setChatMenuButton", payload)

    async def set_my_commands(self, commands: Mapping[str, str], *, language_code: str) -> None:
        """Replace the commands listed in private chats; an empty language code is for languages without their own."""
        payload: dict[str, object] = {
            "commands": [{"command": name, "description": text} for name, text in commands.items()],
            "scope": {"type": "all_private_chats"},
            "language_code": language_code,
        }
        await self._call("setMyCommands", payload)

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 30,
        limit: int | None = None,
        allowed_updates: Sequence[str] | None = None,
    ) -> list[TgUpdate]:
        payload: dict[str, object] = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        if limit is not None:
            payload["limit"] = limit
        if allowed_updates is not None:
            payload["allowed_updates"] = list(allowed_updates)
        return await self._call(
            "getUpdates",
            payload,
            list[TgUpdate],
            timeout=float(timeout) + 10.0,
            retry_rate_limit=False,
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: ReplyMarkup | None = None,
        message_thread_id: int | None = None,
    ) -> TgMessage:
        payload: dict[str, object] = {"chat_id": chat_id, "text": text}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        return await self._call("sendMessage", payload, TgMessage)

    async def reply(
        self,
        message: TgMessage,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: ReplyMarkup | None = None,
    ) -> TgMessage:
        """Send a message to the same chat and forum topic as message."""
        return await self.send_message(
            message.chat.id,
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            message_thread_id=message.reply_thread_id,
        )

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        """Acknowledge a button press, with an optional pop-up only the presser sees (200 characters at most)."""
        payload: dict[str, object] = {"callback_query_id": callback_query_id}
        if text is not None:
            payload |= {"text": text, "show_alert": True}
        await self._call("answerCallbackQuery", payload)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: ReplyMarkup | None = None,
    ) -> None:
        payload: dict[str, object] = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self._call("editMessageText", payload)

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        reply_markup: ReplyMarkup | None = None,
    ) -> None:
        markup = reply_markup if reply_markup is not None else {"inline_keyboard": []}
        await self._call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": markup},
        )

    async def get_file(self, file_id: str) -> TgFile:
        return await self._call("getFile", {"file_id": file_id}, TgFile)

    def file_url(self, file_path: str) -> str:
        """Build the Telegram file download URL for a getFile file_path."""
        cleaned = file_path.lstrip("/")
        if not cleaned or ".." in cleaned.split("/"):
            raise ValueError("Invalid Telegram file_path")
        return f"{self.api_base}/file/bot{self.token}/{quote(cleaned, safe='/')}"

    async def poll(
        self,
        shutdown_event: asyncio.Event,
        on_update: Callable[[TgUpdate], Awaitable[None]],
        *,
        timeout: int = 30,
        allowed_updates: Sequence[str] = ("message", "callback_query"),
    ) -> None:
        """Long-poll getUpdates until shutdown_event is set."""
        offset: int | None = None
        acked_offset: int | None = None
        backoff = 1.0

        while not shutdown_event.is_set():
            poll_task = asyncio.create_task(
                self.get_updates(offset=offset, timeout=timeout, allowed_updates=allowed_updates)
            )
            stop_task = asyncio.create_task(shutdown_event.wait())
            try:
                done, pending = await asyncio.wait({poll_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                for task in (poll_task, stop_task):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                raise

            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            if stop_task in done:
                if poll_task in done and not poll_task.cancelled():
                    poll_task.exception()
                break

            try:
                updates = poll_task.result()
            except TelegramRateLimit as exc:
                logs.warning(f"Telegram getUpdates rate-limited; retrying in {exc.retry_after}s")
                if await _wait_or_stop(shutdown_event, float(exc.retry_after)):
                    break
                continue
            except TelegramError as exc:
                logs.error(f"Telegram getUpdates failed: {exc}; retrying in {backoff:.0f}s")
                if await _wait_or_stop(shutdown_event, backoff):
                    break
                backoff = min(backoff * 2.0, 30.0)
                continue

            acked_offset = offset
            backoff = 1.0
            for update in updates:
                if shutdown_event.is_set():
                    break
                offset = max(offset or 0, update.update_id + 1)
                try:
                    await on_update(update)
                except Exception as exc:
                    if capture_exception is not None:
                        capture_exception(exc)
                    else:
                        logs.exception(f"Unhandled error while processing update {update.update_id}", exc_info=exc)

        if offset is not None and offset != acked_offset:
            with contextlib.suppress(TelegramError):
                await self.get_updates(offset=offset, timeout=0, limit=1, allowed_updates=allowed_updates)
