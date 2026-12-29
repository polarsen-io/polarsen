import asyncio
import datetime as dt
import re
import textwrap
from enum import Enum
from typing import TypeGuard

from niquests import AsyncSession

from polarsen.env import MINI_APP_USERS
from polarsen.logs import logs
from polarsen.sources.base import ArchiveError
from .data import (
    ChatBusyError,
    DuplicateUploadError,
    FileTooBigError,
    MissingApiKeyError,
    User,
    UserState,
    ask_question,
    fetch_telegram_file,
    give_feedback,
    upload_chat,
)
from .env import API_URI, MINI_APP_URL, api_headers
from .html import escape_html, sanitize_html, split_html, tg_len
from .intl import TranslateFn, i18n
from .models import Chat, ChatUpload, SourcedEmbeddingResult
from .sources import TELEGRAM_MAX_DOWNLOAD_BYTES, detect_source
from .telegram import (
    ReplyMarkup,
    TelegramBadRequest,
    TelegramClient,
    TelegramError,
    TgMessage,
    TgUpdate,
    inline_keyboard,
    reply_keyboard,
)
from .utils import HandlerFn, handle_errors

_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]+))?(?:\s|$)")
_VALID_FEEDBACKS = frozenset({"ok", "ko", "do_not_know"})
_MENU_BUTTONS = ("list_chats_btn", "select_chats_btn", "ask_question_btn", "select_ai_btn")
# Telegram rejects longer messages; the margin leaves room for the truncation notice
_MESSAGE_LIMIT = 4096
_CONTEXT_PART_LIMIT = _MESSAGE_LIMIT - 100
_MAX_PARTS_PER_RESULT = 3
_FAILED_UPLOAD_SHOWN = dt.timedelta(days=7)
_CONFIRM_SUFFIX = "-yes"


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
    logs.info(f"New user {update.effective_user.id}")
    await user.save()

    markup = reply_keyboard(
        [
            [user.t("list_chats_btn"), user.t("select_chats_btn")],
            [user.t("ask_question_btn")],
            [user.t("select_ai_btn")],
        ]
    )
    await client.reply(update.message, user.t("start_message"), reply_markup=markup)
    await _publish_menu_button(client, update.effective_user.id)


def _ask_prompt(user: User) -> str:
    """Invite a question about the selected chat, or say what to select first."""
    if user.selected_chat_id is None:
        return user.t("no_chat_selected")
    if user.selected_model is None:
        return user.t("no_model_selected")
    return user.t("ask_question_prompt").format(chat=user.selected_chat_name)


async def _answer(client: TelegramClient, message: TgMessage, user: User, question: str) -> None:
    """Answer a question about the selected chat, with its sources and feedback buttons."""
    if user.selected_chat_id is None:
        await client.reply(message, user.t("no_chat_selected"))
        return
    if user.selected_model is None:
        await client.reply(message, user.t("no_model_selected"))
        return
    if user.id is None:
        raise ValueError("User ID is not set. Please load the user from the database.")
    logs.debug(f"User {user.id} is asking a question")
    try:
        resp = await ask_question(
            chat_id=user.selected_chat_id,
            model=user.selected_model,
            question=question,
            user_id=user.id,
        )
    except MissingApiKeyError:
        user.api_keys.pop(user.selected_model_source, None)
        resp_prompt, markup = _ask_api_key_prompt(user)
        await client.reply(message, resp_prompt, reply_markup=markup)
        user.state = UserState.AWAITING_API_KEY
        return
    response = resp["response"]
    question_id = resp["question_id"]
    user.set_last_question(
        question_id=question_id, chat_id=user.selected_chat_id, results=resp["results"], response=response
    )
    feedback_prefix = f"{CallbackPrefix.feedback.value}{question_id}"
    context_btn = (user.t("show_question_context_btn"), f"{CallbackPrefix.show_context.value}{question_id}")
    markup = inline_keyboard(
        [
            *([[context_btn]] if resp["results"] else []),
            [
                (user.t("feedback_ok_btn"), f"{feedback_prefix}-ok"),
                (user.t("feedback_ko_btn"), f"{feedback_prefix}-ko"),
            ],
            [(user.t("feedback_do_not_know_btn"), f"{feedback_prefix}-do_not_know")],
        ]
    )

    *parts, last_part = split_html(sanitize_html(response), _MESSAGE_LIMIT)
    for part in parts:
        await client.reply(message, part, parse_mode="HTML")
    await client.reply(message, last_part, parse_mode="HTML", reply_markup=markup)


