import datetime as dt
import io
import itertools
import logging
import time
import zipfile
from contextlib import nullcontext

import pytest

from polarsen.sources import whatsapp
from polarsen.sources.base import ArchiveError, ArchiveMessage
from polarsen.sources.whatsapp import WhatsAppSource

_NAME = "WhatsApp Chat with Trip.txt"
_MOMENTS = (dt.datetime(2024, 1, 5, 9, 7), dt.datetime(2024, 1, 25, 21, 5), dt.datetime(2024, 2, 3, 0, 30))
_ORDERS = {"dmy": ("{d}", "{m}", "{y}"), "mdy": ("{m}", "{d}", "{y}"), "ymd": ("{y}", "{m}", "{d}")}
_CLOCKS = {
    "24h": lambda t: f"{t.hour:02d}:{t.minute:02d}",
    "12h-PM": lambda t: f"{t.hour % 12 or 12}:{t.minute:02d}\u202f{'PM' if t.hour >= 12 else 'AM'}",
    "12h-p.m.": lambda t: f"{t.hour % 12 or 12}:{t.minute:02d} {'p.\u00a0m.' if t.hour >= 12 else 'a.\u00a0m.'}",
}


def _load(text: str | bytes, filename: str = _NAME) -> list[ArchiveMessage]:
    data = text if isinstance(text, bytes) else text.encode()
    (archive,) = WhatsAppSource().load(data, filename)
    return list(archive.messages)


def _export(platform: str, clock: str, order: str, sep: str, year_digits: int) -> str:
    lines = []
    for index, moment in enumerate(_MOMENTS):
        year = f"{moment.year}" if year_digits == 4 or order == "ymd" else f"{moment.year % 100:02d}"
        date = sep.join(_ORDERS[order]).format(d=f"{moment.day:02d}", m=moment.month, y=year)
        stamp = _CLOCKS[clock](moment)
        if platform == "ios":
            lines.append(
                f"[{date}, {stamp.replace(f':{moment.minute:02d}', f':{moment.minute:02d}:0{index}')}] Ann: m{index}"
            )
        else:
            lines.append(f"{date}, {stamp} - Ann: m{index}")
    return "\r\n".join(lines) + "\r\n"


@pytest.mark.parametrize(
    "platform,clock,order,sep,year_digits",
    [
        pytest.param(*combo, id="-".join(map(str, combo)))
        for combo in itertools.product(("ios", "android"), _CLOCKS, _ORDERS, ("/", ".", "-"), (2, 4))
    ],
)
def test_parsing_matrix(platform, clock, order, sep, year_digits):
    messages = _load(_export(platform, clock, order, sep, year_digits))
    assert [m.sent_at.replace(second=0) for m in messages] == list(_MOMENTS)
    assert [(m.sender_name, m.text) for m in messages] == [("Ann", "m0"), ("Ann", "m1"), ("Ann", "m2")]
    if platform == "ios":
        assert [m.sent_at.second for m in messages] == [0, 1, 2]


@pytest.mark.parametrize(
    "lines,expected,warns",
    [
        pytest.param(
            ["11/01/2024, 10:00 - A: x", "12/01/2024, 10:00 - A: y", "01/02/2024, 10:00 - A: z"],
            [(1, 11), (1, 12), (2, 1)],
            False,
            id="chronology-says-day-first",
        ),
        pytest.param(
            ["01/11/2024, 10:00 - A: x", "01/12/2024, 10:00 - A: y", "02/01/2024, 10:00 - A: z"],
            [(1, 11), (1, 12), (2, 1)],
            False,
            id="chronology-says-month-first",
        ),
        pytest.param(
            ["01/02/2024, 10:00 - A: x", "01/02/2024, 10:01 - A: y"],
            [(2, 1), (2, 1)],
            True,
            id="still-ambiguous-day-first-with-warning",
        ),
        pytest.param(
            ["01/02/2024, 10:00 - A: x", "01/03/2024, 10:00 - A: y", "01/04/2024, 10:00 - A: z"],
            [(1, 2), (1, 3), (1, 4)],
            False,
            id="shorter-period-decides",
        ),
        pytest.param(
            ["01/02/2024, 10:00 - A: x", "01/13/2024, 10:00 - A: y", "02/01/2024, 10:00 - A: z"],
            [(1, 2), (1, 13), (2, 1)],
            False,
            id="one-value-over-12-decides-for-all",
        ),
        pytest.param(
            ["13/01/2024, 10:00 - A: x", "14/01/2024, 10:00 - A: y", "01/15/2024, 10:00 - quoted: line"],
            [(1, 13), (1, 14)],
            False,
            id="never-mixed-minority-order-is-text",
        ),
    ],
)
def test_day_month_order(caplog, lines, expected, warns):
    with caplog.at_level(logging.WARNING):
        messages = _load("\n".join(lines))
    assert [(m.sent_at.month, m.sent_at.day) for m in messages] == expected
    assert any("ambiguous" in r.getMessage() for r in caplog.records) is warns


