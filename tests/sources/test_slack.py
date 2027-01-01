import datetime as dt
import time
import tracemalloc
from contextlib import nullcontext

import pytest

from polarsen.sources import ChatChoiceError, choose_chats
from polarsen.sources import slack
from polarsen.sources.base import ArchiveError, ChatRef
from polarsen.sources.slack import SlackSource
from tests.data.slack import SLACK_USERS, gen_slack_export, make_zip, slack_message

TS = "1704103200.000100"


def _load_one(message: dict[str, object]) -> list[tuple[str, str, str | None]]:
    """Import one message of #general and return (sender, text, reply code) of what was kept."""
    files = {
        "users.json": SLACK_USERS,
        "channels.json": [{"id": "C1", "name": "general"}, {"id": "C2", "name": "random"}],
        "general/2024-01-01.json": [message],
    }
    (archive,) = SlackSource().load(make_zip(files), "export.zip", codes=["C1"])
    return [(m.sender_name, m.text, m.reply_to_code) for m in archive.messages]


@pytest.mark.parametrize(
    "message,expected",
    [
        pytest.param(slack_message(TS, "hello"), [("ali", "hello", None)], id="display-name-first"),
        pytest.param(slack_message(TS, "hello", user="U2"), [("Bob Stone", "hello", None)], id="real-name-fallback"),
        pytest.param(
            slack_message(TS, "hi <@U2> and <@U9|zoe>, see <#C2|random> or <#C2>"),
            [("ali", "hi @Bob Stone and @zoe, see #random or #random", None)],
            id="user-and-channel-mentions",
        ),
        pytest.param(
            slack_message(TS, "<!here> <!channel|channel> <!subteam^S1|@ops> <!subteam^S2>"),
            [("ali", "@here @channel @ops @group", None)],
            id="broadcasts-and-groups",
        ),
        pytest.param(
            slack_message(TS, "<https://a.test/x|docs> <https://a.test/y> <mailto:a@b.test|a@b.test>"),
            [("ali", "docs (https://a.test/x) https://a.test/y a@b.test", None)],
            id="links",
        ),
        pytest.param(
            slack_message(
                TS,
                "<https://www.a.test/x/|a.test/x> <https://a.test/long/path?q=1&amp;r=2|a.test/long…> "
                "<https://a.test/long/path/end|a.test/…/end> <https://b.test/a.test|a.test> <https://a.test/xy|a.test/x>",
            ),
            [
                (
                    "ali",
                    "https://www.a.test/x/ https://a.test/long/path?q=1&r=2 "
                    "https://a.test/long/path/end a.test (https://b.test/a.test) a.test/x (https://a.test/xy)",
                    None,
                )
            ],
            id="shortened-links-written-once",
        ),
        pytest.param(
            slack_message(TS, "a &lt;b&gt; &amp;amp; <!date^1704103200^{date}|Jan 1st>"),
            [("ali", "a <b> &amp; Jan 1st", None)],
            id="entities-decoded-once",
        ),
        pytest.param(
            slack_message("1704103260.000200", "reply", thread_ts=TS), [("ali", "reply", TS)], id="thread-reply"
        ),
        pytest.param(slack_message(TS, "parent", thread_ts=TS), [("ali", "parent", None)], id="thread-parent"),
        pytest.param(
            {
                "type": "message",
                "subtype": "bot_message",
                "bot_id": "B1",
                "username": "deploy",
                "text": "done",
                "ts": TS,
            },
            [("deploy", "done", None)],
            id="bot-message",
        ),
        pytest.param(
            slack_message(TS, "", attachments=[{"title": "Build", "text": "passed <@U2>", "fallback": "ignored"}]),
            [("ali", "Build\npassed @Bob Stone", None)],
            id="attachment-text",
        ),
        pytest.param(
            slack_message(
                TS,
                "",
                blocks=[
                    {
                        "type": "rich_text",
                        "elements": [
                            {
                                "type": "rich_text_section",
                                "elements": [
                                    {"type": "text", "text": "ping "},
                                    {"type": "user", "user_id": "U2"},
                                    {"type": "emoji", "name": "wave"},
                                ],
                            }
                        ],
                    },
                    {"type": "section", "text": {"type": "mrkdwn", "text": "see <#C2>"}},
                ],
            ),
            [("ali", "ping @Bob Stone:wave:\nsee #random", None)],
            id="block-text",
        ),
        pytest.param(
            slack_message(TS, "", files=[{"name": "plan.pdf", "title": "Plan"}]),
            [("ali", "[file: Plan]", None)],
            id="file-without-text",
        ),
        pytest.param(slack_message(TS, "<@U2> has joined", subtype="channel_join"), [], id="join-skipped"),
        pytest.param(slack_message(TS, "edited", subtype="message_changed"), [], id="edit-record-skipped"),
        pytest.param(slack_message(TS, ""), [], id="empty-skipped"),
        pytest.param(
            slack_message(TS, "&amp;" * 10_000 + "<@U2> end"),
            [("ali", "&" * 10_000 + "@Bob Stone end", None)],
            id="entities-count-once-decoded",
        ),
        pytest.param(slack_message(TS, "x" * 50_000), [("ali", "x" * 40_000, None)], id="capped-at-slack-limit"),
    ],
)
def test_slack_message_parsing(message, expected):
    assert _load_one(message) == expected


