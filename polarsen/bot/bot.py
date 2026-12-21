import asyncio
import textwrap
from enum import Enum
from typing import TypeGuard

from niquests import AsyncSession

from polarsen.logs import logs
from .data import User, UserState, ask_question, give_feedback, upload_chat
from .env import API_URI, api_headers
from .html import escape_html, sanitize_html
from .intl import TranslateFn
from .models import Chat, ChatUpload, EmbeddingResult
from .telegram import (
    ReplyMarkup,
    TelegramBadRequest,
    TelegramClient,
    TgMessage,
    TgUpdate,
    inline_keyboard,
    reply_keyboard,
)
from .utils import HandlerFn, handle_errors


@handle_errors
async def start_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /start command."""
    if not update.message or not update.effective_user:
        return
    user = User(
        update.effective_user.id,
        first_name=update.effective_user.first_name,
        last_name=update.effective_user.last_name,
        lang_code=update.effective_user.language_code or "en",
    )
    logs.info(f"New user: {update.effective_user.first_name} {update.effective_user.last_name}")
    await user.save()

    markup = reply_keyboard(
        [
            [user.t("list_chats_btn"), user.t("select_chats_btn")],
            [user.t("ask_question_btn")],
            [user.t("select_ai_btn")],
        ]
    )
    await client.send_message(update.message.chat.id, user.t("start_message"), reply_markup=markup)


@handle_errors
async def handle_message(client: TelegramClient, update: TgUpdate) -> None:
    """Handle incoming text messages from the user."""
    if not update.effective_user:
        return

    user = await User.load_user(update.effective_user)

    if not update.message:
        logs.warning("Received an update without a message, ignoring.")
        return

    chat_id = update.message.chat.id
    msg = update.message.text

    if user.state == UserState.AWAITING_API_KEY:
        if not msg:
            await client.send_message(chat_id, user.t("api_key_empty_error"))
            return
        logs.debug(f"User {user.id} is setting API key for {user.selected_model_source} ")
        user.api_keys[user.selected_model_source] = msg
        user.state = UserState.NORMAL
        await client.send_message(chat_id, user.t("api_key_saved").format(source=user.selected_model_source.title()))
        return
    elif msg == user.t("list_chats_btn"):
        if not user.chats and not user.uploads:
            await client.send_message(chat_id, user.t("no_chats"))
            return
        html = fmt_chats(chats=user.chats, uploads=user.uploads, t=user.t)
        if html is None:
            return
        await client.send_message(chat_id, html, parse_mode="HTML")
    elif msg == user.t("select_chats_btn"):
        resp, keyboard = await _select_chat(user)
        await client.send_message(chat_id, resp, reply_markup=keyboard)
    elif msg == user.t("select_ai_btn"):
        resp, keyboard = await _select_ai(user)
        await client.send_message(chat_id, resp, reply_markup=keyboard)
    elif msg == user.t("ask_question_btn"):
        if user.selected_chat_id is None:
            await client.send_message(chat_id, user.t("no_chat_selected"))
        else:
            await client.send_message(chat_id, user.t("ask_question_prompt").format(chat=user.selected_chat_name))
    elif msg is not None:
        if user.selected_chat_id is None:
            await client.send_message(chat_id, user.t("no_chat_selected"))
            return
        if user.selected_model is None:
            await client.send_message(chat_id, user.t("no_model_selected"))
            return
        if user.selected_model_api_key is None:
            resp, markup = _ask_api_key(user)
            await client.send_message(chat_id, resp, reply_markup=markup)
            return

        if user.id is None:
            raise ValueError("User ID is not set. Please load the user from the database.")
        logs.debug(f"User {user.id} is asking question {msg}")
        resp = await ask_question(
            chat_id=user.selected_chat_id,
            model=user.selected_model,
            api_key=user.selected_model_api_key,
            question=msg,
            user_id=user.id,
        )
        response = resp["response"]
        question_id = resp["question_id"]
        user.set_last_question(question_id=question_id, results=resp["results"], response=response)
        feedback_prefix = f"{CallbackPrefix.feedback.value}{question_id}"
        markup = inline_keyboard(
            [
                [(user.t("show_question_context_btn"), CallbackPrefix.show_context.value)],
                [
                    (user.t("feedback_ok_btn"), f"{feedback_prefix}-ok"),
                    (user.t("feedback_ko_btn"), f"{feedback_prefix}-ko"),
                ],
                [(user.t("feedback_do_not_know_btn"), f"{feedback_prefix}-do_not_know")],
            ]
        )

        await client.send_message(chat_id, sanitize_html(response), parse_mode="HTML", reply_markup=markup)
    else:
        await client.send_message(chat_id, user.t("unknown_command"))


@handle_errors
async def handle_file_upload(client: TelegramClient, update: TgUpdate) -> None:
    """Handle JSON chat export uploads."""
    if not update.effective_user or not update.message:
        return

    chat_id = update.message.chat.id
    user = await User.load_user(update.effective_user)
    if user.state == UserState.AWAITING_CHAT_UPLOAD:
        if user.id is None:
            raise ValueError("User ID is not set. Please load the user from the database.")
        document = update.message.document
        if not document:
            await client.send_message(chat_id, user.t("upload_chat_error"))
            return
        logs.info(f"User {user.id} is uploading chat {document.file_name}")
        if document.file_name is None:
            raise ValueError("Document file name is None")
        if document.mime_type is None:
            raise ValueError("Document mime type is None")

        try:
            file = await client.get_file(document.file_id)
        except TelegramBadRequest as e:
            logs.debug(f"Failed to get file for document {document.file_name}: {e}")
            await client.send_message(
                chat_id,
                user.t("upload_chat_error") + user.t("error_detail").format(detail=e.message),
            )
            return
        if not file.file_path:
            await client.send_message(chat_id, user.t("upload_chat_error"))
            return
        url = client.file_url(file.file_path)
        await upload_chat(url, filename=document.file_name, mime_type=document.mime_type, user_id=user.id)

        user.state = UserState.NORMAL
        await client.send_message(chat_id, user.t("chat_uploaded").format(chat_name=document.file_name))


@handle_errors
async def stop_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /stop command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await client.send_message(update.message.chat.id, user.t("stop_message"))


@handle_errors
async def help_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /help command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await client.send_message(update.message.chat.id, user.t("help_message"))


@handle_errors
async def select_chat_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /select_chats command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    resp, keyboard = await _select_chat(user)
    await client.send_message(update.message.chat.id, resp, reply_markup=keyboard)


@handle_errors
async def list_chats_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /list_chats command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    msg = fmt_chats(chats=user.chats, uploads=user.uploads, t=user.t)
    if msg is None:
        return
    await client.send_message(update.message.chat.id, msg, parse_mode="HTML")


@handle_errors
async def select_ai_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /select_ai command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    resp, keyboard = await _select_ai(user)
    await client.send_message(update.message.chat.id, resp, reply_markup=keyboard)


@handle_errors
async def upload_chat_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /add_chat command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    user.state = UserState.AWAITING_CHAT_UPLOAD
    await user.save()
    markup = inline_keyboard([[(user.t("cancel_btn"), CallbackPrefix.cancel.value)]])
    await client.send_message(update.message.chat.id, user.t("upload_chat"), reply_markup=markup)


@handle_errors
async def handle_callback_queries(client: TelegramClient, update: TgUpdate) -> None:
    """Parse the callback query and update the message or user state."""
    query = update.callback_query
    if not query or query.data is None or not update.effective_user:
        return
    user = await User.load_user(update.effective_user)

    await client.answer_callback_query(query.id)

    if query.data == CallbackPrefix.cancel.value:
        user.state = UserState.NORMAL
        if _is_accessible_message(query.message):
            await client.edit_message_text(query.message.chat.id, query.message.message_id, user.t("action_cancelled"))
        return
    elif query.data == CallbackPrefix.show_context.value:
        if _is_accessible_message(query.message) and user.last_question is not None:
            await client.send_message(
                query.message.chat.id, _fmt_summaries(user.last_question["results"]), parse_mode="HTML"
            )
        else:
            logs.warning("Query message is not accessible or last question is None, cannot show context.")
    elif query.data.startswith(CallbackPrefix.feedback.value):
        raw_feedback = query.data.removeprefix(CallbackPrefix.feedback.value)
        question_id, feedback = raw_feedback.split("-", 1)
        await give_feedback(
            question_id=int(question_id),
            feedback=feedback,
        )
        if _is_accessible_message(query.message):
            await client.edit_message_reply_markup(query.message.chat.id, query.message.message_id, None)
            await client.send_message(query.message.chat.id, user.t("feedback_received"))
        else:
            logs.warning("Query message is not accessible, cannot update feedback message.")
    elif query.data.startswith(CallbackPrefix.model.value):
        model_name = query.data.removeprefix(CallbackPrefix.model.value)
        user.selected_model = model_name
        if _is_accessible_message(query.message):
            await client.edit_message_text(
                query.message.chat.id,
                query.message.message_id,
                user.t("selected_model").format(model=model_name),
            )
        await user.save()
        if not user.selected_model_api_key:
            resp, markup = _ask_api_key(user)
            if query.message is None:
                raise ValueError("Query message is None, cannot reply.")
            if _is_accessible_message(query.message):
                await client.send_message(query.message.chat.id, resp, reply_markup=markup)
            else:
                logs.warning("Query message is not accessible, cannot reply with API key request.")
    elif query.data.startswith(CallbackPrefix.chat.value):
        selected_chat_id = int(query.data.removeprefix(CallbackPrefix.chat.value))
        user.selected_chat_id = selected_chat_id
        if _is_accessible_message(query.message):
            await client.edit_message_text(
                query.message.chat.id,
                query.message.message_id,
                user.t("selected_chat").format(chat=user.selected_chat_name),
            )
        await user.save()


# Utils


def _is_accessible_message(message: TgMessage | None) -> TypeGuard[TgMessage]:
    return message is not None and message.is_accessible


def fmt_chats(chats: list[Chat], uploads: list[ChatUpload], t: TranslateFn) -> str | None:
    html = ""
    for chat in chats:
        html += textwrap.dedent(
            """
        - {id} <i>{name}</i> ({last_message}: {cutoff_date})
        """.format(
                id=chat["id"],
                name=escape_html(chat["name"]),
                last_message=t("last_message"),
                cutoff_date=escape_html(chat["cutoff_date"]),
            )
        )
    msg, upload_msg = None, None
    if html:
        msg = t("list_chats_resp").format(chats=html)

    html = ""
    for upload in uploads:
        if upload["processed_at"] is not None:
            continue
        html += textwrap.dedent(
            """
        - {file_id} <i>{filename}</i> ({chat_type}, {created_at})
        """.format(
                created_at=escape_html(upload["created_at"].split("T")[0]),
                chat_type=escape_html(upload["chat_type"]),
                file_id=escape_html(upload["file_id"]),
                filename=escape_html(upload["filename"]),
            )
        )
    if html:
        upload_msg = t("list_uploads_resp").format(uploads=html)

    _final_msg = ""
    if msg:
        _final_msg += msg
    if upload_msg:
        if _final_msg:
            _final_msg += "\n\n"
        _final_msg += upload_msg
    return _final_msg if _final_msg else None


def _fmt_summaries(summaries: list[EmbeddingResult]) -> str:
    if not summaries:
        return ""
    return "\n\n" + textwrap.dedent("""
    <b>Context results:</b>
    {}
    """).format(
        "\n".join(
            [
                "\n\n <b>{title}</b> ({day})\n{summary}".format(
                    title=escape_html(s["title"]),
                    day=escape_html(s["day"]),
                    summary=escape_html(s["summary"]),
                )
                for s in summaries
            ]
        )
    )


class CallbackPrefix(Enum):
    model = "select-model-"
    chat = "select-"
    feedback = "feedback-"
    cancel = "cancel"
    show_context = "showcontext"


async def _select_chat(user: User) -> tuple[str, ReplyMarkup]:
    rows = [[(chat["name"], CallbackPrefix.chat.value + str(chat["id"]))] for chat in user.chats]
    return user.t("select_chats_btn"), inline_keyboard(rows)


async def _select_ai(user: User) -> tuple[str, ReplyMarkup]:
    async with AsyncSession() as session:
        resp = await session.get(f"{API_URI}/models", headers=api_headers())
        resp.raise_for_status()
    models = resp.json()

    rows: list[list[tuple[str, str]]] = []
    for model in models:
        _name = model["name"]
        if _name == user.selected_model:
            _name = f"✅ {_name}"
        if model["source"] in user.api_keys:
            _name += " 🔑"
        rows.append([(_name, CallbackPrefix.model.value + model["name"])])

    return user.t("select_ai_btn"), inline_keyboard(rows)


def _ask_api_key(user: User) -> tuple[str, ReplyMarkup]:
    user.state = UserState.AWAITING_API_KEY
    markup = inline_keyboard([[(user.t("cancel_btn"), CallbackPrefix.cancel.value)]])
    return user.t("enter_api_key").format(source=user.selected_model_source.title()), markup


_COMMANDS = {
    "start": "Start the bot",
    "help": "Show help message",
    "stop": "Stop the bot",
    "select_chats": "Select a chat",
    "list_chats": "List all chats",
    "select_ai": "Select an AI model",
    "add_chat": "Add a new chat",
}

_COMMAND_HANDLERS: dict[str, HandlerFn] = {
    "start": start_handler,
    "help": help_handler,
    "stop": stop_handler,
    "select_chats": select_chat_handler,
    "list_chats": list_chats_handler,
    "select_ai": select_ai_handler,
    "add_chat": upload_chat_handler,
}


def _parse_command(text: str) -> str | None:
    """Return the normalized slash command name, or None for non-command text."""
    if not text.startswith("/"):
        return None
    head = text.split(maxsplit=1)[0][1:]
    cmd = head.split("@", 1)[0].lower()
    return cmd or None


async def _dispatch(client: TelegramClient, update: TgUpdate) -> None:
    """Route a Telegram update to its matching command, callback, document, or message handler."""
    if update.callback_query is not None:
        await handle_callback_queries(client, update)
        return
    msg = update.message
    if msg is None:
        return
    if msg.document is not None and msg.document.mime_type == "application/json":
        await handle_file_upload(client, update)
        return
    if msg.text is not None:
        if msg.text.startswith("/"):
            cmd = _parse_command(msg.text)
            handler = _COMMAND_HANDLERS.get(cmd) if cmd is not None else None
            if handler is not None:
                await handler(client, update)
            return
        await handle_message(client, update)


async def run_bot(token: str, shutdown_event: asyncio.Event) -> None:
    """Start the Telegram polling loop until shutdown_event is set."""
    if _COMMAND_HANDLERS.keys() != _COMMANDS.keys():
        raise ValueError(f"Mismatched bot commands: {_COMMAND_HANDLERS.keys() ^ _COMMANDS.keys()}")

    logs.info("Initializing bot")
    async with TelegramClient(token) as client:
        await client.set_chat_menu_button()
        logs.info("Bot started")
        try:
            await client.poll(shutdown_event, lambda update: _dispatch(client, update))
            logs.info("Shutdown event received")
        finally:
            logs.info("Saving users infos")
            await User.save_all_users()
            logs.info("Users infos saved")
            logs.info("Bot stopped")


def show_commands() -> None:
    """Show the available commands for the bot."""
    print("\n".join(f"{cmd} - {desc}" for cmd, desc in _COMMANDS.items()))