def test_lines_senders_and_placeholders():
    text = "\n".join(
        [
            "\ufeff12/01/2024, 10:00 - Messages and calls are end-to-end encrypted. Only people in this chat can read them.",
            "12/01/2024, 10:01 - Ann added Bob",
            '12/01/2024, 10:01 - Ann changed the group name to "Trip: Rome"',
            "12/01/2024, 10:02 - \u202a+33 6 12 34 56 78\u202c: see: http://example.org at 10:30",
            "second line",
            "",
            "12/04/2024 is the date",
            "12/01/2024, 10:03 - Team: Blue: one",
            "12/01/2024, 10:03 - Team: Blue: two",
            "12/01/2024, 10:03 - Team: Blue: three",
            "12/01/2024, 10:04 - Ann: <Media omitted>",
            "12/01/2024, 10:04 - Ann: <Médias omis>",
            "12/01/2024, 10:05 - Ann: \u200eIMG-20240112-WA0001.jpg (file attached)",
            "the caption",
            "12/01/2024, 10:05 - Ann: IMG-20240112-WA0002.jpg (Datei angehängt)",
            "12/01/2024, 10:06 - Ann: This message was deleted",
            "12/01/2024, 10:06 - Ann: Ce message a été supprimé.",
            "12/01/2024, 10:07 - Ann: see report.pdf (final)",
            "12/01/2024, 10:08 - Ann: fixed typo <This message was edited>",
            "12/01/2024, 10:09 - Ann: ",
            "12/01/2024, 10:10 - Ann: \u200e+33 6 12 34",
            "12/01/2024, 10:11 - Ann: \u200fمرحبا",
            "12/01/2024, 10:12 - Ann: \u200eAnn is typing words",
        ]
    )
    assert [(m.sender_name, m.text) for m in _load(text)] == [
        ("+33 6 12 34 56 78", "see: http://example.org at 10:30\nsecond line\n\n12/04/2024 is the date"),
        ("Team: Blue", "one"),
        ("Team: Blue", "two"),
        ("Team: Blue", "three"),
        ("Ann", "the caption"),
        ("Ann", "see report.pdf (final)"),
        ("Ann", "fixed typo"),
        ("Ann", "+33 6 12 34"),
        ("Ann", "مرحبا"),
        ("Ann", "Ann is typing words"),
    ]

    ios = "\n".join(
        [
            "[12/01/2024, 10:00:00] Trip: \u200eMessages and calls are end-to-end encrypted.",
            "[12/01/2024, 10:00:05] Ann: \u200eAnn created group “Trip”",
            "\u200e[12/01/2024, 10:01:00] Ann: \u200eimage omitted",
            "\u200e[12/01/2024, 10:02:00] Ann: \u200e<attached: 00000002-PHOTO-2024-01-12-10-02-00.jpg>",
            "[12/01/2024, 10:03:00] Ann: look at this \u200e<attached: 00000003-PHOTO-2024-01-12-10-03-00.jpg>",
            "[12/01/2024, 10:04:00] Ann: \u200eThis message was deleted.",
            "[12/01/2024, 10:05:00] Ann: hello \u200e<This message was edited>",
            "[12/01/2024, 10:05:06] Ann: \u200e<attached: 1-PHOTO.jpg>",
            "Call \u200e+33 6 12",
            "[12/01/2024, 10:05:08] Ann: \u200e+33 6 99",
            "[12/01/2024, 10:05:09] Ann: \u200fمرحبا",
            "[12/01/2024, 10:05:10] Ann: \u200etwo lines",
            "of words",
            "[12/01/2024, 10:05:11] Ann: \u200eAnn left",
            "[12/01/2024, 10:06:00 PM] ~\u202fBob: bye",
        ]
    )
    assert [(m.sender_name, m.text, m.sent_at.hour) for m in _load(ios)] == [
        ("Ann", "look at this", 10),
        ("Ann", "hello", 10),
        ("Ann", "Call \u200e+33 6 12", 10),
        ("Ann", "+33 6 99", 10),
        ("Ann", "مرحبا", 10),
        ("Ann", "two lines\nof words", 10),
        ("~\u202fBob", "bye", 22),
    ]