def _in_folder(files: dict[str, object]) -> dict[str, object]:
    return {f"export/{name}": content for name, content in files.items()}


def _slackdump(files: dict[str, object], attachments: dict[str, object]) -> dict[str, object]:
    """Same layout as written by slackdump: #random is in no reference file and files sit next to the messages."""
    channels = [{"id": "C1", "name": "general", "members": ["U1", "U2"]}]
    extra = {"ts": "1704103300.000400", "thread_ts": "1704103300.000400", "reply_count": 0, "team": "T1"}
    random = [{"type": "message", "user": "U1", "text": "Coffee?", "files": [{"id": "F1", "name": "cup.jpg"}], **extra}]
    return {**files, "channels.json": channels, "random/2024-01-01.json": random, **attachments}


GENERAL = ChatRef("C1", "general")
DM = ChatRef("D1", "ali, Bob Stone")
TWO_GENERAL = [{"id": "C1", "name": "general"}, {"id": "C2", "name": "general"}]


@pytest.mark.parametrize(
    "files,expected_chats,random_code",
    [
        pytest.param(
            _in_folder(gen_slack_export()), [GENERAL, ChatRef("C2", "random"), DM], "C2", id="slack-zipped-folder"
        ),
        pytest.param(
            _slackdump(
                gen_slack_export(),
                {"random/attachments/F1-cup.jpg": b"\xff", "general/attachments/F2-2024-01-09.json": b"{"},
            ),
            [GENERAL, DM, ChatRef("random", "random", stable_code=False)],
            "random",
            id="slackdump-standard",
        ),
        pytest.param(
            _slackdump(
                gen_slack_export({"groups.json": b"null", "general/2024-01-04.json": b"null"}),
                {
                    "__uploads/F1/cup.jpg": b"\xff",
                    "__uploads/F2/2024-01-09.json": b"{",
                    "__uploads/2024-01-09.json": b"{",
                },
            ),
            [GENERAL, DM, ChatRef("random", "random", stable_code=False)],
            "random",
            id="slackdump-mattermost",
        ),
        pytest.param(
            {
                **{name.replace("random/", "C2/"): content for name, content in gen_slack_export().items()},
                "channels.json": TWO_GENERAL,
            },
            [GENERAL, ChatRef("C2", "general"), DM],
            "C2",
            id="folder-named-by-id-wins-over-a-shared-name",
        ),
    ],
)
def test_slack_export_layout(files, expected_chats, random_code):
    """Channels and DMs are listed by id, DMs named after their members, timestamps read as UTC."""
    data = make_zip(files)
    source = SlackSource()
    assert source.list_chats(data, "export.zip") == expected_chats
    archives = {a.ref.code: a for a in source.load(data, "export.zip", codes={"C1", "D1", random_code})}
    assert set(archives) == {"C1", "D1", random_code}
    general = list(archives["C1"].messages)
    assert [m.code for m in general] == ["1704103200.000100", "1704103260.000200", "1704189600.000300"]
    assert general[0].sent_at == dt.datetime(2024, 1, 1, 10, 0, 0, 100, tzinfo=dt.UTC)
    assert general[1].reply_to_code == general[0].code
    assert [(m.text, m.reply_to_code) for m in archives[random_code].messages] == [("Coffee?", None)]


TOKEN = "xoxe-1234567890-AbCdEf"
FILE_URL = f"https://files.slack.com/files-pri/T1-F1/plan.pdf?t={TOKEN}"


