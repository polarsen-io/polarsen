import datetime as dt
import hashlib
import io
import re
import unicodedata
import zipfile
import zlib
from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import NamedTuple

from polarsen.logs import logs
from polarsen.sources.base import ArchiveError, ArchiveMessage, ChatExport, ChatRef

__all__ = ("MAX_TEXT_BYTES", "MAX_ZIP_ENTRIES", "WhatsAppSource")

# WhatsApp publishes no format specification: the shapes below follow the open-source parsers
# Pustur/whatsapp-chat-parser, lucasrodes/whatstk, joweich/chat-miner, mlomb/chat-analytics,
# gesiscss/WhatsR and starkdmi/whats_json.

MAX_TEXT_BYTES = 64 * 1024 * 1024
MAX_ZIP_ENTRIES = 25_000
# Bound the memory a file of tiny messages or empty lines can take
MAX_MESSAGES = 500_000
MAX_LINES = 5_000_000
# File systems stop at 255: a longer name is hostile
_MAX_NAME_CHARS = 255
# Lines sharing an unknown time marker before they are a time format and not quoted text
_MIN_UNKNOWN_HEADERS = 3
# A time format has a handful of markers: an export with more is refused
_MAX_UNKNOWN_MARKERS = 1_000

_ZIP_MAGIC = b"PK\x03\x04"
_ZIP_ENTRY_MAGIC = b"PK\x01\x02"
_INVISIBLE = "\u200e\u200f\ufeff\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
_EDGES = _INVISIBLE + " \t\r\n\u00a0\u202f"
_MARKS = ("\u200e", "\u200f")

# Every quantifier is bounded and the pattern is anchored, so a very long line costs nothing
_HEADER_RE = re.compile(
    r"""
    [\u200e\u200f\ufeff\u202a-\u202e]{0,8}
    (?P<bracket>\[)?
    (?P<a>\d{1,4})[\u200f ]?[./\-][\u200f ]?(?P<b>\d{1,2})[\u200f ]?[./\-][\u200f ]?(?P<c>\d{1,4})\.?
    [,\u060c]?[ \u00a0\u202f]{1,2}
    (?P<pre>[^\d\[\]:\n]{0,20}?)
    (?P<hour>\d{1,2})[:.](?P<minute>\d{2})(?:[:.](?P<second>\d{2}))?
    (?:[ \u00a0\u202f]?(?P<post>[^\d\[\]:\n]{1,20}?))??
    (?:(?P<close>\])(?:[ \u00a0\u202f]|$)|[ \u00a0\u202f]-[ \u00a0\u202f])
    """,
    re.VERBOSE,
)
_MARKER_NOISE = str.maketrans("", "", " .,\u060c\u00a0\u202f\u200e\u200f")
_AM = frozenset(
    "am ص πμ fm дп dop ap pg sa לפ׳ 午前 上午 오전 पू de öö vorm morgens matin damanhã damadrugada inthemorning "
    "sabah 凌晨 早上 清晨 öğledenönce".split()
)
_PM = frozenset(
    "pm م μμ em пп odp ip ptg ch אח׳ 午後 下午 오후 अ du ös nachm mittags abends midi après-midi soir datarde "
    "intheafternoon intheevening 中午 öğledensonra akşamüstü akşam".split()
)
# Day periods that span midnight: 12 and the small hours are AM, the evening is PM
_NIGHT = frozenset("nachts nuit danoite atnight gece 晚上".split())
_NO_MARKER = frozenset(("", "klo", "kl", "à", "um", "г"))