@handle_errors
async def handle_message(client: TelegramClient, update: TgUpdate) -> None:
    """Handle incoming text messages from the user."""
    if not update.effective_user:
        return

    user = await User.load_user(update.effective_user)

    if not update.message:
        logs.warning("Received an update without a message, ignoring.")
        return

    message = update.message
    msg = message.text

    # The keyboard keeps the language of the device that sent /start
    button = i18n.find_key(msg, _MENU_BUTTONS)
    if user.state == UserState.AWAITING_API_KEY and button is not None:
        user.state = UserState.NORMAL

    if user.state == UserState.AWAITING_API_KEY:
        api_key = (msg or "").strip()
        if not api_key or len(api_key.split()) > 1:
            await client.reply(message, user.t("api_key_invalid"))
            return
        logs.debug(f"User {user.id} is setting API key for {user.selected_model_source} ")
        await user.save_api_key(user.selected_model_source, api_key)
        user.state = UserState.NORMAL
        await client.reply(message, user.t("api_key_saved").format(source=user.selected_model_source.title()))
        return
    elif button == "list_chats_btn":
        await _reply_chat_list(client, message, user)
    elif button == "select_chats_btn":
        resp, keyboard = await _select_chat(user)
        await client.reply(message, resp, reply_markup=keyboard)
    elif button == "select_ai_btn":
        resp, keyboard = await _select_ai(user)
        await client.reply(message, resp, reply_markup=keyboard)
    elif button == "ask_question_btn":
        await client.reply(message, _ask_prompt(user))
    elif msg is not None:
        await _answer(client, message, user, msg)
    else:
        await client.reply(message, user.t("unknown_command"))


@handle_errors
async def handle_file_upload(client: TelegramClient, update: TgUpdate) -> None:
    """Handle Telegram JSON and WhatsApp .txt or .zip exports, whether or not /add_chat was used first."""
    if not update.effective_user or not update.message:
        return

    message = update.message
    document = message.document
    if document is None:
        return
    user = await User.load_user(update.effective_user)
    if user.id is None:
        raise ValueError("User ID is not set. Please load the user from the database.")
    if document.file_size is not None and document.file_size > TELEGRAM_MAX_DOWNLOAD_BYTES:
        await client.reply(message, user.t("upload_too_big"))
        return
    logs.info(f"User {user.id} is uploading a chat")

    try:
        file = await client.get_file(document.file_id)
    except TelegramBadRequest as e:
        logs.debug(f"Failed to get an uploaded file: {e}")
        if "too big" in e.message.lower():
            await client.reply(message, user.t("upload_too_big"))
            return
        await client.reply(
            message,
            f"{user.t('upload_chat_error')} {user.t('error_detail').format(detail=e.message)}",
        )
        return
    if not file.file_path:
        await client.reply(message, user.t("upload_chat_error"))
        return
    filename = document.file_name or "export"
    try:
        content = await fetch_telegram_file(client.file_url(file.file_path), TELEGRAM_MAX_DOWNLOAD_BYTES)
        source = detect_source(content, filename)
        await upload_chat(
            content, filename=filename, mime_type=source.mime_type, chat_type=source.chat_type, user_id=user.id
        )
    except FileTooBigError:
        await client.reply(message, user.t("upload_too_big"))
        return
    except ArchiveError as e:
        await client.reply(message, f"{user.t('upload_unsupported')}\n{user.t('error_detail').format(detail=e)}")
        return
    except DuplicateUploadError:
        await client.reply(message, user.t("upload_duplicate"))
        return

    confirmation = user.t("chat_uploaded")
    if not any(user.api_keys.values()):
        confirmation += "\n\n" + user.t("upload_needs_ai_key")
    await client.reply(message, confirmation)


@handle_errors
async def stop_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /stop command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await client.reply(update.message, user.t("stop_message"))


@handle_errors
async def help_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /help command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await client.reply(update.message, user.t("help_message"))


