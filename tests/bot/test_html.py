import datetime as dt
import re

import pytest

from polarsen.bot.bot import _fmt_context, fmt_chats
from polarsen.bot.html import escape_html, sanitize_html, split_html, tg_len
from polarsen.bot.models import Chat, ChatUpload, SourcedEmbeddingResult


def _t(key: str, *args, **kwargs) -> str:
    templates = {"last_message": "last message", "list_chats_resp": "{chats}", "list_uploads_resp": "{uploads}"}
    template = templates.get(key, key)
    return template.format(*args, **kwargs) if (args or kwargs) else template


@pytest.mark.parametrize(
    "raw,expected",
    [
        pytest.param("<b>bold</b> and <i>italic</i>", "<b>bold</b> and <i>italic</i>", id="allowed-tags"),
        pytest.param("<script>x</script><i>", "&lt;script&gt;x&lt;/script&gt;&lt;i&gt;", id="script-and-unclosed"),
        pytest.param("<b>1 < 2</b>", "<b>1 &lt; 2</b>", id="less-than-inside-tag"),
        pytest.param("<b>Tom &amp; Jerry</b> &#x1F;", "<b>Tom &amp; Jerry</b> &#x1F;", id="valid-entities"),
        pytest.param("&#57311; &#0; &nbsp; A & B", "&amp;#57311; &amp;#0; &amp;nbsp; A &amp; B", id="invalid-entities"),
    ],
)
def test_sanitize_html(raw: str, expected: str):
    assert sanitize_html(raw) == expected


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        pytest.param("<b>short</b>", 20, ["<b>short</b>"], id="fits"),
        pytest.param("one two three", 8, ["one two ", "three"], id="word-boundary"),
        pytest.param("<b><i>one two</i></b>", 18, ["<b><i>one </i></b>", "<b><i>two</i></b>"], id="tags-reopened"),
        pytest.param("one <b>two</b>", 9, ["one ", "<b>two</b>"], id="no-empty-tag"),
        pytest.param("see http://x/?a=1&amp;b=2", 24, ["see ", "http://x/?a=1&amp;b=2"], id="link-kept-whole"),
        pytest.param("&amp;" * 500, 2000, ["&amp;" * 400, "&amp;" * 100], id="entity-kept-whole"),
        pytest.param("x" * 500, 400, ["x" * 400, "x" * 100], id="long-word"),
        pytest.param("🎉" * 500, 800, ["🎉" * 400, "🎉" * 100], id="emoji-counted-as-utf16"),
        pytest.param("word &#32;", 6, ["word "], id="no-blank-part"),
    ],
)
def test_split_html(text: str, limit: int, expected: list[str]):
    assert split_html(text, limit) == expected


def test_split_html_long_answer():
    text = sanitize_html("<blockquote>" + "<b>Tom & Jerry</b> 🎉 <code>a<b</code>\n" * 500 + "</blockquote>")
    parts = split_html(text, 4096)
    assert len(parts) > 1
    assert all(tg_len(part) <= 4096 and sanitize_html(part) == part for part in parts)
    assert re.sub(r"<[^>]+>", "", "".join(parts)) == re.sub(r"<[^>]+>", "", text)


@pytest.mark.parametrize(
    "has_ai_key,upload_age,shown,hidden",
    [
        pytest.param(True, dt.timedelta(days=1), ("chat_indexing", "upload_failed"), (), id="recent-failure"),
        pytest.param(True, dt.timedelta(days=8), ("chat_indexing",), ("upload_failed",), id="old-failure-hidden"),
        pytest.param(False, dt.timedelta(days=8), ("chat_needs_ai_key",), ("chat_indexing",), id="waiting-for-a-key"),
    ],
)
def test_fmt_chats_states(has_ai_key: bool, upload_age: dt.timedelta, shown: tuple[str, ...], hidden: tuple[str, ...]):
    chat: Chat = {"id": 1, "name": "Family", "cutoff_date": "2026-01-01", "state": "indexing"}
    upload: ChatUpload = {
        "file_id": 1,
        "filename": "result.json",
        "file_path": "1/file.json",
        "created_at": (dt.datetime.now(dt.UTC) - upload_age).isoformat(),
        "chat_type": "telegram",
        "processed_at": None,
        "status": "failed",
    }
    msg = fmt_chats(chats=[chat], uploads=[upload], t=_t, has_ai_key=has_ai_key) or ""
    assert all(label in msg for label in shown) and not any(label in msg for label in hidden)


def test_bot_formatters_escape_html():
    assert escape_html("<b>x</b>") == "&lt;b&gt;x&lt;/b&gt;"
    chats: list[Chat] = [{"id": 1, "name": "<script>x</script><i>", "cutoff_date": "2026-01-01", "state": "ready"}]
    uploads: list[ChatUpload] = [
        {
            "file_id": 1,
            "filename": "<img src=x>.json",
            "file_path": "1/file.json",
            "created_at": "2026-01-01T00:00:00Z",
            "chat_type": "telegram",
            "processed_at": None,
            "status": "pending",
        }
    ]
    msg = fmt_chats(chats=chats, uploads=uploads, t=_t)
    assert msg is not None and "&lt;script&gt;x&lt;/script&gt;&lt;i&gt;" in msg and "&lt;img src=x&gt;.json" in msg

    result: SourcedEmbeddingResult = {
        "title": "<b>t",
        "summary": "<script>s",
        "day": "2026-01-01",
        "distance": 0.1,
        "messages": [{"user": "<i>eve", "message": "a </b> & b", "sent_at": "2026-01-01T10:00:00"}],
    }
    (context,) = _fmt_context([result], _t)
    for escaped in ("&lt;b&gt;t", "&lt;script&gt;s", "&lt;i&gt;eve", "a &lt;/b&gt; &amp; b"):
        assert escaped in context


@pytest.mark.parametrize(
    "count,text,expected_parts,shown,truncated",
    [
        pytest.param(1, "x" * 5000, 1, 1, False, id="long-message-clipped"),
        pytest.param(12, "&" * 700, 3, 3, True, id="escaped-text-split-and-capped"),
        pytest.param(20, "🎉" * 700, 3, 6, True, id="emoji-counted-as-utf16"),
        pytest.param(10, "y" * 700, 2, 10, False, id="split-without-loss"),
    ],
)
def test_context_fits_telegram(count: int, text: str, expected_parts: int, shown: int, truncated: bool):
    result: SourcedEmbeddingResult = {
        "title": "t",
        "summary": "s",
        "day": "2026-01-01",
        "distance": 0.1,
        "messages": [{"user": None, "message": text, "sent_at": "2026-01-01T10:00:00"}] * count,
    }
    parts = _fmt_context([result], _t)
    assert len(parts) == expected_parts
    assert all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in parts)
    assert all(part.count("<b>") == part.count("</b>") for part in parts)
    assert sum(part.count("<b>unknown_sender</b>") for part in parts) == shown
    assert ("context_truncated" in parts[-1]) is truncated