# iOS writes U+200E before each attachment and edit marker
_IOS_TAG_STARTS = ("\u200e<", "\u200f<")
_MAX_TAG_CHARS = 300
_ANDROID_ATTACHMENT_RE = re.compile(
    r"(?P<mark>[\u200e\u200f])?[^\n]{1,255}\.[A-Za-z0-9]{2,5} ?\((?P<phrase>[^()\n]{3,40})\)"
)
_ATTACHED = frozenset(
    s.casefold()
    for s in (
        "file attached",
        "Datei angehängt",
        "fichier joint",
        "archivo adjunto",
        "archivo adjuntado",
        "file allegato",
        "arquivo anexado",
        "ficheiro anexado",
        "bestand bijgevoegd",
        "файл добавлен",
        "файл вкладено",
        "dosya ekli",
        "załączony plik",
        "bifogad fil",
        "file terlampir",
        "फ़ाइल अटैच की गई",
        "添付ファイル",
        "파일 첨부됨",
        "文件附件",
        "附件檔案",
        "الملف مرفق",
        "קובץ מצורף",
        "fișier atașat",
        "soubor byl přiložen",
        "fájl csatolva",
        "liitetiedosto",
        "vedlagt fil",
        "fil vedhæftet",
        "tệp đính kèm",
    )
)
_OMITTED = frozenset(
    s.casefold()
    for s in (
        "media omitted",
        "image omitted",
        "video omitted",
        "audio omitted",
        "document omitted",
        "GIF omitted",
        "sticker omitted",
        "Contact card omitted",
        "video note omitted",
        "View once voice message omitted",
        "media weggelaat",
        "تم استبعاد الوسائط",
        "media buraxıldı",
        "Media çıxarılmışdır",
        "Без файл",
        "মিডিয়া বাদ দেওয়া হয়েছে",
        "fitxers multimèdia omesos",
        "Mitjans omesos",
        "média vynechány",
        "Média vynechána",
        "medier udeladt",
        "Mediefil udeladt",
        "medien ausgeschlossen",
        "Medien weggelassen",
        "Sprachnachricht zum einmaligen Anhören vom Export ausgeschlossen",
        "αρχείο παραλήφθηκε",
        "Εξαίρεση πολυμέσων",
        "multimedia omitido",
        "Archivo omitido",
        "Se omitió el mensaje de voz de reproducción única.",
        "meedia välja jäetud",
        "Meedia ära jäetud",
        "رسانه حذف شد",
        "media jätettiin pois",
        "Media jätetty pois",
        "médias omis",
        "Fichier omis",
        "Message vocal à écoute unique omis",
        "मीडिया के बिना",
        "medijski zapis izostavljen",
        "média elhagyva",
        "Hiányzó médiafájl",
        "media tidak disertakan",
        "media omessi",
        "Media omesso",
        "Il messaggio vocale visualizzabile una volta è stato omesso",
        "המדיה לא נכללה",
        "מדיה הושמטה",
        "メディアなし",
        "メディアは含まれていません",
        "미디어 파일 제외됨",
        "미디어 파일을 생략한 대화내용",
        "medija praleista",
        "nav iekļauta multivide",
        "Bez multivides",
        "media dikecualikan",
        "Media disingkirkan",
        "media utelatt",
        "Uten vedlegg",
        "media weggelaten",
        "Spraakbericht voor eenmalige weergave weggelaten",
        "pominięto multimedia",
        "pliki pominięto",
        "ficheiro não revelado",
        "Mídia omitida",
        "Mídia oculta",
        "Mensagem de voz de reprodução única omitida",
        "conținut media omis",
        "без медиафайлов",
        "Файл пропущен",
        "Médiá vynechané",
        "datoteke izpuščene",
        "Medij izpuščen",
        "media u hoq",
        "медији су изостављени",
        "media utelämnat",
        "Media har utelämnats",
        "media hazijajumuishwa",
        "ไฟล์สื่อถูกลบ",
        "สื่อถูกลบ",
        "medya dahil edilmedi",
        "Medya atlanmış",
        "медіа пропущено",
        "میڈیا چھوڑ دیا گیا",
        "fayl o‘tkazib yuborildi",
        "bỏ qua tệp phương tiện",
        "Bỏ qua Media",
        "忽略多媒體檔",
        "省略多媒体文件",
        "省略影音内容",
    )
)
_DELETED = frozenset(
    s.casefold()
    for s in (
        "This message was deleted",
        "You deleted this message",
        "Diese Nachricht wurde gelöscht",
        "Du hast diese Nachricht gelöscht",
        "Ce message a été supprimé",
        "Vous avez supprimé ce message",
        "Se eliminó este mensaje",
        "Eliminaste este mensaje",
        "Questo messaggio è stato eliminato",
        "Hai eliminato questo messaggio",
        "Mensagem apagada",
        "Esta mensagem foi eliminada",
        "Eliminou esta mensagem",
        "Dit bericht is verwijderd",
        "Je hebt dit bericht verwijderd",
        "Данное сообщение удалено",
        "Вы удалили данное сообщение",
        "Це повідомлення було видалено",
        "Ви видалили це повідомлення",
        "Bu mesaj silindi",
        "Bu mesajı sildiniz",
        "Ta wiadomość została usunięta",
        "Usunąłeś(-ęłaś) tę wiadomość",
        "Detta meddelandet raderades",
        "Du raderade detta meddelande",
        "Det här meddelandet raderades",
        "Du raderade det här meddelandet",
        "Pesan ini dihapus",
        "Pesan ini telah dihapus",
        "Anda menghapus pesan ini",
        "यह मैसेज डिलीट कर दिया गया है",
        "आपने यह मैसेज डिलीट किया",
        "このメッセージは削除されました",
        "このメッセージを削除しました",
        "이 메시지는 삭제되었습니다",
        "이 메시지를 삭제했습니다",
        "这条消息已删除",
        "你已删除这条消息",
        "这条消息已被删除",
        "此訊息已刪除",
        "你已刪除此訊息",
        "تم حذف هذه الرسالة",
        "لقد حذفت أنت هذه الرسالة",
        "ההודעה הזו נמחקה",
        "מחקת את ההודעה הזו",
    )
)
_EDITED = tuple(
    s.casefold()
    for s in (
        "<This message was edited>",
        "<Diese Nachricht wurde bearbeitet.>",
        "<Ce message a été modifié>",
        "<Se editó este mensaje.>",
        "<Questo messaggio è stato modificato>",
        "<Mensagem editada>",
        "<Esta mensagem foi editada>",
        "<Dit bericht is bewerkt>",
        "<Сообщение изменено>",
        "<Bu mesaj düzenlendi>",
        "<Ta wiadomość była edytowana>",
        "<このメッセージは編集されました>",
        "<这条消息已经过编辑>",
    )
)

