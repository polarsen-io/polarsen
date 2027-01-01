import asyncio
import contextlib
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus

import msgspec

from polarsen.logs import logs
from polarsen.slack_bot.data import ApiError, NotLinked, PolarsenApi, SlackUser
from polarsen.slack_bot.mrkdwn import SLACK_TEXT_LIMIT, escape, split_text, to_mrkdwn, unescape
from polarsen.slack_bot.slack import (
    Envelope,
    EventCallback,
    SlackClient,
    SlackError,
    SlackRateLimit,
    SlackSocket,
    SlashCommand,
)
from polarsen.telemetry import sentry

__all__ = ("SlackApp", "run_slack_app")

# Slack accepts 5 answers per slash command; a DM has no such cap but an answer should stay readable
_MAX_COMMAND_MESSAGES = 5
_MAX_DM_MESSAGES = 20
_MAX_LISTED = 50
_MAX_SEEN = 2048
_MAX_CONCURRENT = 16
# Handler tasks held at once, running or waiting for a slot
_MAX_TASKS = 64
_HANDLED_TYPES = ("events_api", "slash_commands")
# Under the container's stop_grace_period (130s)
_DRAIN_TIMEOUT = 120.0
_MAX_BACKOFF = 60.0
_TRUNCATED = "\n_(answer cut short)_"
# AI provider, Polarsen and Slack credentials; the lookbehind spares words such as "task-management"
_SECRET_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])sk-|xai-|gsk_|AIza|pls_)[\w-]{16,}|(?:xox[a-z]|xapp)-[\w-]{10,}"
    # After a letter, as in "task-", only what is as long as a real key
    r"|sk-(?:[A-Za-z0-9]{40,}|(?:proj|svcacct|ant)-[\w-]{40,})",
    re.ASCII,
)
_KEYS_HINT = "Add it from your terminal with `polarsen keys set <provider>`. Never paste an API key in Slack."

_HELP = "\n".join(
    (
        "*Polarsen* answers questions about the chats you imported. Only you see the answers.",
        "• Send me a direct message: I answer in a thread under it; each question is answered on its own",
        "• `/polarsen ask <question>`: ask the current chat from anywhere",
        "• `/polarsen chats`: list your chats; `/polarsen chats <id>` chooses the current one",
        "• `/polarsen model`: show the models you can use; `/polarsen model <name>` chooses one",
        "• `/polarsen unlink`: disconnect this Slack account from your Polarsen account",
        "• `/polarsen help`: this message",
        "AI keys are never entered here: use `polarsen keys set <provider>` in your terminal.",
    )
)

type Reply = Callable[[str], Awaitable[None]]


async def _wait_or_stop(shutdown_event: asyncio.Event, delay: float) -> bool:
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
        return True
    except TimeoutError:
        return False


def _api_error_text(exc: ApiError) -> str:
    """Explain a refused request to the user without repeating what they asked."""
    if exc.missing == "chat":
        return "Choose which chat to ask first: `/polarsen chats`."
    if exc.missing == "model":
        return "Choose a model first: `/polarsen model`."
    if exc.error_code in ("missing_api_key", "rejected_api_key"):
        return f"{escape(exc.reason)}. {_KEYS_HINT}"
    if exc.status_code == HTTPStatus.TOO_MANY_REQUESTS:
        wait = f" in {escape(exc.retry_after)} seconds" if exc.retry_after else " in a moment"
        return f"You are asking too fast. Try again{wait}."
    if exc.status_code == HTTPStatus.NOT_FOUND:
        return "That chat was not found in your account. See `/polarsen chats`."
    if exc.status_code == HTTPStatus.UNPROCESSABLE_CONTENT:
        return (
            "That could not be used. A question is at most 4,000 characters; a model must come from `/polarsen model`."
        )
    return "Something went wrong on the Polarsen side. Try again later."


