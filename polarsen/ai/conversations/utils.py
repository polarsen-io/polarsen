import asyncio
from collections.abc import Awaitable, Callable
import functools
import random
from typing import Literal, Protocol, Type, overload

from polarsen.logs import logs

__all__ = ("retry_async",)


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
    """
    Async retry decorator with exponential backoff and jitter.

    Args:
        max_attempts: Maximum number of retry attempts
        delay: Initial delay between retries in seconds
        backoff_factor: Multiplier for delay after each failed attempt
        jitter: Add random jitter to delay to avoid thundering herd
        exceptions: Exception types to retry on (tuple or single exception)
        on_retry: Optional callback function called on each retry
        reraise_on_final_attempt: Whether to reraise the exception on final failure
    """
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

                    # Calculate delay with optional jitter
                    actual_delay = current_delay
                    if jitter:
                        actual_delay *= 0.5 + random.random()  # Random between 0.5x and 1.5x

                    logs.warning(
                        f"Function {func_name} failed on attempt {attempt}/{max_attempts}. "
                        f"Error: {type(e).__name__}: {e}. "
                        f"Retrying in {actual_delay:.2f} seconds..."
                    )

                    # Call retry callback if provided
                    if on_retry is not None:
                        on_retry(e, attempt, actual_delay)

                    await asyncio.sleep(actual_delay)
                    current_delay *= backoff_factor
                except Exception as e:
                    # Non-retryable exception
                    logs.error(f"Function {func_name} failed with non-retryable exception: {type(e).__name__}: {e}")
                    raise

            # This should never be reached, but just in case
            if last_exception and reraise_on_final_attempt:
                raise last_exception
            return None

        return wrapper

    return decorator