# Longest first, so "с контактом" wins over "с"
_NAME_PREFIXES = tuple(
    s.casefold()
    for s in (
        "Чат WhatsApp с контактом ",
        "Chat WhatsApp s uživatelem ",
        "Discussion WhatsApp avec ",
        "Conversa no WhatsApp com ",
        "Conversa do WhatsApp com ",
        "Chat de WhatsApp con ",
        "WhatsApp Chat with ",
        "WhatsApp-Chat mit ",
        "WhatsApp-chat met ",
        "WhatsApp Chat mit ",
        "Chat WhatsApp con ",
        "WhatsApp Chat - ",
        "Чат WhatsApp с ",
    )
)
_GENERIC_STEMS = frozenset(
    "chat|whatsapp|whatsapp chat|whatsapp-chat|export|archive|download|downloads|upload|file|document|data|untitled|"
    "result|new folder|compressed".split("|")
) | {""}
_COPY_SUFFIX_RE = re.compile(r"\s*\(\d{1,4}\)$")
_SPACES_RE = re.compile(r"\s+")
_QUOTES = frozenset('"“”„«»')
_SEVERAL_TEXTS = "The ZIP holds several text files: send the chat's .txt on its own"
_MAX_SENDER_CHARS = 100
_MAX_COLON_PREFIX_CHARS = 40


class _Head(NamedTuple):
    bracket: bool
    year_first: bool
    a: int
    b: int
    c: int
    hour: int
    minute: int
    second: int
    period: str | None
    rest: str
    line: str


class _UnknownHead(NamedTuple):
    """A header-shaped line whose time marker is not known."""

    bracket: bool
    year_first: bool
    marker: str
    rest: str


class _Entry(NamedTuple):
    sent_at: dt.datetime
    sender: str
    text: str


def _period(marker: str) -> str | None:
    """Classify an AM/PM marker: "am", "pm", "night", "" when there is none, None when unknown."""
    key = marker.casefold().translate(_MARKER_NOISE)
    if key in _NO_MARKER:
        return ""
    if key in _AM:
        return "am"
    if key in _PM:
        return "pm"
    if key in _NIGHT:
        return "night"
    return None