@handle_errors
async def ask_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /ask command: answer the question written after it, or invite one."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    _, *question = (update.message.text or "/ask").split(maxsplit=1)
    if question:
        await _answer(client, update.message, user, question[0])
    else:
        await client.reply(update.message, _ask_prompt(user))


@handle_errors
async def unknown_command_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Point a command the bot does not have to the help."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await client.reply(update.message, user.t("unknown_command"))


@handle_errors
async def select_chat_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /select_chats command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    resp, keyboard = await _select_chat(user)
    await client.reply(update.message, resp, reply_markup=keyboard)


@handle_errors
async def list_chats_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /list_chats command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    await _reply_chat_list(client, update.message, user)


@handle_errors
async def delete_chat_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /delete_chat command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    if not user.chats:
        await client.reply(update.message, user.t("no_chats"))
        return
    rows = [[(_fmt_chat_name(chat, user.chats), CallbackPrefix.delete.value + str(chat["id"]))] for chat in user.chats]
    rows.append([(user.t("cancel_btn"), CallbackPrefix.cancel.value)])
    await client.reply(update.message, user.t("delete_chat"), reply_markup=inline_keyboard(rows))


@handle_errors
async def select_ai_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /select_ai command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    resp, keyboard = await _select_ai(user)
    await client.reply(update.message, resp, reply_markup=keyboard)


