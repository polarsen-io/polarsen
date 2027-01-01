import typing
from dataclasses import dataclass, field
from enum import Enum
from http import HTTPStatus
from typing import Literal, TypedDict

import msgspec
import niquests
from niquests import AsyncSession, HTTPError

from polarsen.common.utils import AISource, get_source_from_model, is_valid_source
from polarsen.logs import logs
from . import models
from .env import API_URI, api_headers
from .intl import i18n
from .telegram import TgUser, redact_telegram_token

__all__ = (
    "FileTooBigError",
    "MissingApiKeyError",
    "User",
    "UserState",
    "ask_question",
    "fetch_telegram_file",
    "give_feedback",
    "upload_chat",
)


class MissingApiKeyError(Exception):
    """Raised when the server has no stored BYOK API key for the requested model provider."""


class DuplicateUploadError(Exception):
    """Raised when the user already uploaded the same file."""


class ChatBusyError(Exception):
    """Raised when a chat cannot be deleted yet, as an upload is being processed."""


class FileTooBigError(Exception):
    """Raised when a Telegram file is larger than what the bot may download."""


class UserState(Enum):
    NORMAL = "normal"
    AWAITING_API_KEY = "awaiting_api_key"


class LastQuestion(TypedDict):
    question_id: int
    chat_id: int
    results: list[models.SourcedEmbeddingResult]
    response: str


