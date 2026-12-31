import time

import pytest

from polarsen.slack_bot.mrkdwn import SLACK_TEXT_LIMIT, split_text, to_mrkdwn, unescape


@pytest.mark.parametrize(
    "markdown,expected",
    [
        pytest.param("a & b", "a &amp; b", id="ampersand"),
        pytest.param("<!channel> <@U123> <!here>", "&lt;!channel&gt; &lt;@U123&gt; &lt;!here&gt;", id="mentions"),
        pytest.param(
            "<https://evil.example|https://bank.example>",
            "&lt;https://evil.example|https://bank.example&gt;",
            id="disguised-slack-link",
        ),
        pytest.param(
            "[your bank](https://evil.example/a?b=1&c=2)",
            "your bank (https://evil.example/a?b=1&amp;c=2)",
            id="markdown-link-shows-target",
        ),
        pytest.param("[https://ok.example](https://ok.example)", "https://ok.example", id="bare-link"),
        pytest.param("**bold** and *italic* and ~~gone~~", "*bold* and _italic_ and ~gone~", id="emphasis"),
        pytest.param("# Title\n- one\n* two", "*Title*\n• one\n• two", id="heading-and-bullets"),
        pytest.param("> quoted <b>", "> quoted &lt;b&gt;", id="quote"),
        pytest.param("2 * 3 * 4", "2 * 3 * 4", id="arithmetic-untouched"),
        pytest.param("`count` - 1", "`count` - 1", id="dash-after-code-is-not-a-bullet"),
        pytest.param("- `retries` - how many", "• `retries` - how many", id="bullet-then-code"),
        pytest.param("**`a`** and **`b`**", "*`a`* and *`b`*", id="bold-code"),
        pytest.param("https://h.example/a__b__c", "https://h.example/a__b__c", id="url-kept-verbatim"),
        pytest.param("**https://h.example/a**, ok", "*https://h.example/a*, ok", id="bold-url"),
        pytest.param(
            "see https://h.example/*a*?x=1&y=<2>", "see https://h.example/*a*?x=1&amp;y=&lt;2&gt;", id="url-escaped"
        ),
        pytest.param(
            "AIRFLOW__CORE__EXECUTOR and __bold__", "AIRFLOW__CORE__EXECUTOR and *bold*", id="double-underscore"
        ),
        pytest.param("`a`\ue0000\ue001 **b\ue002", "`a`0 **b", id="markers-cannot-be-forged"),
        pytest.param(
            "`a < **b**` then\n```\n<@U1> **x**\n```", "`a &lt; **b**` then\n```\n&lt;@U1&gt; **x**\n```", id="code"
        ),
    ],
)
def test_to_mrkdwn(markdown: str, expected: str):
    assert to_mrkdwn(markdown) == expected


@pytest.mark.parametrize(
    "text,limit,expected_chunks",
    [
        pytest.param("short", 100, ["short"], id="fits"),
        pytest.param("", 100, [], id="empty"),
        pytest.param("x" * 100 + "\n\n" + "y" * 100, 150, ["x" * 100, "y" * 100], id="paragraph"),
        pytest.param("a" * 60 + " " + "b" * 60 + " " + "c" * 60, 150, ["a" * 60 + " " + "b" * 60, "c" * 60], id="word"),
        pytest.param("z" * 230, 100, ["z" * 92, "z" * 92, "z" * 46], id="hard-cut"),
        pytest.param("y" * 90 + "&amp;" + "y" * 20, 100, ["y" * 90, "&amp;" + "y" * 20], id="entity-kept-whole"),
        pytest.param(
            "z" * 90 + "```" + "c" * 20 + "```", 100, ["z" * 90, "```" + "c" * 20 + "```"], id="fence-kept-whole"
        ),
        pytest.param(
            "```\n" + "x" * 87 + "``` then prose",
            100,
            ["```\n" + "x" * 87 + "\n```", " then prose"],
            id="ended-block-not-reopened",
        ),
        pytest.param(
            "```\n" + "\n".join(["line"] * 30) + "\n```",
            100,
            None,
            id="code-block-reopened",
        ),
    ],
)
def test_split_text(text: str, limit: int, expected_chunks: list[str] | None):
    chunks = split_text(text, limit)
    assert all(0 < len(chunk) <= limit for chunk in chunks)
    if expected_chunks is not None:
        assert chunks == expected_chunks
        return
    assert len(chunks) > 1
    assert all(chunk.startswith("```") and chunk.endswith("```") for chunk in chunks)
    assert sum(chunk.count("line") for chunk in chunks) == 30


def test_long_answer_is_split_within_slack_limit():
    answer = to_mrkdwn("\n\n".join(f"Paragraph {i} about <@U{i}> & co. " + " ".join(["word"] * 80) for i in range(40)))
    chunks = split_text(answer)
    assert len(chunks) > 1 and all(len(chunk) <= SLACK_TEXT_LIMIT for chunk in chunks)
    assert "\n\n".join(chunks) == answer and "<" not in answer


def test_unescape_received_text():
    assert unescape("is a &lt; b &amp;&amp; c &amp;lt; d? <https://x.example|x.example> <@U1>") == (
        "is a < b && c &lt; d? https://x.example @U1"
    )


def test_to_mrkdwn_stays_linear_on_hostile_text():
    hostile = "\n".join(pattern * 20_000 for pattern in ("[", "*a", "**a", "__a", "~~a", "`", "```x", "[a](", "# "))
    started = time.perf_counter()
    assert len(to_mrkdwn(hostile)) >= len(hostile) - 200_000
    assert time.perf_counter() - started < 5
