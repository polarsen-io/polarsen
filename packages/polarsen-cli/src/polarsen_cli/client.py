import mimetypes
from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import BinaryIO, Protocol, cast
from urllib.parse import quote, urlsplit

import msgspec
import niquests

from polarsen_cli.auth import StoredToken
from polarsen_cli.config import resolve_base_url
from polarsen_cli.models import (
    AIModel,
    AISource,
    AskResponse,
    ChatDetail,
    ChatSummary,
    CreatedToken,
    DiscussionBatch,
    Discussions,
    KeysStatus,
    Link,
    LinkResult,
    MessagesPage,
    SavedDiscussions,
    SearchResponse,
    Sorter,
    StatusResponse,
    TokenInfo,
    TokenScope,
    UploadStatus,
    UserInfo,
)

__all__ = ("DEFAULT_ASK_MODEL", "PolarsenAPIError", "PolarsenClient")

# Mirrors polarsen.common.chat.DEFAULT_ASK_MODEL, which this package cannot import
DEFAULT_ASK_MODEL = "gpt-6-luna"

_DEFAULT_TIMEOUT = 60.0
# MIME type of the sources with a single export format; the others are guessed from the file name
_DEFAULT_MIME_TYPES: dict[str, str] = {"telegram": "application/json", "slack": "application/zip"}


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return scheme, host, port