@handle_errors
async def upload_chat_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Handle the /add_chat command."""
    if not update.effective_user or not update.message:
        return
    user = await User.load_user(update.effective_user)
    markup = inline_keyboard([[(user.t("cancel_btn"), CallbackPrefix.cancel.value)]])
    await client.reply(update.message, user.t("upload_chat"), reply_markup=markup)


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
    elif query.data.startswith(CallbackPrefix.show_context.value):
        question_id = query.data.removeprefix(CallbackPrefix.show_context.value)
        if not _is_accessible_message(query.message):
            logs.warning("Query message is not accessible, cannot show context.")
        elif user.last_question is None or str(user.last_question["question_id"]) != question_id:
            await client.reply(query.message, user.t("context_unavailable"))
        else:
            for part in _fmt_context(user.last_question["results"], user.t):
                await client.reply(query.message, part, parse_mode="HTML")
    elif query.data.startswith(CallbackPrefix.feedback.value):
        raw_feedback = query.data.removeprefix(CallbackPrefix.feedback.value)
        parts = raw_feedback.split("-", 1)
        if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in _VALID_FEEDBACKS:
            logs.warning(f"Ignoring invalid feedback callback payload: {query.data!r}")
            return
        question_id, feedback = int(parts[0]), parts[1]
        await give_feedback(
            question_id=question_id,
            feedback=feedback,
        )
        if _is_accessible_message(query.message):
            await client.edit_message_reply_markup(query.message.chat.id, query.message.message_id, None)
            await client.reply(query.message, user.t("feedback_received"))
        else:
            logs.warning("Query message is not accessible, cannot update feedback message.")
    elif query.data.startswith(CallbackPrefix.provider.value):
        provider = query.data.removeprefix(CallbackPrefix.provider.value) or None
        resp, markup = await _select_ai(user, source=provider)
        if _is_accessible_message(query.message):
            await client.edit_message_text(query.message.chat.id, query.message.message_id, resp, reply_markup=markup)
    elif query.data.startswith(CallbackPrefix.model.value):
        model_name = query.data.removeprefix(CallbackPrefix.model.value)
        user.selected_model = model_name
        user.state = UserState.NORMAL
        if _is_accessible_message(query.message):
            await client.edit_message_text(
                query.message.chat.id,
                query.message.message_id,
                user.t("selected_model").format(model=model_name),
            )
        await user.save()
        if not user.selected_model_api_key:
            if query.message is None:
                raise ValueError("Query message is None, cannot reply.")
            if _is_accessible_message(query.message):
                resp, markup = _ask_api_key_prompt(user)
                await client.reply(query.message, resp, reply_markup=markup)
                user.state = UserState.AWAITING_API_KEY
            else:
                logs.warning("Query message is not accessible, cannot reply with API key request.")
    elif query.data.startswith(CallbackPrefix.delete.value):
        if _is_accessible_message(query.message):
            text, markup = await _delete_chat(user, query.data.removeprefix(CallbackPrefix.delete.value))
            await client.edit_message_text(query.message.chat.id, query.message.message_id, text, reply_markup=markup)
    elif query.data.startswith(CallbackPrefix.chat.value):
        raw_chat_id = query.data.removeprefix(CallbackPrefix.chat.value)
        if not raw_chat_id.isdigit():
            logs.warning(f"Ignoring invalid chat callback payload: {query.data!r}")
            return
        selected_chat_id = int(raw_chat_id)
        if not any(chat["id"] == selected_chat_id for chat in user.chats):
            logs.warning(f"Ignoring unavailable chat callback {selected_chat_id} for user {user.telegram_id}")
            if _is_accessible_message(query.message):
                await client.edit_message_text(
                    query.message.chat.id,
                    query.message.message_id,
                    user.t("no_chat_selected"),
                )
            return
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


def fmt_chats(chats: list[Chat], uploads: list[ChatUpload], t: TranslateFn, *, has_ai_key: bool = True) -> str | None:
    html = ""
    for chat in chats:
        # Indexing only starts once the owner has a key
        state = "needs_ai_key" if chat["state"] == "indexing" and not has_ai_key else chat["state"]
        html += textwrap.dedent(
            """
        - {id} <i>{name}</i> ({last_message}: {cutoff_date}): {state}
        """.format(
                id=chat["id"],
                name=escape_html(chat["name"]),
                last_message=t("last_message"),
                cutoff_date=escape_html(chat["cutoff_date"]),
                state=t(f"chat_{state}"),
            )
        )
    msg, upload_msg = None, None
    if html:
        msg = t("list_chats_resp").format(chats=html)

    html = ""
    for upload in uploads:
        age = dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(upload["created_at"])
        if upload["status"] == "processed" or (upload["status"] == "failed" and age > _FAILED_UPLOAD_SHOWN):
            continue
        html += textwrap.dedent(
            """
        - {file_id} <i>{filename}</i> ({chat_type}, {created_at}): {status}
        """.format(
                created_at=escape_html(upload["created_at"].split("T")[0]),
                chat_type=escape_html(upload["chat_type"]),
                file_id=escape_html(upload["file_id"]),
                filename=escape_html(upload["filename"]),
                status=t(f"upload_{upload['status']}"),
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


def _clip(text: str, limit: int) -> str:
    """Cut raw text to limit characters with a visible ellipsis, then escape it."""
    return escape_html(text if len(text) <= limit else f"{text[:limit]}…")


def _fmt_result(result: SourcedEmbeddingResult, t: TranslateFn) -> list[str]:
    """Format one result and its original messages as Telegram-sized HTML parts."""
    # Blocks are clipped to fit one part even fully escaped, and parts only break between blocks
    blocks = [f"<b>{_clip(result['title'], 200)}</b> ({escape_html(result['day'])})", _clip(result["summary"], 700)]
    blocks += [
        "<i>{date}</i> <b>{sender}</b>\n{text}".format(
            date=escape_html(msg["sent_at"][:16].replace("T", " ")),
            sender=_clip(msg["user"] or t("unknown_sender"), 64),
            text=_clip(msg["message"], 700),
        )
        for msg in result["messages"]
    ]
    parts = [blocks[0]]
    for index, block in enumerate(blocks[1:], start=1):
        joined = f"{parts[-1]}\n\n{block}"
        if tg_len(joined) <= _CONTEXT_PART_LIMIT:
            parts[-1] = joined
        elif len(parts) < _MAX_PARTS_PER_RESULT:
            parts.append(block)
        else:
            parts[-1] += "\n\n" + t("context_truncated").format(count=len(blocks) - index)
            break
    return parts


def _fmt_context(results: list[SourcedEmbeddingResult], t: TranslateFn) -> list[str]:
    """Format the sources of an answer as HTML messages to send in order."""
    parts = [part for result in results for part in _fmt_result(result, t)]
    if parts:
        parts[0] = f"{t('context_results')}\n\n{parts[0]}"
    return parts


class CallbackPrefix(Enum):
    provider = "select-provider-"
    model = "select-model-"
    chat = "select-"
    feedback = "feedback-"
    cancel = "cancel"
    show_context = "showcontext-"
    delete = "delete-"


async def _reply_chat_list(client: TelegramClient, message: TgMessage, user: User) -> None:
    html = fmt_chats(chats=user.chats, uploads=user.uploads, t=user.t, has_ai_key=any(user.api_keys.values()))
    if html is None:
        await client.reply(message, user.t("no_chats"))
        return
    await client.reply(message, html, parse_mode="HTML")


def _fmt_chat_name(chat: Chat, chats: list[Chat]) -> str:
    """Name a chat with the date of its last message, and its id when another of `chats` has both in common."""
    label = f"{chat['name']} ({chat['cutoff_date']})" if chat["cutoff_date"] else chat["name"]
    is_twin = any(
        c["id"] != chat["id"] and (c["name"], c["cutoff_date"]) == (chat["name"], chat["cutoff_date"]) for c in chats
    )
    return f"{label} #{chat['id']}" if is_twin else label


async def _delete_chat(user: User, data: str) -> tuple[str, ReplyMarkup | None]:
    """Ask to confirm the deletion of the chat id in `data`, or delete it when `data` ends with the confirmation."""
    raw_chat_id = data.removesuffix(_CONFIRM_SUFFIX)
    chat = next((c for c in user.chats if str(c["id"]) == raw_chat_id), None)
    if chat is None:
        return user.t("delete_chat_missing"), None
    name = _fmt_chat_name(chat, user.chats)
    if raw_chat_id == data:
        confirm = CallbackPrefix.delete.value + raw_chat_id + _CONFIRM_SUFFIX
        rows = [[(user.t("delete_chat_btn"), confirm)], [(user.t("cancel_btn"), CallbackPrefix.cancel.value)]]
        return user.t("delete_chat_confirm").format(chat=name), inline_keyboard(rows)
    try:
        await user.delete_chat(chat["id"])
    except ChatBusyError:
        return user.t("delete_chat_busy"), None
    return user.t("delete_chat_done").format(chat=name), None


async def _select_chat(user: User) -> tuple[str, ReplyMarkup]:
    rows = [[(chat["name"], CallbackPrefix.chat.value + str(chat["id"]))] for chat in user.chats]
    return user.t("select_chats_btn"), inline_keyboard(rows)


async def _select_ai(user: User, source: str | None = None) -> tuple[str, ReplyMarkup]:
    async with AsyncSession() as session:
        resp = await session.get(f"{API_URI}/models", headers=api_headers())
        resp.raise_for_status()
    models = resp.json()

    if source is None:
        # Group by provider first so Telegram never exceeds its 100-button inline keyboard limit.
        providers = list(dict.fromkeys(model["source"] for model in models))
        active_source = user.selected_model_source if user.selected_model else None
        rows = []
        for prov in providers:
            label = prov.title()
            if prov == active_source:
                label = f"✅ {label}"
            if prov in user.api_keys:
                label += " 🔑"
            rows.append([(label, CallbackPrefix.provider.value + prov)])
        return user.t("select_ai_btn"), inline_keyboard(rows)

    rows = []
    for model in models:
        if model["source"] != source:
            continue
        callback = CallbackPrefix.model.value + model["name"]
        if len(callback.encode("utf-8")) > 64:
            continue
        _name = model["name"]
        if _name == user.selected_model:
            _name = f"✅ {_name}"
        if model["source"] in user.api_keys:
            _name += " 🔑"
        rows.append([(_name, callback)])
    rows.append([("← Back", CallbackPrefix.provider.value)])

    return f"{user.t('select_ai_btn')} ({source.title()})", inline_keyboard(rows)


def _ask_api_key_prompt(user: User) -> tuple[str, ReplyMarkup]:
    markup = inline_keyboard([[(user.t("cancel_btn"), CallbackPrefix.cancel.value)]])
    return user.t("enter_api_key").format(source=user.selected_model_source.title()), markup


_COMMAND_HANDLERS: dict[str, HandlerFn] = {
    "start": start_handler,
    "help": help_handler,
    "stop": stop_handler,
    "select_chats": select_chat_handler,
    "list_chats": list_chats_handler,
    "select_ai": select_ai_handler,
    "add_chat": upload_chat_handler,
    "ask": ask_handler,
    "delete_chat": delete_chat_handler,
}


def _parse_command(message: TgMessage, *, bot_username: str | None = None) -> tuple[bool, str | None]:
    """Return (is_command, target_cmd) validating the Telegram bot_command entity and @username."""
    text = message.text
    if not text or not message.entities:
        return False, None

    cmd_entity = next((e for e in message.entities if e.type == "bot_command" and e.offset == 0), None)
    if cmd_entity is None:
        return False, None

    match = _COMMAND_RE.match(text[: cmd_entity.length])
    if match is None:
        return False, None

    cmd = match.group(1).lower()
    target = match.group(2)
    if target is not None and (bot_username is None or target.lower() != bot_username.lower()):
        return True, None
    return True, cmd


def _localized_commands(lang: str) -> dict[str, str]:
    """Describe each command in a language, English when it is unknown."""
    return {cmd: i18n.get(lang, f"cmd_{cmd}") for cmd in _COMMAND_HANDLERS}


async def _publish_commands(client: TelegramClient) -> None:
    """Make Telegram's menu list the bot's commands, in each language and in English for the others."""
    for lang in ("", *i18n.languages):
        try:
            await client.set_my_commands(_localized_commands(lang), language_code=lang)
        except TelegramError as e:
            logs.warning(f"Could not publish the bot commands for language {lang!r}: {e}")


async def _publish_menu_button(client: TelegramClient, user_id: int) -> None:
    """Make the menu button open the Mini App for an account allowed in; any other goes back to the default button."""
    button: dict[str, object] = {"type": "default"}
    if MINI_APP_URL is not None and user_id in MINI_APP_USERS:
        button = {"type": "web_app", "text": "Polarsen", "web_app": {"url": MINI_APP_URL}}
    try:
        await client.set_chat_menu_button(button, chat_id=user_id)
    except TelegramError as e:
        logs.warning(f"Could not set a menu button: {e}")


@handle_errors
async def refuse_group_handler(client: TelegramClient, update: TgUpdate) -> None:
    """Point someone using the bot in a group to the private chat."""
    lang = (update.effective_user.language_code if update.effective_user else None) or "en"
    text = i18n.get(lang, "private_only")
    if update.callback_query is not None:
        await client.answer_callback_query(update.callback_query.id, text)
    elif update.message is not None:
        await client.reply(update.message, text)


async def _dispatch(client: TelegramClient, update: TgUpdate, *, bot_username: str | None = None) -> None:
    """Route a Telegram update to its matching command, callback, document, or message handler."""
    # Group IDs are negative: answers, keys and uploads stay in the private chat
    if update.callback_query is not None:
        origin = update.callback_query.message
        in_group = origin is not None and origin.chat.id < 0
        await (refuse_group_handler if in_group else handle_callback_queries)(client, update)
        return
    msg = update.message
    if msg is None:
        return
    is_command, cmd = _parse_command(msg, bot_username=bot_username)
    if msg.chat.id < 0:
        if cmd in _COMMAND_HANDLERS:
            await refuse_group_handler(client, update)
        return
    if msg.document is not None:
        await handle_file_upload(client, update)
        return
    if msg.text is not None:
        if is_command:
            handler = _COMMAND_HANDLERS.get(cmd) if cmd is not None else None
            if handler is not None:
                if update.effective_user is not None:
                    User.leave_key_prompt(update.effective_user.id)
                await handler(client, update)
            elif cmd is not None:
                await unknown_command_handler(client, update)
            return
        await handle_message(client, update)


async def run_bot(token: str, shutdown_event: asyncio.Event) -> None:
    """Start the Telegram polling loop until shutdown_event is set."""
    logs.info("Initializing bot")
    async with TelegramClient(token) as client:
        me = await client.get_me()
        await client.delete_webhook(drop_pending_updates=False)
        await client.set_chat_menu_button({"type": "commands"})
        await _publish_commands(client)
        for user_id in MINI_APP_USERS:
            await _publish_menu_button(client, user_id)
        logs.info(f"Bot started (@{me.username})")
        try:
            await client.poll(shutdown_event, lambda update: _dispatch(client, update, bot_username=me.username))
            logs.info("Shutdown event received")
        finally:
            logs.info("Saving users infos")
            await User.save_all_users()
            logs.info("Users infos saved")
            logs.info("Bot stopped")


def show_commands() -> None:
    """Show the available commands for the bot."""
    print("\n".join(f"{cmd} - {desc}" for cmd, desc in _localized_commands("").items()))
