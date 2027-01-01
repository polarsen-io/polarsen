from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus

import msgspec
import niquests

from polarsen.slack_bot.env import API_URI, api_headers

__all__ = ("ApiError", "ApiResponse", "Chat", "Chats", "LinkCode", "Models", "NotLinked", "PolarsenApi", "SlackUser")


class ApiResponse(msgspec.Struct):
    status_code: int
    content: bytes
    retry_after: str | None = None


type Transport = Callable[[str, str, Mapping[str, str], dict[str, object] | None], Awaitable[ApiResponse]]


@dataclass(frozen=True, slots=True)
class SlackUser:
    """Who a Slack request came from, as Slack reported it; names are for display only."""

    team_id: str
    user_id: str
    team_name: str | None = None
    user_name: str | None = None


class ApiError(Exception):
    """The internal API refused a request; reason is its own wording and holds no question or answer."""

    def __init__(
        self,
        status_code: int,
        *,
        error_code: str | None = None,
        reason: str = "",
        missing: str | None = None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(f"API request failed with status {status_code}")
        self.status_code = status_code
        self.error_code = error_code
        self.reason = reason
        self.missing = missing
        self.retry_after = retry_after


class NotLinked(ApiError):
    """The Slack user is not linked to a Polarsen account."""


class LinkCode(msgspec.Struct):
    code: str
    expires_in_minutes: int


class Chat(msgspec.Struct):
    id: int
    name: str
    message_count: int = 0


class Chats(msgspec.Struct):
    selected_chat_id: int | None
    chats: list[Chat]


class _Model(msgspec.Struct):
    name: str


class Models(msgspec.Struct):
    selected_model: str | None
    models: list[_Model]


class _Answer(msgspec.Struct):
    response: str


class _ErrorPayload(msgspec.Struct):
    missing: str | None = None


class _ErrorBody(msgspec.Struct):
    error_code: str | None = None
    reason: str = ""
    payload: _ErrorPayload | None = None


async def _http_transport(
    method: str, path: str, params: Mapping[str, str], body: dict[str, object] | None
) -> ApiResponse:
    async with niquests.AsyncSession() as session:
        resp = await session.request(
            method, f"{API_URI}{path}", params=dict(params), json=body, headers=api_headers(), timeout=120
        )
    return ApiResponse(
        status_code=resp.status_code or 0, content=resp.content or b"", retry_after=resp.headers.get("Retry-After")
    )


@dataclass
class PolarsenApi:
    """Calls the internal API for one Slack user; the API decides which account that user is."""

    transport: Transport = field(default=_http_transport, repr=False)

    async def _request[T](
        self, user: SlackUser, method: str, path: str, response_type: type[T], body: dict[str, object] | None = None
    ) -> T:
        try:
            resp = await self.transport(method, path, {"team_id": user.team_id, "slack_user_id": user.user_id}, body)
        except niquests.RequestException:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE) from None
        if resp.status_code < HTTPStatus.BAD_REQUEST:
            return msgspec.json.decode(resp.content, type=response_type)
        try:
            error = msgspec.json.decode(resp.content, type=_ErrorBody)
        except msgspec.DecodeError:
            error = _ErrorBody()
        kind = NotLinked if error.error_code == "user_not_found" else ApiError
        raise kind(
            resp.status_code,
            error_code=error.error_code,
            reason=error.reason,
            missing=error.payload.missing if error.payload else None,
            retry_after=resp.retry_after,
        )

    async def create_link_code(self, user: SlackUser) -> LinkCode:
        body: dict[str, object] = {"workspace_name": user.team_name, "account_name": user.user_name}
        return await self._request(user, "POST", "/slack/link-codes", LinkCode, body)

    async def unlink(self, user: SlackUser) -> None:
        await self._request(user, "DELETE", "/slack/link", msgspec.Raw)

    async def list_chats(self, user: SlackUser) -> Chats:
        return await self._request(user, "GET", "/slack/chats", Chats)

    async def select_chat(self, user: SlackUser, chat_id: int) -> None:
        await self._request(user, "PUT", "/slack/chats/selected", msgspec.Raw, {"chat_id": chat_id})

    async def list_models(self, user: SlackUser) -> Models:
        return await self._request(user, "GET", "/slack/models", Models)

    async def select_model(self, user: SlackUser, model: str) -> None:
        await self._request(user, "PUT", "/slack/models/selected", msgspec.Raw, {"model": model})

    async def ask(self, user: SlackUser, question: str) -> str:
        """Ask the user's selected chat and return the answer as Markdown."""
        answer = await self._request(user, "POST", "/slack/ask", _Answer, {"question": question})
        return answer.response
