import asyncio
import signal

from piou import CommandError, CommandGroup

from polarsen.env import get_internal_api_token
from polarsen.logs import logs
from polarsen.slack_bot.app import run_slack_app
from polarsen.slack_bot.env import get_slack_tokens
from polarsen.slack_bot.slack import SlackError

__all__ = ("slack_group",)

slack_group = CommandGroup("slack", help="Slack app commands")


@slack_group.command("start", help="Run the Slack app over Socket Mode")
async def run_slack_command():
    """Run the Slack app until SIGTERM or SIGINT."""
    try:
        get_internal_api_token()  # fail at startup, not on the first question
        app_token, bot_token = get_slack_tokens()
    except RuntimeError as exc:
        raise CommandError(f"Cannot start the Slack app: {exc}") from None
    shutdown_event = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(shutdown_event.set))
    try:
        await run_slack_app(app_token, bot_token, shutdown_event)
    except SlackError as exc:
        # Only the startup check of the bot token ends the app; lost connections are retried
        raise CommandError(f"Cannot start the Slack app: {exc.message}") from None
    logs.info("Slack app stopped gracefully.")