class PolarsenAPIError(RuntimeError):
    """HTTP or API error returned by the Polarsen backend."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        error_code: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_code = error_code
        self.payload = dict(payload or {})


class HttpResponse(Protocol):
    @property
    def status_code(self) -> int | None: ...

    @property
    def content(self) -> bytes | None: ...


class HttpSession(Protocol):
    @property
    def headers(self) -> MutableMapping[str, str]: ...

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | list[str]] | None = None,
        data: bytes | BinaryIO | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> HttpResponse: ...

    def close(self) -> None: ...


def _extract_error(response: HttpResponse) -> tuple[str, str | None, dict[str, object]]:
    raw = response.content or b""
    try:
        body = msgspec.json.decode(raw)
    except msgspec.DecodeError:
        text = raw.decode("utf-8", errors="replace").strip()
        return text or f"HTTP {response.status_code}", None, {}
    if isinstance(body, dict):
        reason = body.get("reason") or body.get("detail") or body.get("message")
        code = body.get("error_code")
        payload = body.get("payload")
        if reason is not None:
            return str(reason), str(code) if code is not None else None, payload if isinstance(payload, dict) else {}
    return f"HTTP {response.status_code}", None, {}


class PolarsenClient:
    """Synchronous niquests client for the Polarsen /v1 and /mcp endpoints."""

    def __init__(
        self,
        *,
        token: StoredToken | None = None,
        base_url: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        session: HttpSession | None = None,
    ) -> None:
        self._base = resolve_base_url(base_url, token.base_url if token else None)
        if token is not None and token.base_url is not None and _origin(self._base) != _origin(token.base_url):
            raise ValueError(
                f"Refusing to send stored token bound to {token.base_url!r} to a different origin {self._base!r}. "
                "Re-run `polarsen login --base-url ...` or set POLARSEN_TOKEN explicitly."
            )
        self._timeout = timeout
        self._owns_session = session is None
        self._session: HttpSession = session if session is not None else cast(HttpSession, niquests.Session())
        if token is not None:
            scheme = token.token_type.title()
            self._session.headers["Authorization"] = f"{scheme} {token.access_token}"

    @property
    def base_url(self) -> str:
        return self._base

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "PolarsenClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, object] | None = None,
        json_body: object | None = None,
        data: bytes | BinaryIO | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        url = f"{self._base}{path}"
        # A list is sent as a repeated query parameter
        filtered_params: dict[str, str | list[str]] = {
            k: [str(item) for item in v] if isinstance(v, list) else str(v)
            for k, v in (params or {}).items()
            if v is not None
        }
        req_headers = dict(headers or {})
        body_payload: bytes | BinaryIO | None = data
        if json_body is not None:
            body_payload = msgspec.json.encode(json_body)
            req_headers.setdefault("Content-Type", "application/json")
        response = self._session.request(
            method,
            url,
            params=filtered_params or None,
            data=body_payload,
            headers=req_headers or None,
            timeout=self._timeout,
        )
        if response.status_code is not None and response.status_code >= 400:
            message, code, payload = _extract_error(response)
            raise PolarsenAPIError(response.status_code, message, error_code=code, payload=payload)
        return response

    def _decode[T](self, response: HttpResponse, target_type: type[T]) -> T:
        return msgspec.json.decode(response.content or b"", type=target_type)

    def me(self) -> UserInfo:
        return self._decode(self._raw_request("GET", "/v1/me"), UserInfo)

    def models(self) -> list[AIModel]:
        return self._decode(self._raw_request("GET", "/v1/models"), list[AIModel])

    def list_chats(self) -> list[ChatSummary]:
        return self._decode(self._raw_request("GET", "/v1/chats"), list[ChatSummary])

    def get_chat(self, chat_id: int) -> ChatDetail:
        return self._decode(self._raw_request("GET", f"/v1/chats/{chat_id}"), ChatDetail)

    def get_messages(
        self,
        chat_id: int,
        *,
        before_id: int | None = None,
        after_id: int | None = None,
        around_id: int | None = None,
        window: int | None = None,
        since: str | None = None,
        until: str | None = None,
        sender: str | None = None,
        q: str | None = None,
        limit: int | None = None,
    ) -> MessagesPage:
        resp = self._raw_request(
            "GET",
            f"/v1/chats/{chat_id}/messages",
            params={
                "before_id": before_id,
                "after_id": after_id,
                "around_id": around_id,
                "window": window,
                "since": since,
                "until": until,
                "sender": sender,
                "q": q,
                "limit": limit,
            },
        )
        return self._decode(resp, MessagesPage)

    def search(self, query: str, *, chat_id: int | None = None, limit: int = 10) -> SearchResponse:
        body: dict[str, object] = {"query": query, "limit": limit}
        if chat_id is not None:
            body["chat_id"] = chat_id
        return self._decode(self._raw_request("POST", "/v1/search", json_body=body), SearchResponse)

    def ask(self, chat_id: int, question: str, *, model: str = DEFAULT_ASK_MODEL, limit: int = 5) -> AskResponse:
        resp = self._raw_request(
            "POST",
            f"/v1/chats/{chat_id}/ask",
            json_body={"question": question, "model": model, "limit": limit},
        )
        return self._decode(resp, AskResponse)

    def set_sorter(self, sorter: Sorter) -> StatusResponse:
        return self._decode(self._raw_request("PUT", "/v1/me/sorter", json_body={"sorter": sorter}), StatusResponse)

    def next_discussions(self, chat_id: int, *, limit: int = 100) -> DiscussionBatch:
        resp = self._raw_request("GET", f"/v1/chats/{chat_id}/discussions/next", params={"limit": limit})
        return self._decode(resp, DiscussionBatch)

    def save_discussions(self, chat_id: int, discussions: Discussions) -> SavedDiscussions:
        resp = self._raw_request("POST", f"/v1/chats/{chat_id}/discussions", json_body=discussions)
        return self._decode(resp, SavedDiscussions)

    def list_uploads(self) -> list[UploadStatus]:
        return self._decode(self._raw_request("GET", "/v1/uploads"), list[UploadStatus])

    def upload_file(
        self,
        path: Path,
        *,
        filename: str | None = None,
        chat_type: str = "telegram",
        mime_type: str | None = None,
        chats: Sequence[str] | None = None,
    ) -> UploadStatus:
        resolved = path.expanduser()
        if not resolved.is_file():
            raise FileNotFoundError(f"Upload file not found: {resolved}")
        resolved_mime = (
            mime_type
            or _DEFAULT_MIME_TYPES.get(chat_type)
            or mimetypes.guess_type(resolved.name)[0]
            or "application/octet-stream"
        )
        # Stream an open binary file and let niquests compute HTTP framing (never emit Content-Length + chunked).
        with resolved.open("rb") as handle:
            resp = self._raw_request(
                "POST",
                "/v1/uploads",
                params={
                    "filename": filename or resolved.name,
                    "chat_type": chat_type,
                    "mime_type": resolved_mime,
                    "chats": list(chats) if chats else None,
                },
                data=handle,
                headers={"Content-Type": resolved_mime},
            )
        return self._decode(resp, UploadStatus)

    def list_keys(self) -> KeysStatus:
        return self._decode(self._raw_request("GET", "/v1/keys"), KeysStatus)

    def set_key(self, source: AISource, api_key: str) -> StatusResponse:
        resp = self._raw_request("PUT", f"/v1/keys/{source}", json_body={"api_key": api_key})
        return self._decode(resp, StatusResponse)

    def delete_key(self, source: AISource) -> StatusResponse:
        return self._decode(self._raw_request("DELETE", f"/v1/keys/{source}"), StatusResponse)

    def list_tokens(self, *, include_revoked: bool = False) -> list[TokenInfo]:
        params: dict[str, object] | None = {"include_revoked": "true"} if include_revoked else None
        return self._decode(self._raw_request("GET", "/v1/tokens", params=params), list[TokenInfo])

    def create_token(
        self,
        *,
        name: str,
        scopes: list[TokenScope],
        allowed_chat_ids: list[int] | None = None,
        expires_in_days: int | None = None,
    ) -> CreatedToken:
        body: dict[str, object] = {"name": name, "scopes": scopes}
        if allowed_chat_ids is not None:
            body["allowed_chat_ids"] = allowed_chat_ids
        if expires_in_days is not None:
            body["expires_in_days"] = expires_in_days
        return self._decode(self._raw_request("POST", "/v1/tokens", json_body=body), CreatedToken)

    def revoke_token(self, token_id: int) -> StatusResponse:
        return self._decode(self._raw_request("DELETE", f"/v1/tokens/{token_id}"), StatusResponse)

    def link(self, code: str, *, confirm: bool) -> LinkResult:
        """Show the chat account behind a one-time code, or link it to this account when confirm is true."""
        resp = self._raw_request("POST", "/v1/link", json_body={"code": code, "confirm": confirm})
        return self._decode(resp, LinkResult)

    def list_links(self) -> list[Link]:
        return self._decode(self._raw_request("GET", "/v1/links"), list[Link])

    def remove_link(self, provider: str, workspace_id: str, account_id: str) -> StatusResponse:
        path = "/v1/links/" + "/".join(quote(part, safe="") for part in (provider, workspace_id, account_id))
        return self._decode(self._raw_request("DELETE", path), StatusResponse)

    def mcp_post(self, payload: bytes, *, protocol_version: str | None = None) -> tuple[int, bytes]:
        """Post one raw JSON-RPC payload to /mcp and return (status_code, raw_response_bytes)."""
        url = f"{self._base}/mcp"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if protocol_version:
            headers["MCP-Protocol-Version"] = protocol_version
        response = self._session.request(
            "POST",
            url,
            data=payload,
            headers=headers,
            timeout=self._timeout,
        )
        return response.status_code or 0, response.content or b""