@dataclass
class User:
    telegram_id: int
    first_name: str | None = None
    last_name: str | None = None
    lang_code: str = "en"
    id: int | None = None  # This will be set after loading the user from the API
    api_keys: dict[AISource, str] = field(default_factory=dict)
    chats: list[models.Chat] = field(default_factory=list)
    uploads: list[models.ChatUpload] = field(default_factory=list)
    sorter: Literal["polarsen", "agent"] = "polarsen"
    selected_chat_id: int | None = None
    selected_model: str | None = None
    state: UserState = UserState.NORMAL
    last_question: LastQuestion | None = None

    @property
    def selected_chat_name(self) -> str | None:
        """Get the name of the selected chat, or empty if no chat is selected."""
        if self.selected_chat_id is None:
            return None
        for chat in self.chats:
            if chat["id"] == self.selected_chat_id:
                return chat["name"]
        return None

    @property
    def selected_model_source(self) -> AISource:
        """Get the source (mistral, openai, ...) of the selected model, or raise if no model is selected."""
        if self.selected_model is None:
            raise ValueError("No model selected")
        return get_source_from_model(self.selected_model)

    @property
    def selected_model_api_key(self) -> str | None:
        """Get the API key for the selected model, or None if no model is selected or no API key is set."""
        return self.api_keys.get(self.selected_model_source)

    @property
    def needs_ai_key(self) -> bool:
        """Whether uploads wait for a key: without one, only the user's own agent sorts messages."""
        return self.sorter != "agent" and not any(self.api_keys.values())

    @property
    def data(self) -> models.NewUser:
        meta: models.UserMeta = {}
        if self.selected_chat_id is not None:
            meta["selected_chat_id"] = self.selected_chat_id
        if self.selected_model is not None:
            meta["selected_model"] = self.selected_model
        # Omit api_keys so profile/meta flushes never overwrite keys mutated outside the bot
        return {
            "telegram_id": f"user{self.telegram_id}",
            "first_name": self.first_name,
            "last_name": self.last_name,
            "meta": meta,
        }

    async def save(self):
        logs.debug(f"Saving user {self.telegram_id!r}")
        _user = await self.fetch_save_user(self.data)
        self.id = _user["id"]
        self.api_keys = {k: v for k, v in (_user.get("api_keys") or {}).items() if is_valid_source(k)}

    async def save_api_key(self, source: AISource, api_key: str) -> None:
        """Persist a single provider API key immediately via the dedicated key endpoint."""
        if self.id is None:
            await self.save()
        if self.id is None:
            raise ValueError("User ID is not set. Unable to save API key.")
        async with AsyncSession() as session:
            resp = await session.put(
                f"{API_URI}/users/{self.id}/keys/{source}",
                json={"api_key": api_key},
                headers=api_headers(),
            )
        _check_response(resp)
        self.api_keys[source] = api_key

    async def delete_chat(self, chat_id: int) -> None:
        """Delete one of the user's chats for good, and check that it is gone."""
        async with AsyncSession() as session:
            resp = await session.delete(
                f"{API_URI}/chats/{chat_id}", params={"user_id": str(self.id)}, headers=api_headers()
            )
        if resp.status_code == HTTPStatus.CONFLICT:
            raise ChatBusyError
        if resp.status_code != HTTPStatus.NOT_FOUND:
            _check_response(resp)
        await self.refresh()
        if any(chat["id"] == chat_id for chat in self.chats):
            raise HTTPError(f"Chat {chat_id} is still there after its deletion")

    @staticmethod
    async def save_all_users():
        data = [user.data for user in _USERS.values()]
        if not data:
            return
        async with AsyncSession() as session:
            resp = await session.post(f"{API_URI}/users/bulk", json=data, headers=api_headers())
            resp.raise_for_status()

    @classmethod
    async def load_user(cls, tg_user: TgUser):
        """Return the cached user with fresh server data, keeping its in-memory state and selections."""
        user = _USERS.get(tg_user.id)
        if user is None:
            user = cls(telegram_id=tg_user.id)
            await user.load()
            _USERS[tg_user.id] = user
        else:
            await user.refresh()
        user.lang_code = tg_user.language_code or "en"
        return user

    async def load(self):
        logs.debug(f"Loading user {self.telegram_id!r}")
        data = await self.fetch_user(self.telegram_id)
        if data is None:
            await self.save()
            return
        meta = data.get("meta") or {}
        self.selected_model = meta.get("selected_model")
        self.selected_chat_id = meta.get("selected_chat_id")
        self._apply(data)

    async def refresh(self) -> None:
        """Reload what the server owns: profile, keys, chats and uploads."""
        data = await self.fetch_user(self.telegram_id)
        if data is None:
            self.chats, self.selected_chat_id, self.last_question = [], None, None
            await self.save()
            return
        self._apply(data)

    def _apply(self, data: models.User) -> None:
        self.id = data.get("id")
        self.first_name = data.get("first_name")
        self.last_name = data.get("last_name")
        self.api_keys = {k: v for k, v in (data.get("api_keys") or {}).items() if is_valid_source(k)}
        self.chats = data.get("chats", [])
        self.uploads = data.get("uploads", [])
        self.sorter = data.get("sorter", "polarsen")
        chat_ids = {chat["id"] for chat in self.chats}
        if self.selected_chat_id not in chat_ids:
            self.selected_chat_id = None
        if self.last_question is not None and self.last_question["chat_id"] not in chat_ids:
            self.last_question = None

    def t(self, key: str, *args, **kwargs) -> str:
        return i18n.get(self.lang_code, key, *args, **kwargs)

    @staticmethod
    async def fetch_user(telegram_id: int) -> models.User | None:
        params = {
            "telegram_id": f"user{telegram_id}",
        }
        async with AsyncSession() as session:
            resp = await session.get(f"{API_URI}/users", params=params, headers=api_headers())
        body = _check_response(resp)
        if body.strip() in (b"", b"null"):
            return None
        return msgspec.json.decode(body, type=models.User)

    @staticmethod
    async def fetch_save_user(data: models.NewUser) -> models.User:
        async with AsyncSession() as session:
            resp = await session.post(f"{API_URI}/users", json=data, headers=api_headers())
        return _decode_response(resp, models.User)

    def set_last_question(
        self, question_id: int, chat_id: int, results: list[models.SourcedEmbeddingResult], response: str
    ):
        """Set the last question asked by the user."""
        self.last_question = LastQuestion(question_id=question_id, chat_id=chat_id, results=results, response=response)

    @staticmethod
    def leave_key_prompt(telegram_id: int) -> None:
        """Stop reading the next message of a cached user as an API key."""
        user = _USERS.get(telegram_id)
        if user is not None and user.state == UserState.AWAITING_API_KEY:
            user.state = UserState.NORMAL