_HI = "12/01/2024, 10:00 - Ann: hi"
_AGENDA = "12/05/24, 14:00 meeting - Room B: laptop"


@pytest.mark.parametrize(
    "lines,expected",
    [
        pytest.param(
            [_HI, _AGENDA, _AGENDA],
            [("Ann", f"hi\n{_AGENDA}\n{_AGENDA}")],
            id="unknown-marker-below-threshold-is-text",
        ),
        pytest.param(
            [_HI, "12/01/2024, 11:00 - agenda", "bring snacks"],
            [("Ann", "hi\n12/01/2024, 11:00 - agenda\nbring snacks")],
            id="senderless-multi-line-is-text",
        ),
        pytest.param([_HI, "12/01/2024, 11:00 - Ann left", ""], [("Ann", "hi")], id="system-line-dropped"),
        pytest.param(
            [_HI, '12/01/2024, 10:01 - Bo "Junior" Jones: yo'],
            [("Ann", "hi"), ('Bo "Junior" Jones', "yo")],
            id="one-off-sender-with-quoted-nickname",
        ),
        pytest.param(
            [_HI, "12/01/2024, 10:01 - Sam 6'2\": yo"],
            [("Ann", "hi"), ("Sam 6'2\"", "yo")],
            id="one-off-sender-with-one-quote",
        ),
        pytest.param(
            [_HI, '12/01/2024, 10:01 - Ann changed the subject to "Trip: 2024"'],
            [("Ann", "hi")],
            id="subject-change-dropped",
        ),
    ],
)
def test_line_attribution(lines, expected):
    assert [(m.sender_name, m.text) for m in _load("\n".join(lines))] == expected


def test_reimport_keeps_codes():
    older = [
        "12/01/2024, 10:01 - Ann: ok",
        "12/01/2024, 10:01 - Ann: ok",
        "12/01/2024, 10:01 - Bob: ok",
        "12/01/2024, 10:02 - Bob: <Media omitted>",
        "12/01/2024, 10:03 - Bob: <Media omitted>",
        "look",
    ]
    newer = [*older, "13/01/2024, 08:00 - Ann: ok", "14/01/2024, 08:00 - Bob: new"]
    old_codes = [m.code for m in _load("\n".join(older))]
    new_codes = [m.code for m in _load("\n".join(newer))]
    assert len(old_codes) == 4 and len(set(new_codes)) == 6
    assert new_codes[:4] == old_codes
    assert all(len(code) < 100 for code in new_codes)

    # The same chat exported with media names the files instead of omitting them
    with_media = list(newer)
    with_media[3] = "12/01/2024, 10:02 - Bob: \u200eIMG-20240112-WA0001.jpg (file attached)"
    with_media[4] = "12/01/2024, 10:03 - Bob: \u200eIMG-20240112-WA0002.jpg (file attached)"
    assert [m.code for m in _load("\n".join(with_media))] == new_codes
    # iOS adds seconds: the code only keeps the minute
    assert _load("[12/01/2024, 10:01:42] Ann: ok")[0].code == old_codes[0]


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


