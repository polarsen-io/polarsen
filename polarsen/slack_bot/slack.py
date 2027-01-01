import asyncio
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Protocol, cast
from urllib.parse import urlsplit

import msgspec
import niquests
from niquests import AsyncSession
from niquests.adapters import AsyncHTTPAdapter

__all__ = (
    "AuthInfo",
    "Envelope",
    "EventCallback",
    "SLACK_API_BASE",
    "SlackClient",
    "SlackError",
    "SlackEvent",
    "SlackRateLimit",
    "SlackSocket",
    "SlashCommand",
    "WebSocket",
    "new_session",
)

SLACK_API_BASE = "https://slack.com/api"
_MAX_INLINE_RETRY_AFTER = 30
# Linux only: fail a connection whose sent data stays unacknowledged this long (milliseconds)
_TCP_USER_TIMEOUT = getattr(socket, "TCP_USER_TIMEOUT", None)
_UNACKED_TIMEOUT_MS = 30_000
_RESPONSE_URL_HOSTS = frozenset({"hooks.slack.com", "hooks.slack-gov.com"})


class SlackError(Exception):
    """Slack API or transport failure; the message never holds a token, a URL or message text."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class SlackRateLimit(SlackError):
    """Slack HTTP 429 with the Retry-After delay in seconds."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message, status_code=HTTPStatus.TOO_MANY_REQUESTS)
        self.retry_after = retry_after


class SlackEvent(msgspec.Struct):
    type: str = ""
    channel: str | None = None
    channel_type: str | None = None
    user: str | None = None
    text: str | None = None
    ts: str | None = None
    thread_ts: str | None = None
    subtype: str | None = None
    bot_id: str | None = None
    app_id: str | None = None

    @property
    def reply_thread_ts(self) -> str | None:
        """Thread to answer in: the one the message is in, else a new one under it."""
        return self.thread_ts or self.ts


class EventCallback(msgspec.Struct):
    team_id: str | None = None
    event_id: str | None = None
    event: SlackEvent | None = None


class SlashCommand(msgspec.Struct):
    team_id: str
    user_id: str
    response_url: str
    command: str = ""
    text: str = ""
    trigger_id: str | None = None
    team_domain: str | None = None
    user_name: str | None = None


class Envelope(msgspec.Struct):
    type: str = ""
    envelope_id: str | None = None
    payload: msgspec.Raw = msgspec.Raw(b"null")
    reason: str | None = None


class AuthInfo(msgspec.Struct):
    team_id: str
    user_id: str
    team: str | None = None


class _ApiResponse(msgspec.Struct):
    ok: bool
    error: str = ""
    url: str = ""


class _DeadPeerAdapter(AsyncHTTPAdapter):
    """Makes the kernel give up on a peer that stopped answering, so the idle ping reveals a dead connection."""

    def init_poolmanager(self, *args: object, **pool_kwargs: object) -> None:
        options: list[tuple[int, int, int]] = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
        if _TCP_USER_TIMEOUT is not None:
            options.append((socket.IPPROTO_TCP, _TCP_USER_TIMEOUT, _UNACKED_TIMEOUT_MS))
        pool_kwargs.setdefault("socket_options", options)
        super().init_poolmanager(*args, **pool_kwargs)  # ty: ignore[invalid-argument-type]


def new_session(timeout: float) -> AsyncSession:
    """Create the HTTP session used for Slack, with dead peer detection on its TCP connections."""
    # HTTP/3 runs over UDP, where the TCP option cannot be set
    session = AsyncSession(timeout=timeout, disable_http3=True)
    for prefix in ("https://", "http://"):
        session.mount(prefix, _DeadPeerAdapter(disable_http3=True))
    return session


class WebSocket(Protocol):
    async def next_payload(self) -> str | bytes | None: ...

    async def send_payload(self, buf: str | bytes) -> None: ...

    async def ping(self) -> None: ...

    async def close(self) -> None: ...


class _HttpResponse(Protocol):
    status_code: int | None
    content: bytes | None

    @property
    def headers(self) -> Mapping[str, str]: ...


class _HttpSession(Protocol):
    async def post(
        self,
        url: str,
        *,
        json: dict[str, object],
        headers: dict[str, str],
        timeout: float,
        allow_redirects: bool,
    ) -> _HttpResponse: ...

    async def get(self, url: str, *, timeout: float, allow_redirects: bool) -> _HttpResponse: ...


@dataclass
class SlackSocket:
    """One Socket Mode connection; transport failures surface as SlackError, an idle read as TimeoutError."""

    ws: WebSocket = field(repr=False)

    async def receive(self) -> Envelope | None:
        """Wait for the next message; None once Slack closed the connection, an empty envelope if unreadable."""
        try:
            raw = await self.ws.next_payload()
        except Exception as exc:
            if isinstance(exc, (TimeoutError, niquests.Timeout)):
                raise TimeoutError("No Socket Mode message received") from None
            raise SlackError(f"Socket Mode read failed ({type(exc).__name__})") from None
        if raw is None:
            return None
        try:
            return msgspec.json.decode(raw, type=Envelope)
        except msgspec.DecodeError:
            return Envelope()

    async def ack(self, envelope_id: str) -> None:
        """Acknowledge an envelope so Slack does not deliver it again."""
        await self._send(lambda: self.ws.send_payload(msgspec.json.encode({"envelope_id": envelope_id}).decode()))

    async def ping(self) -> None:
        """Send a ping frame, which fails once the connection is known to be dead."""
        await self._send(self.ws.ping)

    async def _send(self, action: Callable[[], Awaitable[None]]) -> None:
        try:
            await action()
        except Exception as exc:
            raise SlackError(f"Socket Mode write failed ({type(exc).__name__})") from None

    async def close(self) -> None:
        try:
            await self.ws.close()
        except Exception:
            pass