@pytest.mark.parametrize(
    "message,expected_text",
    [
        pytest.param(
            slack_message(TS, f"see <{FILE_URL}|the plan> or {FILE_URL}&amp;x=1 (token {TOKEN})"),
            "see the plan (https://files.slack.com/files-pri/T1-F1/plan.pdf) or "
            "https://files.slack.com/files-pri/T1-F1/plan.pdf (token [redacted])",
            id="links-in-text",
        ),
        pytest.param(
            slack_message(TS, f"<https://files.slack.com/a.png?origin_team=T1&amp;t={TOKEN}&amp;dl=1|a.png>"),
            "a.png (https://files.slack.com/a.png)",
            id="token-in-the-middle-of-the-query",
        ),
        pytest.param(
            slack_message(TS, "", attachments=[{"title": "Plan", "text": f"<{FILE_URL}>", "image_url": FILE_URL}]),
            "Plan\nhttps://files.slack.com/files-pri/T1-F1/plan.pdf",
            id="attachment",
        ),
        pytest.param(
            slack_message(TS, "", files=[{"name": "plan.pdf", "url_private": FILE_URL, "permalink": FILE_URL}]),
            "[file: plan.pdf]",
            id="file",
        ),
        pytest.param(
            slack_message(
                TS,
                "",
                blocks=[
                    {"type": "rich_text", "elements": [{"type": "link", "url": f"https://other.test/a?t={TOKEN}"}]}
                ],
            ),
            "https://other.test/a?t=[redacted]",
            id="block-link-on-another-host",
        ),
    ],
)
def test_slack_file_tokens_are_never_kept(message, expected_text, caplog):
    """The token slackdump -export-token puts in file links reaches no stored message, log or error."""
    # Sent after every other message of #general
    files = gen_slack_export({"general/2024-01-05.json": [{**message, "ts": "1704450000.000900"}]})
    with caplog.at_level("DEBUG"):
        (archive,) = SlackSource().load(make_zip(files), "export.zip", codes=["C1"])
        broken = {**files, "general/2024-01-06.json": [{"type": "message", "text": FILE_URL, "files": [FILE_URL]}]}
        with pytest.raises(ArchiveError) as error:
            list(SlackSource().load(make_zip(broken), "export.zip", codes=["C1"]))
    messages = list(archive.messages)
    assert messages[-1].text == expected_text
    assert not any(TOKEN in str(m) for m in messages)
    assert TOKEN not in str(error.value) and TOKEN not in caplog.text


def test_slack_folder_of_two_channels_belongs_to_neither():
    folders = ("C0123456789/2024-01-01.json", "TEAM-OPS/2024-01-01.json")
    files = gen_slack_export({"channels.json": TWO_GENERAL, **dict.fromkeys(folders, [])})
    refs = SlackSource().list_chats(make_zip(files), "export.zip")
    assert refs == [
        ChatRef("C0123456789", "C0123456789"),
        DM,
        ChatRef("TEAM-OPS", "TEAM-OPS", stable_code=False),
        ChatRef("general", "general", stable_code=False),
        ChatRef("random", "random", stable_code=False),
    ]


def test_slack_reply_to_a_reply_is_unlinked():
    codes = [f"1704103200.00000{i}" for i in range(4)]
    chain = [slack_message(code, "hi", thread_ts=parent) for code, parent in zip(codes, [codes[0], *codes])]
    export = make_zip(gen_slack_export({"C9/2024-01-01.json": chain}))
    (archive,) = SlackSource().load(export, "export.zip", codes=["C9"])
    assert [m.reply_to_code for m in archive.messages] == [None, codes[0], None, None]


def test_slack_repeated_names_are_not_expanded(monkeypatch):
    """A long name repeated in a message or a member list costs no more memory than what is kept of it."""
    files = {
        "users.json": [{"id": "U", "profile": {"display_name": "n" * 200}}],
        "dms.json": [{"id": "D1", "members": ["U"] * 200_000}],
        "D1/2024-01-01.json": [slack_message(TS, "<@U>" * 200_000, user="U")],
    }
    data = make_zip(files)
    tracemalloc.start()
    try:
        (archive,) = SlackSource().load(data, "export.zip")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(archive.ref.name) == slack.MAX_NAME_LENGTH
    assert [len(m.text) for m in archive.messages] == [slack.MAX_TEXT_LENGTH]
    # Written out, each would take 40 MB
    assert peak < 25_000_000, f"{peak:,}"
    monkeypatch.setattr(slack, "MAX_CHAT_CHARS", slack.MAX_TEXT_LENGTH - 1)
    with pytest.raises(ArchiveError, match="too large"):
        list(SlackSource().load(data, "export.zip"))