_CHAT = b"[13/01/2024, 10:00:00] Ann: hello\n[14/01/2024, 10:00:00] Bob: hi\n"


def test_zip_with_media():
    data = _zip({"00000002-PHOTO.jpg": b"\xff\xd8" * 50, "notes.txt": b"shared document", "_chat.txt": _CHAT})
    source = WhatsAppSource()
    (ref,) = source.list_chats(data, "WhatsApp Chat - Trip.zip")
    assert (ref.code, ref.name) == ("trip", "Trip")
    (archive,) = source.load(data, "WhatsApp Chat - Trip.zip", codes={"trip"})
    assert [m.text for m in archive.messages] == ["hello", "hi"]
    assert list(source.load(data, "WhatsApp Chat - Trip.zip", codes={"other"})) == []
    # Android zips keep the chat name on the inner file
    android = _zip({"WhatsApp Chat with Rome.txt": _CHAT, "IMG-1.jpg": b"x"})
    assert source.list_chats(android, "upload.zip")[0].name == "Rome"


_OTHER = b"[13/01/2024, 10:00:00] Eve: attached\n"
_ROME = "WhatsApp Chat with Rome.txt"


@pytest.mark.parametrize(
    "members,filename,expectation",
    [
        pytest.param(
            {"_chat.txt": _OTHER, _ROME: _CHAT}, "WhatsApp Chat with Rome.zip", nullcontext(), id="attached-chat-txt"
        ),
        pytest.param(
            {"WhatsApp Chat with Al.txt": _OTHER, _ROME: _CHAT},
            "WhatsApp Chat with Rome.zip",
            nullcontext(),
            id="outer-name-decides",
        ),
        pytest.param(
            {"_chat.txt": _CHAT, "WhatsApp Chat with Work.txt": _OTHER},
            "WhatsApp Chat - Rome.zip",
            pytest.raises(ArchiveError, match="several text files"),
            id="attached-transcript-of-another-chat",
        ),
        pytest.param({"old/_chat.txt": _OTHER, "_chat.txt": _CHAT}, "Trip.zip", nullcontext(), id="shallowest"),
        pytest.param(
            {"WhatsApp Chat with Al.txt": _OTHER, _ROME: _CHAT},
            "Trip.zip",
            pytest.raises(ArchiveError, match="several text files"),
            id="two-transcripts",
        ),
        pytest.param(
            {"a.txt": _OTHER, "chat notes.txt": _CHAT},
            "Trip.zip",
            pytest.raises(ArchiveError, match="several text files"),
            id="two-unnamed-texts",
        ),
    ],
)
def test_zip_transcript(members, filename, expectation):
    with expectation:
        assert [m.text for m in _load(_zip(members), filename)] == ["hello", "hi"]