_USERS: dict[int, User] = {}  # Cache for users loaded from the API


def _check_response(resp: niquests.Response) -> bytes:
    try:
        resp.raise_for_status()
    except HTTPError:
        logs.error(f"API request failed with status {resp.status_code}")
        raise HTTPError(f"API request failed with status {resp.status_code}", response=resp) from None
    return resp.content or b""


def _decode_response[T](resp: niquests.Response, response_type: type[T]) -> T:
    return msgspec.json.decode(_check_response(resp), type=response_type)


async def ask_question(chat_id: int, question: str, model: str, user_id: int) -> models.SourcedAskQuestion:
    """Ask a question; the API resolves the user's live encrypted BYOK key server-side."""
    params = {"question": question, "model": model, "user_id": str(user_id)}
    async with AsyncSession() as session:
        resp = await session.get(f"{API_URI}/chats/{chat_id}/ask", params=params, headers=api_headers())
    if resp.status_code == HTTPStatus.BAD_REQUEST and resp.content:
        try:
            body = msgspec.json.decode(resp.content)
        except msgspec.DecodeError:
            body = None
        if isinstance(body, dict) and body.get("error_code") == "missing_api_key":
            raise MissingApiKeyError(str(body.get("reason") or "Missing API key"))
    return _decode_response(resp, models.SourcedAskQuestion)


async def give_feedback(question_id: int, feedback: str) -> models.Status:
    params = {"feedback": feedback}
    async with AsyncSession() as session:
        resp = await session.patch(f"{API_URI}/questions/{question_id}", params=params, headers=api_headers())
    return _decode_response(resp, models.Status)


async def download_telegram_file(
    session: niquests.AsyncSession,
    url: str,
    chunk_size: int = -1,
) -> tuple[typing.AsyncIterable[bytes], int | None]:
    try:
        resp = await session.get(url, stream=True, allow_redirects=False)
        if resp.status_code != HTTPStatus.OK:
            raise HTTPError(f"Telegram file download failed with HTTP {resp.status_code}")
        content_length = resp.headers.get("Content-Length")
    except niquests.RequestException as exc:
        raise HTTPError(redact_telegram_token(f"Telegram file download failed: {exc}")) from None

    # Parse content_length to int if available
    parsed_content_length = int(content_length) if content_length is not None else None

    async def chunk_generator():
        try:
            content = await resp.iter_content(chunk_size=chunk_size)
            async for chunk in content:
                yield chunk
        except niquests.RequestException as exc:
            raise HTTPError(redact_telegram_token(f"Telegram file download failed: {exc}")) from None

    return chunk_generator(), parsed_content_length


async def fetch_telegram_file(url: str, max_bytes: int) -> bytes:
    """Download a Telegram file into memory, refusing anything over max_bytes."""
    content = bytearray()
    async with AsyncSession() as session:
        chunks, _ = await download_telegram_file(session, url, chunk_size=64 * 1024)
        async for chunk in chunks:
            content += chunk
            if len(content) > max_bytes:
                raise FileTooBigError(f"Telegram file exceeds {max_bytes} bytes")
    return bytes(content)


async def upload_chat(content: bytes, user_id: int, filename: str, mime_type: str, chat_type: str) -> models.ChatUpload:
    """Upload a chat export to the server for ingestion."""
    params = {
        "user_id": str(user_id),
        "filename": filename,
        "mime_type": mime_type,
        "chat_type": chat_type,
    }
    headers = api_headers({"X-Content-Length": str(len(content))})
    async with AsyncSession() as session:
        resp = await session.post(f"{API_URI}/chats/upload", data=content, headers=headers, params=params)

    if resp.status_code == HTTPStatus.CONFLICT:
        raise DuplicateUploadError
    return _decode_response(resp, models.ChatUpload)