def _parse_header(line: str) -> _Head | _UnknownHead | None:
    """Return the header of a message line, with a known time marker or not, or None for other lines."""
    match = _HEADER_RE.match(line)
    if match is None:
        return None
    bracket = match["bracket"] is not None
    if bracket != (match["close"] is not None):
        return None
    a_digits = match["a"]
    a, b, c = int(a_digits), int(match["b"]), int(match["c"])
    year_first = len(a_digits) == 4 or a > 31
    periods = [_period(match["pre"]), _period(match["post"] or "")]
    if None in periods:
        marker = (match["pre"] + (match["post"] or "")).strip().casefold()
        return _UnknownHead(bracket, year_first, marker, line[match.end() :])
    return _Head(
        bracket=bracket,
        year_first=year_first,
        a=a,
        b=b,
        c=c,
        hour=int(match["hour"]),
        minute=int(match["minute"]),
        second=int(match["second"] or 0),
        period=periods[0] or periods[1] or None,
        rest=line[match.end() :],
        line=line,
    )


def _descents(dates: list[tuple[int, int, int]]) -> int:
    return sum(1 for prev, cur in zip(dates, dates[1:]) if cur < prev)


def _is_day_first(heads: list[_Head]) -> bool:
    """Infer the day/month order for the file: a value over 12, chronology, the shorter period, else day first."""
    first_over = sum(1 for h in heads if h.a > 12)
    second_over = sum(1 for h in heads if h.b > 12)
    if first_over or second_over:
        return first_over >= second_over
    day_first = _descents([(h.c, h.b, h.a) for h in heads])
    month_first = _descents([(h.c, h.a, h.b) for h in heads])
    if day_first != month_first:
        return day_first < month_first
    day_span, month_span = _span_days(heads, day_first=True), _span_days(heads, day_first=False)
    if day_span == month_span:
        logs.warning("WhatsApp export: day/month order is ambiguous, assuming day first")
    return day_span <= month_span


def _span_days(heads: list[_Head], *, day_first: bool) -> int:
    # A day or month of 0 gives no date
    dates = [date for head in heads if (date := _to_datetime(head, day_first)) is not None]
    return (max(dates).date() - min(dates).date()).days if dates else 0


def _to_datetime(head: _Head, day_first: bool) -> dt.datetime | None:
    if head.year_first:
        year, month, day = head.a, head.b, head.c
    elif day_first:
        day, month, year = head.a, head.b, head.c
    else:
        month, day, year = head.a, head.b, head.c
    if year < 100:
        year += 2000
    hour = head.hour
    if head.period is not None and 1 <= hour <= 12:
        is_pm = head.period == "pm" or (head.period == "night" and 6 <= hour <= 11)
        hour = hour % 12 + (12 if is_pm else 0)
    try:
        # Naive local time, like the Telegram import: the export carries no time zone
        return dt.datetime(year, month, day, hour, head.minute, head.second)
    except ValueError:
        return None


def _strip_ios_tags(text: str) -> tuple[str, bool]:
    """Remove the marked `<attached: file>` and `<edited>` tags iOS writes at either end of a message."""
    start, end = 0, len(text)
    while text.startswith(_IOS_TAG_STARTS, start):
        close = text.find(">", start + 2, start + _MAX_TAG_CHARS)
        if close < 0 or "\n" in text[start:close] or "<" in text[start + 2 : close]:
            break
        start = close + 1
        while start < end and text[start] in " \t\r\n":
            start += 1
    while end > start and text[end - 1] == ">":
        opening = text.rfind("<", max(start, end - _MAX_TAG_CHARS), end)
        if opening <= start or text[opening - 1] not in _MARKS or "\n" in text[opening:end]:
            break
        end = opening - 1
        while end > start and text[end - 1] in " \t\r\n":
            end -= 1
    return text[start:end], (start, end) != (0, len(text))


def _clean_text(raw: str, system_mark: str | None) -> str | None:
    """Drop media, deleted and edited placeholders; None when nothing a person wrote is left."""
    text = raw.strip(" \t\r\n")
    first, _, caption = text.partition("\n")
    first = first.strip(" \t\r")
    attachment = _ANDROID_ATTACHMENT_RE.fullmatch(first) if len(first) < 400 else None
    is_attachment = attachment is not None and (
        attachment["phrase"].strip().casefold() in _ATTACHED or (system_mark is None and attachment["mark"] is not None)
    )
    if is_attachment or first.strip(_EDGES).strip("<>").strip().casefold() in _OMITTED:
        text = caption
    elif system_mark is not None:
        text, tagged = _strip_ios_tags(text)
        # iOS writes its mark before placeholders and system lines, which are one line of prose.
        # People's words can start with a mark too (a pasted number, right-to-left text): when in doubt, keep.
        if not tagged and text[:1] == system_mark and "\n" not in text and text.lstrip(_EDGES)[:1].isalpha():
            return None

    text = text.strip(_EDGES)
    tail = text[-80:].casefold()
    for marker in _EDITED:
        if tail.endswith(marker):
            text = text[: -len(marker)].strip(_EDGES)
            break
    if not text or text.rstrip(".。").casefold() in _DELETED:
        return None
    return text


