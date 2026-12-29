import base64
import datetime as dt
from http import HTTPStatus
from urllib.parse import urlencode

import msgspec
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polarsen import env
from polarsen.api import mini_app

BOT_ID = 123456
ALLOWED_USER = 42
_KEY = Ed25519PrivateKey.generate()


@pytest.fixture
def mini_app_on(monkeypatch):
    monkeypatch.setattr(mini_app, "TELEGRAM_PUBLIC_KEY", _KEY.public_key())
    monkeypatch.setattr(env, "TELEGRAM_BOT_ID", BOT_ID)
    monkeypatch.setattr(env, "MINI_APP_USERS", frozenset({ALLOWED_USER}))


def _init_data(
    *,
    bot_id: int = BOT_ID,
    user_id: int = ALLOWED_USER,
    age: dt.timedelta = dt.timedelta(),
    auth_date: int | None = None,
) -> str:
    """Sign what Telegram would send for user_id."""
    user = {"id": user_id, "first_name": "Zoé & Co", "language_code": "fr", "allows_write_to_pm": True}
    fields = {
        "auth_date": str(auth_date or int((dt.datetime.now(dt.UTC) - age).timestamp())),
        "query_id": "AAE",
        "user": msgspec.json.encode(user).decode(),
    }
    signed = f"{bot_id}:WebAppData\n" + "\n".join(f"{name}={fields[name]}" for name in sorted(fields))
    signature = base64.urlsafe_b64encode(_KEY.sign(signed.encode())).decode().rstrip("=")
    return urlencode(fields | {"hash": "0" * 64, "signature": signature})


@pytest.mark.parametrize(
    "init_data,expected",
    [
        pytest.param(_init_data(), HTTPStatus.OK, id="signed-by-telegram"),
        pytest.param(_init_data().replace("AAE", "AAF"), HTTPStatus.UNAUTHORIZED, id="altered"),
        pytest.param(
            _init_data() + "&user=%7B%22id%22%3A42%7D", HTTPStatus.UNAUTHORIZED, id="user-added-after-signing"
        ),
        pytest.param(_init_data().partition("&signature=")[0], HTTPStatus.UNAUTHORIZED, id="no-signature"),
        pytest.param(_init_data(bot_id=BOT_ID + 1), HTTPStatus.UNAUTHORIZED, id="for-another-bot"),
        pytest.param(_init_data(age=dt.timedelta(minutes=11)), HTTPStatus.UNAUTHORIZED, id="too-old"),
        pytest.param(_init_data(age=dt.timedelta(minutes=-5)), HTTPStatus.UNAUTHORIZED, id="from-the-future"),
        pytest.param(_init_data(auth_date=10**18), HTTPStatus.UNAUTHORIZED, id="impossible-date"),
        pytest.param(_init_data(user_id=ALLOWED_USER + 1), HTTPStatus.FORBIDDEN, id="account-not-allowed"),
    ],
)
def test_telegram_session(mini_app_on, anon_client, init_data: str, expected: HTTPStatus):
    resp = anon_client.post("/v1/telegram/session", json={"init_data": init_data})
    assert resp.status_code == expected
    if expected == HTTPStatus.OK:
        assert resp.json() == {"first_name": "Zoé & Co"}


@pytest.mark.parametrize("path", ["/app", "/app/app.js", "/app/app.css"])
def test_page_is_served_with_its_policy(mini_app_on, anon_client, path: str):
    resp = anon_client.get(path)
    assert resp.status_code == HTTPStatus.OK
    policy = resp.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe" not in policy
    assert "frame-ancestors https://web.telegram.org" in policy


@pytest.mark.parametrize(
    "setting,value",
    [
        pytest.param("MINI_APP_USERS", frozenset(), id="no-account-allowed"),
        pytest.param("TELEGRAM_BOT_ID", None, id="no-bot"),
    ],
)
def test_mini_app_off(mini_app_on, anon_client, monkeypatch, setting: str, value):
    monkeypatch.setattr(env, setting, value)
    assert anon_client.get("/app").status_code == HTTPStatus.NOT_FOUND
    resp = anon_client.post("/v1/telegram/session", json={"init_data": _init_data()})
    assert resp.status_code == HTTPStatus.NOT_FOUND