@dataclass
class SlackApp:
    """Answers Polarsen questions from Slack over Socket Mode, privately to whoever asked."""

    client: SlackClient
    api: PolarsenApi = field(default_factory=PolarsenApi)
    team_id: str | None = None
    team_name: str | None = None
    bot_user_id: str | None = None
    _seen: OrderedDict[str, None] = field(default_factory=OrderedDict, init=False, repr=False)
    _tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict, init=False, repr=False)
    _slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_MAX_CONCURRENT), init=False)

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Keep a Socket Mode connection open until shutdown_event is set, reconnecting when it drops."""
        auth = await self.client.auth_test()
        self.team_id, self.team_name, self.bot_user_id = auth.team_id, auth.team, auth.user_id
        logs.info(f"Slack app connected to workspace {auth.team_id}")
        backoff = 1.0
        while not shutdown_event.is_set():
            delay = backoff
            try:
                # Opening can wait up to 30 s for Slack's rate limit, which would eat into the time left to answer
                socket = await self._open_socket(shutdown_event)
            except SlackRateLimit as exc:
                delay = float(exc.retry_after)
                logs.warning(f"Slack rate-limited the connection; retrying in {delay:.0f}s")
            except SlackError as exc:
                logs.error(f"{exc.message}; retrying in {delay:.0f}s")
                backoff = min(backoff * 2.0, _MAX_BACKOFF)
            else:
                if socket is None:
                    break
                if await self._serve(socket, shutdown_event):
                    backoff = delay = 1.0
                else:
                    backoff = min(backoff * 2.0, _MAX_BACKOFF)
            if await _wait_or_stop(shutdown_event, delay):
                break
        await self.drain()

    async def _open_socket(self, shutdown_event: asyncio.Event) -> SlackSocket | None:
        """Return a new connection, or None when shutdown_event is set first."""
        opening, stop = asyncio.create_task(self.client.open_socket()), asyncio.create_task(shutdown_event.wait())
        socket: SlackSocket | None = None
        try:
            await asyncio.wait({opening, stop}, return_when=asyncio.FIRST_COMPLETED)
            if opening.done():
                socket = opening.result()
            return socket
        finally:
            stop.cancel()
            if socket is None:
                opening.cancel()
                # Cancelled just as the connection opened: nobody else will close it
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await (await opening).close()

    async def drain(self) -> None:
        """Wait for the answers still being prepared, dropping those that miss the deadline."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(self._tasks.values(), timeout=_DRAIN_TIMEOUT)
        if not pending:
            return
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        logs.warning(f"Dropped {len(pending)} unfinished Slack answers")

    async def _serve(self, socket: SlackSocket, shutdown_event: asyncio.Event) -> bool:
        """Read one connection until it ends; return whether it was a working one."""
        greeted = False
        stop = asyncio.create_task(shutdown_event.wait())
        try:
            while True:
                read = asyncio.create_task(socket.receive())
                await asyncio.wait({read, stop}, return_when=asyncio.FIRST_COMPLETED)
                if stop.done():
                    # Even with a message at hand: left unacknowledged, it is delivered again after the restart
                    read.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await read
                    return True
                try:
                    envelope = read.result()
                    if envelope is None:
                        logs.info("Slack closed the connection; reconnecting")
                        return greeted
                    if envelope.type in _HANDLED_TYPES and len(self._tasks) >= _MAX_TASKS:
                        # Left unacknowledged so Slack delivers it again later
                        logs.warning(f"Too many pending requests; deferring a Slack {envelope.type} envelope")
                        continue
                    if envelope.envelope_id:
                        # Acknowledge before any work: Slack redelivers what is not acknowledged quickly
                        await socket.ack(envelope.envelope_id)
                except TimeoutError:
                    try:
                        await socket.ping()
                    except SlackError as exc:
                        logs.warning(f"{exc.message}; reconnecting")
                        return greeted
                    continue
                except SlackError as exc:
                    logs.warning(f"{exc.message}; reconnecting")
                    return greeted
                if envelope.type == "hello":
                    greeted = True
                elif envelope.type == "disconnect":
                    logs.info(f"Slack asked to reconnect ({envelope.reason})")
                    return greeted and envelope.reason != "link_disabled"
                else:
                    self._dispatch(envelope)
        finally:
            stop.cancel()
            await socket.close()

    def _dispatch(self, envelope: Envelope) -> None:
        """Start handling an acknowledged envelope, once per event or command however often Slack delivers it."""
        try:
            if envelope.type == "events_api":
                callback = msgspec.json.decode(envelope.payload, type=EventCallback)
                key, handler = callback.event_id, self._on_event(callback)
            elif envelope.type == "slash_commands":
                command = msgspec.json.decode(envelope.payload, type=SlashCommand)
                key, handler = command.trigger_id, self._on_command(command)
            else:
                return
        except msgspec.DecodeError:
            logs.warning(f"Ignoring unreadable Slack {envelope.type} payload")
            return
        key = key or envelope.envelope_id
        if key is None or key in self._seen or key in self._tasks:
            handler.close()
            return
        task = self._tasks[key] = asyncio.create_task(self._guard(handler))
        task.add_done_callback(lambda _: self._finished(key))

    def _finished(self, key: str) -> None:
        """Remember a request from its end, so that later ones do not push it out while it runs."""
        self._tasks.pop(key, None)
        self._seen[key] = None
        if len(self._seen) > _MAX_SEEN:
            self._seen.popitem(last=False)

    async def _guard(self, handler: Coroutine[object, object, None]) -> None:
        try:
            async with self._slots:
                try:
                    await handler
                except Exception as exc:
                    # Only the error type: a message could quote Slack or API content
                    if sentry.capture_exception is not None:
                        sentry.capture_exception(exc)
                    logs.error(f"Slack handler failed ({type(exc).__name__})")
        finally:
            # A task cancelled while waiting for a slot never started its handler
            handler.close()

    def _dm_reply(self, channel: str, thread_ts: str | None) -> Reply:
        """Answer in the thread of the question, as the Telegram bot answers in its topic."""
        post = partial(self.client.post_message, channel, thread_ts=thread_ts)
        return partial(self._send, post, _MAX_DM_MESSAGES)

    def _command_reply(self, response_url: str) -> Reply:
        return partial(self._send, partial(self.client.respond, response_url), _MAX_COMMAND_MESSAGES)

    @staticmethod
    async def _send(send: Reply, max_messages: int, text: str) -> None:
        """Send text as one or more messages, cutting it short past max_messages."""
        chunks = split_text(text, SLACK_TEXT_LIMIT - len(_TRUNCATED))
        if len(chunks) > max_messages:
            chunks = chunks[:max_messages]
            chunks[-1] += _TRUNCATED
        for chunk in chunks:
            await send(chunk)

    async def _on_event(self, callback: EventCallback) -> None:
        event = callback.event
        if event is None or event.type != "message" or event.channel_type != "im":
            return
        # Edits, deletions, joins and anything posted by a bot or an app, this one included
        if (
            event.subtype not in (None, "file_share", "thread_broadcast")
            or event.bot_id
            or event.app_id
            or event.user in (None, self.bot_user_id, "USLACKBOT")
        ):
            return
        if not callback.team_id or not event.channel or not event.user or not event.reply_thread_ts:
            return
        question = unescape(event.text or "").strip()
        if not question:
            return
        user = SlackUser(callback.team_id, event.user, self._team_name(callback.team_id))
        reply = self._dm_reply(event.channel, event.reply_thread_ts)
        await self._answer(user, reply, partial(self._ask, user, question))

    async def _on_command(self, command: SlashCommand) -> None:
        user = SlackUser(
            command.team_id,
            command.user_id,
            self._team_name(command.team_id) or command.team_domain,
            command.user_name,
        )
        reply = self._command_reply(command.response_url)
        name, _, argument = command.text.strip().partition(" ")
        argument = argument.strip()
        action: Callable[[], Awaitable[str]]
        match name.lower():
            case "ask" if argument:
                action = partial(self._ask, user, argument)
            case "ask":
                await reply("Usage: `/polarsen ask <question>`")
                return
            case "chats":
                action = partial(self._chats, user, argument)
            case "model":
                action = partial(self._model, user, argument)
            case "unlink":
                action = partial(self._unlink, user)
            case _:
                await reply(_HELP)
                return
        await self._answer(user, reply, action)

    def _team_name(self, team_id: str) -> str | None:
        return self.team_name if team_id == self.team_id else None

    async def _answer(self, user: SlackUser, reply: Reply, action: Callable[[], Awaitable[str]]) -> None:
        """Run an action for a linked user and send its text; an unlinked user gets a link code instead."""
        try:
            text = await action()
        except NotLinked:
            text = await self._link_instructions(user)
        except ApiError as exc:
            if exc.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
                logs.error(f"Internal API returned HTTP {exc.status_code}")
            text = _api_error_text(exc)
        await reply(text)

    async def _link_instructions(self, user: SlackUser) -> str:
        try:
            link = await self.api.create_link_code(user)
        except ApiError as exc:
            if exc.status_code == HTTPStatus.CONFLICT:
                return "Your Slack account has just been linked. Try again."
            logs.error(f"Internal API returned HTTP {exc.status_code} for a link code")
            return "Something went wrong on the Polarsen side. Try again later."
        team_id = escape(user.team_id)
        workspace = f"*{escape(user.team_name)}* (`{team_id}`)" if user.team_name else f"`{team_id}`"
        return "\n".join(
            (
                "This Slack account is not linked to a Polarsen account yet.",
                "1. In a terminal where the Polarsen CLI is logged in, run:",
                f"`polarsen link {escape(link.code)}`",
                f"2. Check that it names workspace {workspace} and user `{escape(user.user_id)}`, then confirm.",
                f"The code works once and expires in {link.expires_in_minutes} minutes."
                " Only run this command for a code you asked for yourself: whoever holds the linked Slack account"
                " can ask about all your chats.",
            )
        )

    async def _ask(self, user: SlackUser, question: str) -> str:
        if _SECRET_RE.search(question):
            return (
                "That looks like an API key or token, so the message was not used."
                f" Revoke it, since it was typed here. {_KEYS_HINT}"
            )
        return to_mrkdwn(await self.api.ask(user, question)) or "_(empty answer)_"

    async def _chats(self, user: SlackUser, argument: str) -> str:
        if argument:
            if not argument.isascii() or not argument.isdigit() or len(argument) > 18 or int(argument) < 1:
                return "Usage: `/polarsen chats <id>`, with an id from `/polarsen chats`."
            await self.api.select_chat(user, int(argument))
            return f"Questions now go to chat `{int(argument)}`."
        listing = await self.api.list_chats(user)
        if not listing.chats:
            return "You have no chat yet. Import one with `polarsen upload` in your terminal."
        lines = ["*Your chats* (choose one with `/polarsen chats <id>`)"]
        for chat in listing.chats[:_MAX_LISTED]:
            current = " ← current" if chat.id == listing.selected_chat_id else ""
            lines.append(f"• `{chat.id}` {escape(chat.name) or '(no name)'}, {chat.message_count} messages{current}")
        if len(listing.chats) > _MAX_LISTED:
            lines.append(f"… and {len(listing.chats) - _MAX_LISTED} more: see `polarsen chats list`.")
        return "\n".join(lines)

    async def _model(self, user: SlackUser, argument: str) -> str:
        if argument:
            await self.api.select_model(user, argument)
            return f"Questions are now answered by `{escape(argument)}`."
        listing = await self.api.list_models(user)
        current = f"`{escape(listing.selected_model)}`" if listing.selected_model else "none"
        if not listing.models:
            return f"Current model: {current}.\nNo AI key is stored for your account. {_KEYS_HINT}"
        names = ", ".join(f"`{escape(model.name)}`" for model in listing.models[:_MAX_LISTED])
        more = " … see `polarsen models` for the rest." if len(listing.models) > _MAX_LISTED else ""
        return f"Current model: {current}.\nChoose with `/polarsen model <name>`: {names}{more}"

    async def _unlink(self, user: SlackUser) -> str:
        await self.api.unlink(user)
        return "This Slack account is no longer linked to your Polarsen account."


async def run_slack_app(app_token: str, bot_token: str, shutdown_event: asyncio.Event) -> None:
    """Run the Slack app until shutdown_event is set."""
    async with SlackClient(app_token, bot_token) as client:
        await SlackApp(client).run(shutdown_event)