def _split_sender(rest: str) -> tuple[str, str] | None:
    """Split `Name: text` at the first colon followed by a space or a line end; None for system lines."""
    first_line, newline, more = rest.partition("\n")
    index = first_line.find(": ")
    if index < 0:
        if not first_line.rstrip().endswith(":"):
            return None
        index = first_line.rstrip().rindex(":")
    sender = first_line[:index].strip(_EDGES)
    if not sender or len(sender) > _MAX_SENDER_CHARS:
        return None
    return sender, first_line[index + 2 :] + newline + more


def _has_odd_quotes(text: str) -> bool:
    return sum(c in _QUOTES for c in text) % 2 == 1


def _merge_colon_names(entries: list[_Entry]) -> list[_Entry]:
    """Rebuild sender names holding ": ": every message of such a sender starts with the same prefix."""
    prefixes: dict[str, str | None] = {}
    counts: Counter[str] = Counter()
    for entry in entries:
        counts[entry.sender] += 1
        if prefixes.get(entry.sender, "") is None:
            continue
        head, sep, _ = entry.text.partition(": ")
        prefix = head if sep and "\n" not in head and len(head) <= _MAX_COLON_PREFIX_CHARS else None
        prefixes[entry.sender] = prefix if prefixes.get(entry.sender, prefix) == prefix else None
    renamed = {s: p for s, p in prefixes.items() if p is not None and counts[s] >= 3}
    if not renamed:
        return entries
    return [
        _Entry(e.sent_at, f"{e.sender}: {renamed[e.sender]}", e.text[len(renamed[e.sender]) + 2 :].strip(_EDGES))
        if e.sender in renamed
        else e
        for e in entries
    ]


def _short_code(value: str, limit: int = 90) -> str:
    if len(value) < limit:
        return value
    return f"{value[:60]}#{hashlib.sha256(value.encode()).hexdigest()[:16]}"


def _decode(raw: bytes) -> str:
    if not raw.strip():
        raise ArchiveError("The file is empty")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig"
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        raise ArchiveError("The file is not UTF-8 text, so it is not a WhatsApp chat export") from None


def _add_entry(entries: list[_Entry], message: tuple[dt.datetime, list[str]] | None, system_mark: str | None) -> None:
    if message is None:
        return
    split = _split_sender("\n".join(message[1]))
    if split is None:
        return
    cleaned = _clean_text(split[1], system_mark)
    if cleaned is not None:
        entries.append(_Entry(message[0], split[0], cleaned))