def _bomb() -> bytes:
    return make_zip({"users.json": b"[" + b" " * (slack.MAX_ENTRY_BYTES + 1) + b"]", "channels.json": []})


@pytest.mark.parametrize(
    "data,error",
    [
        pytest.param(lambda: b'{"not": "a zip"}', "not a readable ZIP", id="not-a-zip"),
        pytest.param(lambda: make_zip(gen_slack_export())[:-40], "not a readable ZIP", id="truncated-zip"),
        pytest.param(_bomb, "too large once uncompressed", id="zip-bomb"),
        pytest.param(
            lambda: make_zip({"channels.json": [], "general/2024-01-01.json": []}),
            "users.json is missing",
            id="missing-users-json",
        ),
        pytest.param(
            lambda: make_zip(gen_slack_export({"general/2024-01-03.json": b"[{"})),
            "'general/2024-01-03.json' is not valid JSON",
            id="broken-day-file-is-reported",
        ),
        pytest.param(
            lambda: make_zip(gen_slack_export({"general/2024-01-03.json": [{"type": "message", "text": "no ts"}]})),
            "no valid 'ts'",
            id="message-without-ts-is-reported",
        ),
    ],
)
def test_slack_unreadable_export(data, error):
    with pytest.raises(ArchiveError, match=error):
        list(SlackSource().load(data(), "export.zip"))


def test_slack_entry_caps_ignore_attachments(monkeypatch):
    """Attachments do not count towards the day-file cap; the cap on all entries still bounds the ZIP."""
    attachments = {f"general/attachments/F{i}-photo.jpg": b"" for i in range(20)}
    source = SlackSource()
    monkeypatch.setattr(slack, "MAX_ENTRIES", 4)
    assert len(source.list_chats(make_zip(gen_slack_export(attachments)), "export.zip")) == 3
    monkeypatch.setattr(slack, "MAX_ENTRIES", 3)
    with pytest.raises(ArchiveError, match="more than 3 day files"):
        source.list_chats(make_zip(gen_slack_export()), "export.zip")
    monkeypatch.setattr(slack, "MAX_ZIP_ENTRIES", 10)
    with pytest.raises(ArchiveError, match="more than 10 files"):
        source.list_chats(make_zip(gen_slack_export(attachments)), "export.zip")


def test_slack_message_full_of_links_stays_fast():
    """Link clean-up is linear: this took minutes when each link rescanned the rest of the text."""
    start = time.perf_counter()
    ((_, text, _),) = _load_one(slack_message(TS, "https://a.slack.com/" * 50_000))
    assert len(text) == slack.MAX_TEXT_LENGTH
    assert time.perf_counter() - start < 5


REFS = [ChatRef("C1", "general"), ChatRef("C2", "Random"), ChatRef("D1", "ali, Bob"), ChatRef("D2", "ali, Bob")]


@pytest.mark.parametrize(
    "refs,choices,expected",
    [
        pytest.param(REFS, None, pytest.raises(ChatChoiceError, match="holds 4 conversations"), id="choice-required"),
        pytest.param(REFS[:1], None, nullcontext(["C1"]), id="single-conversation-needs-no-choice"),
        pytest.param(REFS, ["#RANDOM", "c1"], nullcontext(["C1", "C2"]), id="name-or-code-case-insensitive"),
        pytest.param(REFS, ["general", "*"], nullcontext(["C1", "C2", "D1", "D2"]), id="star-is-all"),
        pytest.param(
            REFS, ["nope"], pytest.raises(ChatChoiceError, match="No conversation named 'nope'"), id="unknown"
        ),
        pytest.param(
            REFS, ["ali, bob"], pytest.raises(ChatChoiceError, match="use their exact code"), id="ambiguous-name"
        ),
        pytest.param([ChatRef("Ca", "a"), ChatRef("ca", "b")], ["Ca"], nullcontext(["Ca"]), id="exact-code-first"),
        pytest.param(
            [ChatRef("Ca", "a"), ChatRef("ca", "b")],
            ["CA"],
            pytest.raises(ChatChoiceError, match="Several conversations match 'CA'"),
            id="ambiguous-code",
        ),
        pytest.param([], ["*"], pytest.raises(ArchiveError, match="no conversation"), id="empty-export"),
    ],
)
def test_choose_chats(refs, choices, expected):
    with expected as codes:
        assert choose_chats(refs, choices) == codes
