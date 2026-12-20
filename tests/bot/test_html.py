import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from telegram import Update
from telegram.ext import ContextTypes

from polarsen.bot.bot import _fmt_summaries, fmt_chats
from polarsen.bot.html import escape_html, sanitize_html
from polarsen.bot.models import Chat, ChatUpload, EmbeddingResult

_TRANSLATIONS = {
    "last_message": "last message",
    "list_chats_resp": "{chats}",
    "list_uploads_resp": "{uploads}",
}


def _t(key: str, *args, **kwargs) -> str:
    template = _TRANSLATIONS.get(key, key)
    return template.format(*args, **kwargs) if (args or kwargs) else template


@pytest.mark.parametrize(
    "raw,expected",
    [
        pytest.param("<b>bold</b> and <i>italic</i>", "<b>bold</b> and <i>italic</i>", id="allowed-tags"),
        pytest.param("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;", id="script-escaped"),
        pytest.param("quoted <i>", "quoted &lt;i&gt;", id="unclosed-tag"),
        pytest.param("<b><script>x</script></b>", "<b>&lt;script&gt;x&lt;/script&gt;</b>", id="nested-disallowed"),
        pytest.param("<b>Tom &amp; Jerry</b>", "<b>Tom &amp; Jerry</b>", id="valid-entity"),
        pytest.param("&lt;script&gt;", "&lt;script&gt;", id="already-escaped-entity"),
        pytest.param("&#123; and &#x1F;", "&#123; and &#x1F;", id="numeric-entities"),
        pytest.param("&#57311; &#0; &#x110000;", "&amp;#57311; &amp;#0; &amp;#x110000;", id="invalid-codepoints"),
        pytest.param("<b>1 < 2</b>", "<b>1 &lt; 2</b>", id="less-than-inside-allowed-tag"),
        pytest.param("Tom & Jerry &nbsp;", "Tom &amp; Jerry &amp;nbsp;", id="raw-amp-and-unknown-entity"),
    ],
)
def test_sanitize_html(raw: str, expected: str):
    assert sanitize_html(raw) == expected


def test_escape_html_and_bot_formatters():
    assert escape_html("<b>x</b>") == "&lt;b&gt;x&lt;/b&gt;"

    chats: list[Chat] = [{"id": 1, "name": "<script>alert(1)</script><i>", "cutoff_date": "2026-01-01"}]
    uploads: list[ChatUpload] = [
        {
            "file_id": 1,
            "filename": "<img src=x onerror=alert(1)>.json",
            "file_path": "1/file.json",
            "created_at": "2026-01-01T00:00:00",
            "chat_type": "telegram",
            "processed_at": None,
        }
    ]
    msg = fmt_chats(chats=chats, uploads=uploads, t=_t)
    assert msg is not None
    assert "<script>" not in msg and "<img" not in msg
    assert "&lt;script&gt;alert(1)&lt;/script&gt;&lt;i&gt;" in msg
    assert "&lt;img src=x onerror=alert(1)&gt;.json" in msg

    summaries: list[EmbeddingResult] = [
        {"title": "<script>x</script>", "summary": "<i>hi", "day": "2026-01-01", "distance": 0.1}
    ]
    summary_msg = _fmt_summaries(summaries)
    assert "&lt;script&gt;x&lt;/script&gt;" in summary_msg
    assert "&lt;i&gt;hi" in summary_msg


def test_handle_message_sanitizes_model_answer(monkeypatch: pytest.MonkeyPatch):
    from polarsen.bot import bot as bot_module

    user = bot_module.User(telegram_id=1)
    user.id = 1
    user.selected_chat_id = 1
    user.selected_model = "mistral-small-latest"
    user.api_keys = {"mistral": "key"}

    async def fake_load_user(_):
        return user

    async def fake_ask_question(**_):
        return {"response": "<b>ok</b><script>alert(1)</script>", "question_id": 1, "results": []}

    monkeypatch.setattr(bot_module.User, "load_user", fake_load_user)
    monkeypatch.setattr(bot_module, "ask_question", fake_ask_question)

    sent: dict[str, str] = {}

    class Message:
        text = "question"

        async def reply_html(self, text: str, reply_markup=None):
            sent["html"] = text

    update = cast(Update, SimpleNamespace(effective_user=SimpleNamespace(id=1), message=Message()))
    context = cast(ContextTypes.DEFAULT_TYPE, None)
    asyncio.run(bot_module.handle_message(update, context))
    assert sent["html"] == "<b>ok</b>&lt;script&gt;alert(1)&lt;/script&gt;"