def _parse_messages(text: str) -> list[ArchiveMessage]:
    """Parse the export text into messages, in chronological order."""
    if text.count("\n") > MAX_LINES:
        raise ArchiveError(f"The chat holds more than {MAX_LINES} lines")
    groups: list[tuple[_Head, list[str]]] = []  # each header with the lines that follow it
    unknown: Counter[tuple[tuple[bool, bool], str]] = Counter()
    has_unknown = False
    style: tuple[bool, bool] | None = None
    for line in text.split("\n"):
        line = line.removesuffix("\r")
        head = _parse_header(line)
        if isinstance(head, _UnknownHead):
            has_unknown = True
            layout = (head.bracket, head.year_first)
            if style in (None, layout) and _split_sender(head.rest) is not None:
                unknown[layout, head.marker] += 1
                if len(unknown) > _MAX_UNKNOWN_MARKERS:
                    raise ArchiveError("Unrecognised time format in this WhatsApp export")
        elif head is not None:
            # One export has one layout: a header in another layout is quoted text
            style = style or (head.bracket, head.year_first)
            if style == (head.bracket, head.year_first):
                if len(groups) >= MAX_MESSAGES:
                    raise ArchiveError(f"The chat holds more than {MAX_MESSAGES} messages")
                groups.append((head, []))
                continue
        if groups:
            groups[-1][1].append(line)

    repeated = any(layout == style and count >= _MIN_UNKNOWN_HEADERS for (layout, _), count in unknown.items())
    if repeated or (not groups and has_unknown):
        raise ArchiveError("Unrecognised time format in this WhatsApp export")
    if not groups:
        raise ArchiveError("No WhatsApp message found: send the .txt or .zip made by “Export chat”")

    heads = [head for head, _ in groups]
    system_mark: str | None = None
    if heads[0].bracket:
        # Only iOS marks its own lines: U+200E, or U+200F on a right-to-left phone (seen before tags and dates)
        rtl = text.count("\u200f<") + text.count("\n\u200f[")
        system_mark = "\u200f" if rtl > text.count("\u200e<") + text.count("\n\u200e[") else "\u200e"
    day_first = heads[0].year_first or _is_day_first(heads)
    del heads

    entries: list[_Entry] = []
    message: tuple[dt.datetime, list[str]] | None = None  # the last line with a sender
    tail: list[str] | None = None  # where stray lines go; None after a system line
    groups.reverse()
    while groups:  # popped so each group is freed once read
        head, more = groups.pop()
        sent_at = _to_datetime(head, day_first)
        if sent_at is None:
            if tail is not None:
                tail.extend((head.line, *more))
        elif _split_sender(head.rest) is not None:
            _add_entry(entries, message, system_mark)
            tail = [head.rest, *more]
            message = sent_at, tail
        elif message is not None and any(line.strip() for line in more):
            # System lines are one line: this is a dated line quoted inside a message
            tail = message[1]
            tail.extend((head.line, *more))
        else:
            tail = None
    _add_entry(entries, message, system_mark)

    # A system line holding ": " cuts a quoted name in two: a one-off sender with an odd quote, and so its text
    senders = Counter(entry.sender for entry in entries)
    entries = [
        e for e in entries if senders[e.sender] > 1 or not (_has_odd_quotes(e.sender) and _has_odd_quotes(e.text))
    ]
    entries = _merge_colon_names(entries)

    seen: Counter[tuple[dt.datetime, str]] = Counter()
    messages: list[ArchiveMessage] = []
    for entry in entries:
        if not entry.text:
            continue
        # Hashing "sender: text" keeps the code stable wherever the sender name was split
        minute = entry.sent_at.replace(second=0)
        body = f"{entry.sender}: {entry.text}"
        occurrence = seen[(minute, body)]
        seen[(minute, body)] += 1
        digest = hashlib.sha256(f"{minute.isoformat()}\x1f{body}".encode()).hexdigest()[:32]
        messages.append(
            ArchiveMessage(
                code=f"{digest}-{occurrence}",
                sent_at=entry.sent_at,
                sender_code=_short_code(entry.sender),
                sender_name=entry.sender,
                text=entry.text,
            )
        )
    messages.sort(key=lambda m: m.sent_at)
    return messages


def _stem(filename: str) -> str:
    """File name without directories, extension and the "(1)" a phone adds to a copy."""
    stem = filename.replace("\\", "/").rsplit("/", 1)[-1].strip(_EDGES)
    if stem[-4:].casefold() in (".txt", ".zip"):
        stem = stem[:-4]
    # Cut before the quadratic suffix loop below
    stem = unicodedata.normalize("NFC", stem[:_MAX_NAME_CHARS])
    while (stripped := _COPY_SUFFIX_RE.sub("", stem)) != stem:
        stem = stripped
    if " " not in stem:
        stem = stem.replace("_", " ")
    return _SPACES_RE.sub(" ", stem).strip()


def _recognised_name(stem: str) -> str | None:
    folded = stem.casefold()
    for prefix in _NAME_PREFIXES:
        if folded.startswith(prefix) and len(stem) > len(prefix):
            return stem[len(prefix) :].strip()
    return None


def _is_generic(stem: str) -> bool:
    folded = stem.casefold()
    return folded in _GENERIC_STEMS or f"{folded} " in _NAME_PREFIXES


