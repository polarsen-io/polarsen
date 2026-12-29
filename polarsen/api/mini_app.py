import base64
import datetime as dt
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl

import msgspec
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette import status

from polarsen import env
from polarsen.logs import logs
from .utils import APIException, ErrorCode
from .v1 import V1_TAG

__all__ = ("InitDataError", "InitDataUser", "mini_app_router", "verify_init_data")

# Telegram's production key, https://core.telegram.org/bots/webapps#validating-data-for-third-party-use
TELEGRAM_PUBLIC_KEY = Ed25519PublicKey.from_public_bytes(
    bytes.fromhex("e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d")
)
_MAX_AGE = dt.timedelta(minutes=10)
_CLOCK_SKEW = dt.timedelta(minutes=1)
_STATIC_DIR = Path(__file__).parent / "static"
_PAGE_HEADERS = {
    "Cache-Control": "no-cache",
    "Content-Security-Policy": "; ".join(
        (
            "default-src 'none'",
            "script-src 'self' https://telegram.org/js/telegram-web-app.js",
            "style-src 'self'",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            # Telegram Desktop on Linux shows the page in a frame of this origin
            "frame-ancestors https://web.telegram.org",
        )
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class InitDataError(Exception):
    """Sign-in data that Telegram did not sign for this bot, or signed too long ago."""


class InitDataUser(msgspec.Struct, frozen=True):
    id: int
    first_name: str
    language_code: str | None = None


def verify_init_data(init_data: str, *, bot_id: int, now: dt.datetime) -> InitDataUser:
    """Return who opened the Mini App, from the data Telegram signed for bot_id."""
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    signature = fields.pop("signature", "")
    fields.pop("hash", None)
    signed = "\n".join((f"{bot_id}:WebAppData", *(f"{name}={value}" for name, value in sorted(fields.items()))))
    try:
        TELEGRAM_PUBLIC_KEY.verify(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)), signed.encode())
    except (InvalidSignature, ValueError):
        raise InitDataError("bad signature") from None
    try:
        signed_at = dt.datetime.fromtimestamp(int(fields["auth_date"]), dt.UTC)
        user = msgspec.json.decode(fields["user"], type=InitDataUser)
    except (KeyError, ValueError, OverflowError, OSError, msgspec.DecodeError):
        raise InitDataError("missing or invalid field") from None
    if not -_CLOCK_SKEW <= now - signed_at <= _MAX_AGE:
        raise InitDataError("expired")
    return user


def _require_mini_app() -> int:
    """Return the bot's ID, or answer 404 while the Mini App is off."""
    if env.TELEGRAM_BOT_ID is None or not env.MINI_APP_USERS:
        raise APIException(status_code=status.HTTP_404_NOT_FOUND, reason="Not found", error_code=ErrorCode.not_found)
    return env.TELEGRAM_BOT_ID


class V1TelegramSessionRequest(BaseModel):
    init_data: str = Field(min_length=1, max_length=8192, description="Telegram.WebApp.initData, as received")


class V1TelegramSession(BaseModel):
    first_name: str = Field(description="First name of the Telegram account that opened the Mini App")


mini_app_router = APIRouter()


@mini_app_router.get("/app", include_in_schema=False, dependencies=[Depends(_require_mini_app)])
async def _page() -> FileResponse:
    return FileResponse(_STATIC_DIR / "index.html", headers=_PAGE_HEADERS)


@mini_app_router.get("/app/{name}", include_in_schema=False, dependencies=[Depends(_require_mini_app)])
async def _page_file(name: Literal["app.css", "app.js"]) -> FileResponse:
    return FileResponse(_STATIC_DIR / name, headers=_PAGE_HEADERS)


@mini_app_router.post("/v1/telegram/session", tags=[V1_TAG])
async def _v1_telegram_session(
    body: V1TelegramSessionRequest, bot_id: int = Depends(_require_mini_app)
) -> V1TelegramSession:
    """Tell the Mini App who opened it, if Telegram signed it and the account is allowed in."""
    try:
        user = verify_init_data(body.init_data, bot_id=bot_id, now=dt.datetime.now(dt.UTC))
    except InitDataError as e:
        logs.warning(f"Mini App sign-in refused: {e}")
        raise APIException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            reason="Open the Mini App again from the bot",
            error_code=ErrorCode.invalid_login,
        ) from None
    if user.id not in env.MINI_APP_USERS:
        logs.warning("Mini App sign-in refused: account not allowed")
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason="The Mini App is not open to this account",
            error_code=ErrorCode.forbidden,
        )
    return V1TelegramSession(first_name=user.first_name)
