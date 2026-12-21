import functools
from collections.abc import Callable, Coroutine

from polarsen.logs import logs
from polarsen.telemetry.sentry import capture_exception
from .intl import i18n
from .telegram import TelegramClient, TelegramRateLimit, TgUpdate

__all__ = ("handle_errors",)

type HandlerFn = Callable[[TelegramClient, TgUpdate], Coroutine[object, object, None]]


def handle_errors(func: HandlerFn) -> HandlerFn:
    """Catch handler exceptions, report them, and notify the Telegram chat."""

    @functools.wraps(func)
    async def wrapper(client: TelegramClient, update: TgUpdate) -> None:
        try:
            await func(client, update)
        except Exception as e:
            if capture_exception is not None:
                capture_exception(e)
            else:
                name = getattr(func, "__name__", repr(func))
                logs.exception(f"Unhandled error in {name}", exc_info=e)

            if isinstance(e, TelegramRateLimit):
                logs.warning(f"Skipping error reply after Telegram 429 (retry_after={e.retry_after}s)")
                return

            chat_id = update.reply_chat_id
            if chat_id is None:
                logs.warning("No chat to reply to")
                return

            lang = (update.effective_user.language_code if update.effective_user else None) or "en"
            try:
                await client.send_message(
                    chat_id,
                    i18n.get(lang, "error_occurred"),
                    message_thread_id=update.reply_thread_id,
                )
            except Exception as reply_err:
                logs.warning(f"Failed to send error message: {reply_err}")

    return wrapper
