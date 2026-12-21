import pytest

from polarsen.bot.bot import _fmt_summaries, fmt_chats
from polarsen.bot.html import escape_html, sanitize_html
from polarsen.bot.models import Chat, ChatUpload, EmbeddingResult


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


def test_bot_formatters_escape_html():
    assert escape_html("<b>x</b>") == "&lt;b&gt;x&lt;/b&gt;"
    chats: list[Chat] = [{"id": 1, "name": "<script>x</script><i>", "cutoff_date": "2026-01-01"}]
    uploads: list[ChatUpload] = [
        {
            "file_id": 1,
            "filename": "<img src=x>.json",
            "file_path": "1/file.json",
            "created_at": "2026-01-01T00:00:00",
            "chat_type": "telegram",
            "processed_at": None,
        }
    ]
    msg = fmt_chats(chats=chats, uploads=uploads, t=_t)
    assert msg is not None and "&lt;script&gt;x&lt;/script&gt;&lt;i&gt;" in msg and "&lt;img src=x&gt;.json" in msg

    summaries: list[EmbeddingResult] = [{"title": "<b>t", "summary": "<script>s", "day": "2026-01-01", "distance": 0.1}]
    summary_msg = _fmt_summaries(summaries)
    assert "&lt;b&gt;t" in summary_msg and "&lt;script&gt;s" in summary_msg
