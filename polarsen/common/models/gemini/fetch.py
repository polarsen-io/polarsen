from __future__ import annotations

from typing import TYPE_CHECKING

import niquests

if TYPE_CHECKING:
    from google.genai import types

from polarsen.env import GEMINI_API_KEY
from polarsen.logs import logs
from polarsen.db import UsageToken
from ..utils import TooManyRequestsError, retry_async
from http import HTTPStatus

__all__ = ("fetch_completion", "set_headers")


def set_headers(session: niquests.Session, api_key: str | None = None) -> None:
    _api_key = api_key or GEMINI_API_KEY
    if _api_key is None:
        raise ValueError("GEMINI_API_KEY is not set")
    session.headers["x-goog-api-key"] = _api_key


def _check_resp(resp: niquests.Response) -> dict:
    try:
        resp.raise_for_status()
    except niquests.exceptions.HTTPError as e:
        if resp.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            _retry_delay: int | None = None
            for _detail in resp.json()["error"]["details"]:
                if _detail["@type"] == "type.googleapis.com/google.rpc.RetryInfo":
                    _retry_delay = int(_detail["retryDelay"].replace("s", ""))
                    break
            if _retry_delay is None:
                raise ValueError("Too many requests but no retry info found") from e
            raise TooManyRequestsError(retry_delay=_retry_delay)
        raise e
    return resp.json()


@retry_async()
async def fetch_completion(
    session: niquests.AsyncSession,
    model: str,
    contents: list[types.Content],
    config: types.GenerateContentConfig,
) -> tuple[str, UsageToken, dict]:
    if config.candidate_count is None:
        config.candidate_count = 1
    if config.candidate_count > 1:
        logs.warning("Candidate count > 1 is not supported, using 1")
        config.candidate_count = 1

    _config = config.model_dump(exclude_none=True)
    _sys_instruction = _config.pop("system_instruction", None)
    payload = {"generation_config": _config, "contents": [x.model_dump(exclude_none=True) for x in contents]}
    if _sys_instruction is not None:
        payload["system_instruction"] = _sys_instruction

    response = await session.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        json=payload,
        # Prevent forwarding x-goog-api-key across cross-origin redirects
        allow_redirects=False,
    )
    data = _check_resp(response)
    candidate = data["candidates"][0]
    usage = data["usageMetadata"]
    token: UsageToken = {
        "total": usage["totalTokenCount"],
        "input": usage["promptTokenCount"],
        "output": usage["candidatesTokenCount"],
        "cached": usage.get("cachedContentTokenCount", 0),
    }
    content = candidate["content"]["parts"][0]["text"]
    return content, token, payload