def _chat_ref(filenames: list[str]) -> ChatRef:
    """Name the chat after the first file name that is not generic, so renaming the export renames the chat."""
    stem = next((s for s in map(_stem, filenames) if not _is_generic(s)), None)
    name = (_recognised_name(stem) or stem) if stem is not None else None
    if name is None:
        raise ArchiveError(
            "The chat name is missing from the file name: keep the name WhatsApp gave the export, "
            "or rename it “WhatsApp Chat - <name>.txt”"
        )
    code = _SPACES_RE.sub(" ", unicodedata.normalize("NFKC", name).casefold()).strip()
    return ChatRef(code=_short_code(code), name=name[:200], stable_code=False)


def _shallowest(members: list[zipfile.ZipInfo]) -> zipfile.ZipInfo:
    best = min(members, key=lambda i: i.filename.count("/"))
    if sum(i.filename.count("/") == best.filename.count("/") for i in members) > 1:
        raise ArchiveError(_SEVERAL_TEXTS)
    return best


def _pick_transcript(texts: list[zipfile.ZipInfo], filename: str) -> zipfile.ZipInfo:
    """Pick the chat among the .txt members: attachments can be text files too, even one named _chat.txt."""
    outer = _stem(filename)
    if same := [i for i in texts if _stem(i.filename) == outer]:
        return _shallowest(same)
    recognised = [i for i in texts if _recognised_name(_stem(i.filename)) is not None]
    ios = [i for i in texts if i.filename.rsplit("/", 1)[-1].casefold() == "_chat.txt"]
    if ios and not recognised:
        return _shallowest(ios)
    candidates = recognised + ios or texts
    if len(candidates) > 1:
        raise ArchiveError(_SEVERAL_TEXTS)
    return candidates[0]


def _read_zip(data: bytes, filename: str) -> tuple[bytes, str]:
    """Return the chat text held in an export ZIP, and its name, without extracting anything else."""
    # Counted in the raw bytes: the entry count in the ZIP header can lie
    if data.count(_ZIP_ENTRY_MAGIC) > MAX_ZIP_ENTRIES:
        raise ArchiveError(f"The ZIP holds more than {MAX_ZIP_ENTRIES} files")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            texts = [i for i in archive.infolist() if not i.is_dir() and i.filename.casefold().endswith(".txt")]
            if not texts:
                raise ArchiveError("The ZIP holds no WhatsApp chat (.txt file)")

            info = _pick_transcript(texts, filename)
            with archive.open(info) as member:
                # Bounded read: the size in the ZIP header can lie too
                raw = member.read(MAX_TEXT_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError):
        raise ArchiveError("The ZIP file is damaged, encrypted or uses an unsupported compression") from None
    if len(raw) > MAX_TEXT_BYTES:
        raise ArchiveError(f"The chat text is larger than {MAX_TEXT_BYTES // (1024 * 1024)} MB")
    return raw, info.filename


def _read_export(data: bytes, filename: str) -> tuple[bytes, ChatRef]:
    if data.startswith(_ZIP_MAGIC):
        raw, inner_name = _read_zip(data, filename)
        return raw, _chat_ref([filename, inner_name])
    if len(data) > MAX_TEXT_BYTES:
        raise ArchiveError(f"The chat text is larger than {MAX_TEXT_BYTES // (1024 * 1024)} MB")
    return data, _chat_ref([filename])


@dataclass(frozen=True, slots=True)
class WhatsAppSource:
    """Reader for the .txt, or the .zip holding it, that WhatsApp's "Export chat" produces."""

    def list_chats(self, data: bytes, filename: str) -> list[ChatRef]:
        """Name the chat of the export after checking that its first lines look like WhatsApp messages."""
        raw, ref = _read_export(data, filename)
        if not raw.strip():
            raise ArchiveError("The file is empty")
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        lines = raw[: 64 * 1024].decode(encoding, errors="replace").split("\n")[:200]
        if not any(_parse_header(line) is not None for line in lines):
            raise ArchiveError("No WhatsApp message found: send the .txt or .zip made by “Export chat”")
        return [ref]

    def load(self, data: bytes, filename: str, *, codes: Collection[str] | None = None) -> Iterator[ChatExport]:
        """Yield the chat of the export when its code is in `codes`, or always when it is None."""
        raw, ref = _read_export(data, filename)
        if codes is not None and ref.code not in codes:
            return
        messages = _parse_messages(_decode(raw))
        if not messages:
            raise ArchiveError("The export holds no text message")
        yield ChatExport(ref=ref, messages=messages)
