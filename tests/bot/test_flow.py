import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import nullcontext

import msgspec
import niquests
import pytest
import uvicorn
from fastapi.testclient import TestClient
from tracktolib.pg_sync import insert_many

from polarsen.bot import bot, data
from polarsen.bot.env import api_headers
from polarsen.bot.intl import i18n
from polarsen.bot.telegram import (
    TelegramClient,
    TgCallbackQuery,
    TgChat,
    TgDocument,
    TgMessage,
    TgMessageEntity,
    TgUpdate,
    TgUser,
)
from polarsen.common import search as search_module
from polarsen.common.chat import ChatSession

from ..api.conftest import auth_headers, clean_pg, client, setup_minio  # noqa: F401
from ..data.db import (
    DEFAULT_DATETIME,
    Chat,
    gen_chat,
    gen_chat_message,
    gen_chat_user,
    gen_message_group,
    gen_message_group_chat,
    gen_message_group_method,
    load_chat_types,
)

_TG_USER_ID = 4242
_VECTOR = [1.0] + [0.0] * 1023


@pytest.fixture(scope="module")
def api_url(client: TestClient) -> Iterator[str]:  # noqa: F811
    """Expose the client app on a local port, on the event loop that owns its PG pool."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(client.app, lifespan="off", log_level="warning"))
    assert client.portal is not None
    served = client.portal.start_task_soon(server.serve, [sock])
    while not server.started:
        if served.done():
            served.result()
            raise RuntimeError("API server failed to start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True
    served.result(timeout=10)
    sock.close()


class _Telegram:
    """Stub of the Telegram HTTP API recording what the bot sends."""

    max_redirects = 0

    def __init__(self) -> None:
        self.payloads: list[dict] = []
        self.buttons: list[str] = []
        self.last: list[dict] = []

    async def post(self, url: str, *, json: dict, timeout: float, allow_redirects: bool):
        method = url.rsplit("/", 1)[-1]
        result: object = {"message_id": 1, "chat": {"id": 1}, "date": 1}
        if method == "getFile":
            result = {"file_id": "doc", "file_path": "documents/export.json"}
        elif "text" in json:
            self.payloads.append(json)
            if rows := json.get("reply_markup", {}).get("inline_keyboard"):
                self.buttons = [button["callback_data"] for row in rows for button in row]
        response = niquests.Response()
        response.status_code = 200
        response._content = msgspec.json.encode({"ok": True, "result": result})
        return response

    def pop(self) -> str:
        """Return the text of everything sent since the last call."""
        text = "\n".join(p["text"] for p in self.payloads)
        self.last = self.payloads[:]
        self.payloads.clear()
        return text


def _message(text: str | None = None, document: TgDocument | None = None, chat_id: int = _TG_USER_ID) -> TgMessage:
    command = text.split()[0] if text and text.startswith("/") else None
    entities = [TgMessageEntity(type="bot_command", offset=0, length=len(command))] if command else None
    return TgMessage(message_id=1, chat=TgChat(id=chat_id), date=1, text=text, document=document, entities=entities)


def _index_chat(engine, telegram_id: str) -> Chat:
    """Seed what the listeners produce once an upload is indexed."""
    with engine.cursor() as cur:
        user_id = cur.execute("SELECT id FROM general.users WHERE telegram_id = %s", [telegram_id]).fetchone()[0]
    tg_type = load_chat_types(engine, as_dict=True)["telegram"]["id"]
    chat = gen_chat(created_by=user_id, meta={"status": "done"})
    named = gen_chat_user(chat_id=chat["id"], chat_source_id=tg_type)
    unnamed = gen_chat_user(chat_id=chat["id"], chat_source_id=tg_type)
    unnamed["username"] = ""
    messages = [
        gen_chat_message(chat_user_id=named["id"], chat_id=chat["id"], message="<b>first</b> & second"),
        gen_chat_message(chat_user_id=unnamed["id"], chat_id=chat["id"], message="anonymous reply"),
    ]
    method = gen_message_group_method(name="v2", internal_code="v2")
    group = gen_message_group(
        chat_id=chat["id"], group_method_id=method["id"], meta={"day": DEFAULT_DATETIME.strftime("%Y-%m-%d")}
    )
    with engine.cursor() as cur:
        insert_many(cur, "general.chats", [chat])
        insert_many(cur, "general.chat_users", [named, unnamed])
        insert_many(cur, "general.chat_messages", messages)
        insert_many(cur, "ai.message_group_methods", [method])
        insert_many(cur, "ai.message_groups", [group])
        insert_many(
            cur,
            "ai.message_group_chats",
            [gen_message_group_chat(group_id=group["id"], chat_id=chat["id"], msg_id=m["id"]) for m in messages],
        )
        insert_many(cur, "ai.mistral_group_embeddings", [{"group_id": group["id"], "embedding": json.dumps(_VECTOR)}])
    engine.commit()
    return chat


def test_delete_chat_tells_twins_apart():
    """Two chats with the same name and last day must not look the same when one is about to be deleted."""
    user = data.User(telegram_id=1, id=1)
    user.chats = [{"id": i, "name": "Family", "cutoff_date": "2026-01-01", "state": "ready"} for i in (1, 2)]
    asked = [asyncio.run(bot._delete_chat(user, str(chat["id"])))[0] for chat in user.chats]
    assert "#1" in asked[0] and "#2" in asked[1]


@pytest.mark.parametrize(
    "listed_after,expected",
    [
        pytest.param([], nullcontext(), id="already-gone"),
        pytest.param(
            [{"id": 1, "name": "Family", "cutoff_date": None, "state": "ready"}],
            pytest.raises(niquests.HTTPError),
            id="api-without-the-route",
        ),
    ],
)
def test_delete_chat_checks_a_404(monkeypatch, listed_after, expected):
    """A 404 also comes from an API older than the bot: never tell the user their chat is deleted then."""

    async def _delete(_self, _url, **_kwargs):
        response = niquests.Response()
        response.status_code = 404
        return response

    async def _refresh(user) -> None:
        user.chats = listed_after

    monkeypatch.setattr(niquests.AsyncSession, "delete", _delete)
    monkeypatch.setattr(data.User, "refresh", _refresh)
    with expected:
        asyncio.run(data.User(telegram_id=1, id=1).delete_chat(1))


@pytest.mark.parametrize(
    "lang_code,lang,has_key",
    [
        pytest.param("en", "en", False, id="en-without-key"),
        pytest.param("fr", "fr", False, id="fr-without-key"),
        pytest.param("pt-br", "en", True, id="unknown-language-with-key"),
    ],
)
def test_upload_to_sources(api_url, engine, monkeypatch, lang_code: str, lang: str, has_key: bool):
    """A first-time user uploads a chat, sees it appear, asks and checks the original messages."""
    monkeypatch.setattr(data, "API_URI", api_url)
    monkeypatch.setattr(bot, "API_URI", api_url)
    monkeypatch.setattr(data, "_USERS", {})

    message = {
        "id": 1,
        "type": "message",
        "date": "2024-01-01T10:00:00",
        "from_id": "user1",
        "from": "Ada",
        "text": "hi",
    }
    group = {"id": 1, "type": "private_group", "messages": [message]}
    exports = iter(({"users": []}, *({**group, "name": name} for name in ("first", "first", "second"))))

    async def _download(_session, _url, **_kwargs) -> tuple[AsyncIterator[bytes], int]:
        content = json.dumps(next(exports)).encode()

        async def _chunks():
            yield content

        return _chunks(), len(content)

    async def _embed(_inputs, *, api_key=None):
        return [_VECTOR], {"input": 1, "output": 0}

    answer = ["the answer"]
    asked: list[str] = []

    async def _answer(_self, messages, **_kwargs) -> str:
        asked.append(messages[-1]["content"])
        return answer[0]

    monkeypatch.setattr(data, "download_telegram_file", _download)
    monkeypatch.setitem(search_module._EMBEDDINGS_FNS, "mistral", _embed)
    monkeypatch.setattr(ChatSession, "ask", _answer)

    def t(key: str, **kwargs) -> str:
        return i18n.get(lang, key, **kwargs)

    # The label of a keyboard opened on a device in another language
    other_label = i18n.get("en" if lang == "fr" else "fr", "list_chats_btn")
    tg_user = TgUser(id=_TG_USER_ID, first_name="Ada", language_code=lang_code)
    telegram = _Telegram()
    tg = TelegramClient("123:token", session=telegram)

    async def _send(text: str | None = None, document: TgDocument | None = None, chat_id: int = _TG_USER_ID) -> str:
        message = _message(text, document, chat_id=chat_id)
        message.from_ = tg_user
        await bot._dispatch(tg, TgUpdate(update_id=1, message=message))
        return telegram.pop()

    async def _press(callback_data: str, chat_id: int = _TG_USER_ID) -> str:
        query = TgCallbackQuery(id="1", from_=tg_user, data=callback_data, message=_message("button", chat_id=chat_id))
        await bot._dispatch(tg, TgUpdate(update_id=1, callback_query=query))
        return telegram.pop()

    def _save_key_elsewhere() -> None:
        user_id = data._USERS[_TG_USER_ID].id
        resp = niquests.put(f"{api_url}/users/{user_id}/keys/openai", json={"api_key": "sk-x"}, headers=api_headers())
        resp.raise_for_status()

    async def _scenario() -> None:
        assert await _send("/start") == t("start_message")
        for ask in ("/list_chats", t("list_chats_btn"), other_label):
            assert await _send(ask) == t("no_chats")
        assert await _send("/nothing") == t("unknown_command")
        assert await _send("/ask") == await _send("/ask when?") == t("no_chat_selected")
        assert await _send("/add_chat") == t("upload_chat")
        assert await _send("/add_chat", chat_id=-100) == t("private_only")
        wrong_file = TgDocument(file_id="doc", file_name="messages.html", mime_type="text/html")
        assert (await _send(document=wrong_file)).startswith(t("upload_unsupported"))
        too_big = TgDocument(file_id="doc", file_name="result.json", file_size=20 * 1024 * 1024 + 1)
        assert await _send(document=too_big) == t("upload_too_big")
        if has_key:
            _save_key_elsewhere()

        export_file = TgDocument(file_id="doc", file_name="export.json", mime_type="application/octet-stream")
        uploaded = await _send(document=export_file)
        assert uploaded.startswith(t("chat_uploaded"))
        assert await _send(document=export_file) == t("upload_duplicate")
        assert (t("upload_needs_ai_key") in uploaded) is not has_key
        chat_list = await _send("/list_chats")
        assert "export.json" in chat_list and t("upload_pending") in chat_list

        chat = _index_chat(engine, f"user{_TG_USER_ID}")
        assert await _press(f"delete-{chat['id']}-yes") == t("delete_chat_busy")
        if not has_key:
            # A menu tap or a command leaves the key prompt and a sentence is refused: none becomes the key
            for leave in (t("list_chats_btn"), other_label, "/list_chats"):
                await _press("select-model-gpt-4.1")
                assert chat["name"] in await _send(leave)
                assert await _send("When?") == t("no_chat_selected")
            await _press("select-model-gpt-4.1")
            assert await _send("what happened?") == t("api_key_invalid")
            # The user's own agent needs no key
            with engine.cursor() as cur:
                cur.execute("UPDATE general.users SET sorter = 'agent'")
            engine.commit()
            assert await _send(document=export_file) == t("chat_uploaded")
            assert await _send(" sk-x ") == t("api_key_saved", source="Openai")
        chat_list = await _send(t("list_chats_btn"))
        assert chat["name"] in chat_list and t("chat_ready") in chat_list
        await _send("/select_chats")
        assert await _press(f"select-{chat['id']}") == t("selected_chat", chat=chat["name"])
        if has_key:
            assert await _send("/ask") == t("no_model_selected")
        assert await _press("select-model-gpt-4.1") == t("selected_model", model="gpt-4.1")
        for ask in ("/ask", t("ask_question_btn")):
            assert await _send(ask) == t("ask_question_prompt", chat=chat["name"])
        assert await _send("/ask what happened?") == "the answer"
        assert await _send("what happened?") == "the answer"
        assert asked == ["[QUESTION]what happened?[/QUESTION]"] * 2
        show_context = telegram.buttons[0]

        context = await _press(show_context)
        date = DEFAULT_DATETIME.strftime("%Y-%m-%d %H:%M")
        assert context.startswith(t("context_results"))
        assert f"<i>{date}</i> <b>username-" in context
        assert "&lt;b&gt;first&lt;/b&gt; &amp; second" in context
        assert f"<b>{t('unknown_sender')}</b>\nanonymous reply" in context

        # An older answer's button must not show the newer question's sources
        answer[0] = "word " * 2000
        await _send("and then?")
        *first_parts, last_part = telegram.last
        assert first_parts and "".join(p["text"] for p in telegram.last) == answer[0]
        assert all("reply_markup" not in p for p in first_parts) and "reply_markup" in last_part
        latest_context = telegram.buttons[0]
        assert await _press(show_context) == t("context_unavailable")
        assert await _press(latest_context, chat_id=-100) == t("private_only")
        assert "chat_id" not in telegram.last[0]

        # An unsaved selection survives the refresh
        data._USERS[_TG_USER_ID].selected_model = "gpt-5.4"
        assert (await data.User.load_user(tg_user)).selected_model == "gpt-5.4"

        with engine.cursor() as cur:
            cur.execute("UPDATE general.chats SET quarantined = true WHERE id = %s", [chat["id"]])
        engine.commit()
        assert await _press(latest_context) == t("context_unavailable")
        assert await _send("still there?") == t("no_chat_selected")

        # A processed upload whose chat is hidden leaves nothing to list
        with engine.cursor() as cur:
            cur.execute("UPDATE general.chat_uploads SET processed_at = now(), chat_id = %s", [chat["id"]])
        engine.commit()
        for ask in ("/list_chats", t("list_chats_btn"), "/delete_chat"):
            assert await _send(ask) == t("no_chats")
        assert await _press(f"delete-{chat['id']}-yes") == t("delete_chat_missing")

        with engine.cursor() as cur:
            cur.execute("UPDATE general.chats SET quarantined = false WHERE id = %s", [chat["id"]])
        engine.commit()
        assert await _send("/delete_chat") == t("delete_chat")
        deleted_name = f"{chat['name']} ({DEFAULT_DATETIME.date().isoformat()})"
        assert await _press(telegram.buttons[0]) == t("delete_chat_confirm", chat=deleted_name)
        assert chat["name"] in await _send("/list_chats")
        confirm = telegram.buttons[0]
        assert await _press(confirm, chat_id=-100) == t("private_only")
        assert await _press(confirm) == t("delete_chat_done", chat=deleted_name)
        assert await _send("/list_chats") == t("no_chats")

    asyncio.run(_scenario())
