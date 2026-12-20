import asyncio
from collections.abc import Awaitable, Callable
import functools
import json
import random
from typing import Literal, Protocol, Type, overload

import msgspec
import niquests
from padwan_ai.errors import QuotaExceededError, TooManyRequestsError

from polarsen.logs import logs

__all__ = (
    "JsonResponseError",
    "QuotaExceededError",
    "TooManyRequestsError",
    "parse_json_response",
    "parse_thinking",
    "retry_async",
)


def parse_thinking(resp: str, key: str = "think") -> tuple[str, str | None]:
    """Strip a `<key>...</key>` thinking block from resp and return `(remaining, thinking)`."""
    if f"<{key}>" in resp and f"</{key}>" in resp:
        thinking = resp.split(f"<{key}>")[1].split(f"</{key}>")[0].strip()
        resp = resp.split(f"</{key}>")[1]
    else:
        thinking = None
    return resp, thinking


@overload
def parse_json_response(
    resp: str, *, thinking_key: None = None, model: None = None
) -> tuple[dict | list[dict], str | None]: ...


@overload
def parse_json_response[T](
    resp: str, *, thinking_key: str | None = None, model: type[T]
) -> tuple[T | list[T], str | None]: ...


class JsonResponseError(Exception):
    """Raised when an LLM JSON response cannot be parsed or validated."""

    def __init__(self, message: str, resp: str | None = None, result: object = None, thinking_text: str | None = None):
        super().__init__(message)
        self.message = message
        self.resp = resp
        self.result = result
        self.thinking_text = thinking_text


def parse_json_response[T](
    resp: str, *, thinking_key: str | None = None, model: type[T] | None = None
) -> tuple[list[T] | T | dict | list[dict], str | None]:
    """Parse an LLM JSON response and optionally coerce it into model with lax typing."""
    thinking_text: str | None = None

    if isinstance(resp, str):
        resp = resp.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    if thinking_key is not None:
        resp, thinking_text = parse_thinking(resp, key=thinking_key)
    try:
        result = json.loads(resp)
    except json.JSONDecodeError:
        raise JsonResponseError("Failed to parse JSON response", resp=resp, thinking_text=thinking_text)

    if model is not None:
        try:
            # LLM JSON occasionally stringifies ints or floats (e.g. "12", 13.0), so keep coercion lax here.
            result = (
                [msgspec.convert(x, model, strict=False) for x in result]
                if isinstance(result, list)
                else msgspec.convert(result, model, strict=False)
            )
        except msgspec.ValidationError:
            raise JsonResponseError(
                f"Failed to validate response with model {model}", result=result, thinking_text=thinking_text
            )

    return result, thinking_text


def check_http_response(resp: niquests.Response) -> dict:
    try:
        resp.raise_for_status()
    except niquests.HTTPError as e:
        logs.error(resp.json())
        raise e
    return resp.json()


class _RetryDecorator(Protocol):
    def __call__[**P, R](self, func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]: ...


class _RetryOptionalDecorator(Protocol):
    def __call__[**P, R](self, func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R | None]]: ...


@overload
def retry_async(
    max_attempts: int = 3,
    delay: float = 1.0,
    backoff_factor: float = 2.0,
    jitter: bool = True,
    exceptions: Type[Exception] | tuple[Type[Exception], ...] = (Exception,),
    on_retry: Callable[[Exception, int, float], None] | None = None,
    reraise_on_final_attempt: Literal[True] = True,
) -> _RetryDecorator: ...


@overload
def retry_async(
    max_attempts: int = 3,
    delay: float = 1.0,
    backoff_factor: float = 2.0,
    jitter: bool = True,
    exceptions: Type[Exception] | tuple[Type[Exception], ...] = (Exception,),
    on_retry: Callable[[Exception, int, float], None] | None = None,
    *,
    reraise_on_final_attempt: Literal[False],
) -> _RetryOptionalDecorator: ...


def retry_async(
    max_attempts: int = 3,
    delay: float = 1.0,
    backoff_factor: float = 2.0,
    jitter: bool = True,
    exceptions: Type[Exception] | tuple[Type[Exception], ...] = (Exception,),
    on_retry: Callable[[Exception, int, float], None] | None = None,
    reraise_on_final_attempt: bool = True,
) -> _RetryDecorator | _RetryOptionalDecorator:
    """Retry an async callable with exponential backoff and optional jitter."""
    if isinstance(exceptions, type):
        exceptions = (exceptions,)

    def decorator[**P, R](func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R | None]]:
        func_name = getattr(func, "__name__", repr(func))

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | None:
            last_exception = None
            current_delay = delay

            for attempt in range(1, max_attempts + 1):
                try:
                    return await func(*args, **kwargs)
                except exceptions as e:
                    last_exception = e

                    if attempt == max_attempts:
                        logs.error(
                            f"Function {func_name} failed after {max_attempts} attempts. "
                            f"Final error: {type(e).__name__}: {e}"
                        )
                        if reraise_on_final_attempt:
                            raise
                        return None

                    if isinstance(e, TooManyRequestsError):
                        actual_delay = e.retry_delay * (0.5 + random.random() if jitter else 1)
                        logs.debug(
                            f"Function {func_name} received TooManyRequestsError on attempt {attempt}/{max_attempts}. "
                            f"Retrying in {actual_delay:.2f} seconds..."
                        )
                        _backoff_factor = None
                    else:
                        actual_delay = current_delay * (0.5 + random.random() if jitter else 1)
                        logs.warning(
                            f"Function {func_name} failed on attempt {attempt}/{max_attempts}. "
                            f"Error: {type(e).__name__}: {e}. "
                            f"Retrying in {actual_delay:.2f} seconds..."
                        )
                        current_delay *= backoff_factor
                        _backoff_factor = backoff_factor

                    if on_retry is not None:
                        on_retry(e, attempt, actual_delay)

                    await asyncio.sleep(actual_delay)
                    if _backoff_factor is not None:
                        current_delay *= _backoff_factor
                except Exception as e:
                    logs.error(f"Function {func_name} failed with non-retryable exception: {type(e).__name__}: {e}")
                    raise

            if last_exception and reraise_on_final_attempt:
                raise last_exception
            return None

        return wrapper

    return decorator