@pytest.mark.parametrize(
    "data,filename,expectation",
    [
        pytest.param(
            b"just some notes\nwithout any date\n",
            _NAME,
            pytest.raises(ArchiveError, match="No WhatsApp"),
            id="not-a-chat",
        ),
        pytest.param(b"", _NAME, pytest.raises(ArchiveError, match="empty"), id="empty"),
        pytest.param(b" \n\n", _NAME, pytest.raises(ArchiveError, match="empty"), id="blank"),
        pytest.param(
            "12/01/2024, 10:00 - Ann: déjà\n".encode("latin-1"),
            _NAME,
            pytest.raises(ArchiveError, match="UTF-8"),
            id="latin-1",
        ),
        pytest.param("12/01/2024, 10:00 - Ann: déjà\n".encode("utf-16"), _NAME, nullcontext(), id="utf-16-with-bom"),
        pytest.param(
            b"12/01/2024, 10:00 - Ann added Bob\n",
            _NAME,
            pytest.raises(ArchiveError, match="no text"),
            id="only-system-lines",
        ),
        pytest.param(
            b"12/01/2024, 10:00 xyz - Ann: hi\n",
            _NAME,
            pytest.raises(ArchiveError, match="time format in this WhatsApp export$"),
            id="unknown-am-pm",
        ),
        pytest.param(
            b"12/01/2024, 10:00 - Ann: hi\n"
            + b"12/01/2024, 10:01 xyz - Bob: yo\n12/01/2024, 10:02 XYZ - Bob: yo\n" * 2,
            _NAME,
            pytest.raises(ArchiveError, match="time format"),
            id="repeated-unknown-marker-after-a-valid-header",
        ),
        pytest.param(
            b"12/01/2024, 10:00 - Ann: hi\n"
            + b"".join(b"12/01/2024, 10:01 x%c - Bob: yo\n" % letter for letter in b"abc"),
            _NAME,
            pytest.raises(ArchiveError, match="time format"),
            id="too-many-unknown-markers",
        ),
        pytest.param(
            b"12/01/2024, 10:00 - Ann: hi\n"
            + b"".join(b"[12/01/2024, 10:01:00 x%c] Bob: yo\n" % letter for letter in b"abc"),
            _NAME,
            nullcontext(),
            id="unknown-markers-quoted-from-another-layout",
        ),
        pytest.param(
            b"12/01/2024, 10:00 - Ann: hi\n" * 4,
            _NAME,
            pytest.raises(ArchiveError, match="more than 3 messages"),
            id="too-many-messages",
        ),
        pytest.param(
            _CHAT + b"\n" * 20, _NAME, pytest.raises(ArchiveError, match="more than 20 lines"), id="too-many-lines"
        ),
        pytest.param(
            b"PK\x03\x04 not really a zip",
            "WhatsApp Chat - T.zip",
            pytest.raises(ArchiveError, match="ZIP"),
            id="broken-zip",
        ),
        pytest.param(
            _zip({"a.jpg": b"x"}),
            "WhatsApp Chat - T.zip",
            pytest.raises(ArchiveError, match="no WhatsApp"),
            id="zip-without-chat",
        ),
        pytest.param(
            _zip({"_chat.txt": b"[13/01/2024, 10:00:00] Ann: " + b"a" * (2 * 1024 * 1024)}),
            "WhatsApp Chat - T.zip",
            pytest.raises(ArchiveError, match="larger than"),
            id="zip-bomb-text",
        ),
        pytest.param(
            _zip({f"{i}.jpg": b"" for i in range(60)} | {"_chat.txt": _CHAT}),
            "WhatsApp Chat - T.zip",
            pytest.raises(ArchiveError, match="more than"),
            id="zip-bomb-entries",
        ),
        pytest.param(
            _zip({"../../etc/_chat.txt": _CHAT}), "WhatsApp Chat - T.zip", nullcontext(), id="zip-path-is-never-a-path"
        ),
        pytest.param(_CHAT, "_chat.txt", pytest.raises(ArchiveError, match="chat name"), id="name-not-recognised"),
    ],
)
def test_bad_files(monkeypatch, data, filename, expectation):
    monkeypatch.setattr(whatsapp, "MAX_TEXT_BYTES", 1024 * 1024)
    monkeypatch.setattr(whatsapp, "MAX_ZIP_ENTRIES", 50)
    monkeypatch.setattr(whatsapp, "MAX_MESSAGES", 3)
    monkeypatch.setattr(whatsapp, "MAX_LINES", 20)
    monkeypatch.setattr(whatsapp, "_MAX_UNKNOWN_MARKERS", 2)
    with expectation:
        assert _load(data, filename)