@dataclass
class SlackClient:
    """Minimal async Slack client for Socket Mode, built on niquests and msgspec."""

    app_token: str = field(repr=False)
    bot_token: str = field(repr=False)
    api_base: str = field(default=SLACK_API_BASE, kw_only=True)
    timeout: float = field(default=15.0, kw_only=True)
    # An idle connection is pinged after this long without any frame
    socket_idle_timeout: float = field(default=30.0, kw_only=True)
    session: _HttpSession | None = field(default=None, kw_only=True, repr=False)
    _owned_session: AsyncSession | None = field(default=None, init=False, repr=False)

    async def __aenter__(self) -> "SlackClient":
        if self.session is None:
            session = new_session(self.timeout)
            await session.__aenter__()
            self._owned_session = session
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._owned_session is not None:
            session, self._owned_session = self._owned_session, None
            await session.__aexit__(None, None, None)

    def _get_session(self) -> _HttpSession:
        session = self.session if self.session is not None else self._owned_session
        if session is None:
            raise RuntimeError("SlackClient must be used inside an async with block")
        return cast(_HttpSession, session)

    async def _post(self, name: str, url: str, payload: dict[str, object], token: str | None) -> bytes:
        """POST JSON to Slack, waiting once for a short Retry-After; name is the only detail put in errors."""
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        for attempt in range(2):
            try:
                resp = await self._get_session().post(
                    url, json=payload, headers=headers, timeout=self.timeout, allow_redirects=False
                )
            except niquests.RequestException as exc:
                raise SlackError(f"Slack {name} request failed ({type(exc).__name__})") from None
            if resp.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                if attempt == 0 and retry_after <= _MAX_INLINE_RETRY_AFTER:
                    await asyncio.sleep(retry_after)
                    continue
                raise SlackRateLimit(f"Slack {name} rate-limited", retry_after=retry_after)
            if resp.status_code != HTTPStatus.OK:
                raise SlackError(f"Slack {name} returned HTTP {resp.status_code}", status_code=resp.status_code)
            return resp.content or b""
        raise SlackError(f"Slack {name} failed after retries")  # pragma: no cover

    async def _call(self, method: str, payload: dict[str, object], token: str) -> bytes:
        body = await self._post(method, f"{self.api_base}/{method}", payload, token)
        try:
            result = msgspec.json.decode(body, type=_ApiResponse)
        except msgspec.DecodeError:
            raise SlackError(f"Slack {method} returned invalid JSON") from None
        if not result.ok:
            raise SlackError(f"Slack {method} failed: {result.error or 'unknown error'}")
        return body

    async def auth_test(self) -> AuthInfo:
        """Check the bot token and return the workspace and bot user it belongs to."""
        body = await self._call("auth.test", {}, self.bot_token)
        try:
            return msgspec.json.decode(body, type=AuthInfo)
        except msgspec.DecodeError:
            raise SlackError("Slack auth.test returned an unexpected payload") from None

    async def post_message(self, channel: str, text: str, *, thread_ts: str | None = None) -> None:
        """Post mrkdwn text to a conversation the app is in, or to one of its threads; text must already be escaped."""
        payload: dict[str, object] = {
            "channel": channel,
            "text": text,
            "mrkdwn": True,
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if thread_ts is not None:
            payload["thread_ts"] = thread_ts
        await self._call("chat.postMessage", payload, self.bot_token)

    async def respond(self, response_url: str, text: str) -> None:
        """Answer a slash command so that only the user who ran it sees the text."""
        parts = urlsplit(response_url)
        if parts.scheme != "https" or parts.hostname not in _RESPONSE_URL_HOSTS:
            raise SlackError("Slack response_url is not a Slack hook")
        await self._post(
            "response_url", response_url, {"response_type": "ephemeral", "text": text, "mrkdwn": True}, None
        )

    async def open_socket(self) -> SlackSocket:
        """Ask Slack for a Socket Mode URL and connect to it."""
        body = await self._call("apps.connections.open", {}, self.app_token)
        url = msgspec.json.decode(body, type=_ApiResponse).url
        if not url.startswith("wss://"):
            raise SlackError("Slack apps.connections.open returned no WebSocket URL")
        try:
            resp = await self._get_session().get(url, timeout=self.socket_idle_timeout, allow_redirects=False)
        except Exception as exc:
            raise SlackError(f"Socket Mode connection failed ({type(exc).__name__})") from None
        extension = getattr(resp, "extension", None)
        if resp.status_code != HTTPStatus.SWITCHING_PROTOCOLS or extension is None:
            raise SlackError(f"Socket Mode connection refused (HTTP {resp.status_code})", status_code=resp.status_code)
        return SlackSocket(cast(WebSocket, extension))


def _parse_retry_after(value: str | None) -> int:
    try:
        return max(1, int(value or ""))
    except ValueError:
        return 1