@pytest.mark.parametrize(
    "filename,inner,expected",
    [
        pytest.param("WhatsApp Chat with Trip.txt", None, ("trip", "Trip"), id="android-en"),
        pytest.param("WhatsApp Chat - Trip.zip", None, ("trip", "Trip"), id="ios-en"),
        pytest.param("WhatsApp Chat with Trip (1).txt", None, ("trip", "Trip"), id="phone-copy"),
        pytest.param("WhatsApp Chat - Trip(2) (1).zip", None, ("trip", "Trip"), id="phone-copy-twice"),
        pytest.param("WhatsApp_Chat_with_Trip.txt", None, ("trip", "Trip"), id="underscores"),
        pytest.param("Discussion WhatsApp avec Élodie Martin.txt", None, ("élodie martin", "Élodie Martin"), id="fr"),
        pytest.param("Chat de WhatsApp con Ana.txt", None, ("ana", "Ana"), id="es"),
        pytest.param("WhatsApp Chat mit Jörg.txt", None, ("jörg", "Jörg"), id="de"),
        pytest.param("Conversa do WhatsApp com Rui.txt", None, ("rui", "Rui"), id="pt"),
        pytest.param("Chat WhatsApp con Lia.txt", None, ("lia", "Lia"), id="it"),
        pytest.param("Чат WhatsApp с контактом Аня.txt", None, ("аня", "Аня"), id="ru"),
        pytest.param(
            "/tmp/x/WhatsApp Chat with Trip 2024.txt", None, ("trip 2024", "Trip 2024"), id="directories-dropped"
        ),
        pytest.param("family.txt", None, ("family", "family"), id="renamed-file-keeps-its-name"),
        pytest.param("WhatsApp Chat with " + "x" * 150 + ".txt", None, None, id="long-name-code-under-100"),
        pytest.param("WhatsApp Chat with Alex.zip", "WhatsApp Chat with Alex.txt", ("alex", "Alex"), id="zip-android"),
        pytest.param(
            "WhatsApp Chat with Alex (1).zip", "WhatsApp Chat with Alex.txt", ("alex", "Alex"), id="zip-android-copy"
        ),
        pytest.param("WhatsApp Chat with Alex.txt", None, ("alex", "Alex"), id="txt-android-same-code"),
        pytest.param("Alex Work.zip", "WhatsApp Chat with Alex.txt", ("alex work", "Alex Work"), id="zip-renamed-wins"),
        pytest.param("Alex Work.zip", "_chat.txt", ("alex work", "Alex Work"), id="zip-renamed-ios"),
        pytest.param("archive (2).zip", "WhatsApp Chat with Alex.txt", ("alex", "Alex"), id="zip-generic-uses-inner"),
        pytest.param("WhatsApp Chat.zip", "WhatsApp Chat with Alex.txt", ("alex", "Alex"), id="zip-bare-uses-inner"),
        pytest.param("download.zip", "_chat.txt", ArchiveError, id="zip-both-generic-rejected"),
        pytest.param("_chat (3).txt", None, ArchiveError, id="generic-name-rejected"),
        pytest.param("WhatsApp Chat with .txt", None, ArchiveError, id="empty-name-rejected"),
    ],
)
def test_chat_name(filename, inner, expected):
    data = _CHAT if inner is None else _zip({inner: _CHAT, "IMG-1.jpg": b"x"})
    if expected is ArchiveError:
        with pytest.raises(ArchiveError, match="chat name"):
            WhatsAppSource().list_chats(data, filename)
        return
    (ref,) = WhatsAppSource().list_chats(data, filename)
    assert len(ref.code) < 100
    if expected is not None:
        assert (ref.code, ref.name) == expected


def test_parser_stays_fast():
    start = time.perf_counter()
    lines = [
        f"{1 + i % 28:02d}/{1 + i // 4000:02d}/2024, {i % 24:02d}:{i % 60:02d} - User {i % 7}: message {i}\nmore"
        for i in range(40_000)
    ]
    assert len(_load("\n".join(lines))) == 40_000
    # One 8 MB line that looks like a header, a tag and an attachment all the way
    nasty = "12/01/2024, 10:00 - A: x " + "\u200e<12/01/2024, 10:00 - x.jpg (" * 250_000
    assert len(_load(f"12/01/2024, 10:00 - A: hi\n{nasty}\n" + "1" * 1_000_000)) == 2
    assert WhatsAppSource().list_chats(_CHAT, "x" + " (1)" * 20_000 + ".txt")
    assert time.perf_counter() - start < 5
