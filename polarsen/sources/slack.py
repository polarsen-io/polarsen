import datetime as dt
import io
import json
import re
import zipfile
import zlib
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace

from .base import ArchiveError, ArchiveMessage, ChatExport, ChatRef

__all__ = ("SlackSource",)

# Limits on an untrusted ZIP, enforced while reading and never taken from its headers
# Message day files; attachments are not counted, so an export with many files is not refused
MAX_ENTRIES = 200_000
# Every entry of the ZIP, whose directory is held in memory once opened
MAX_ZIP_ENTRIES = 500_000
MAX_ENTRY_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
# Slack truncates a message text past this length
MAX_TEXT_LENGTH = 40_000
# Repeated names make a text far longer than its JSON
MAX_CHAT_CHARS = 512 * 1024 * 1024
MAX_NAME_LENGTH = 200
MAX_CODE_LENGTH = 99
_MAX_BLOCK_DEPTH = 8

_CENTRAL_DIRECTORY_SIGNATURE = b"PK\x01\x02"
_USERS_FILES = ("users.json", "org_users.json")
# Index file of each kind of conversation, and whether its conversations are named after their members
_INDEX_FILES = (("channels.json", False), ("groups.json", False), ("mpims.json", True), ("dms.json", True))
# slackdump's folder of downloaded files, never a conversation
_UPLOADS_FOLDER = "__uploads"
_DAY_FILE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\.json")
_CONVERSATION_ID_RE = re.compile(r"[CDG][A-Z0-9]{7,}")
_TS_RE = re.compile(r"(\d{1,11})(?:\.(\d{1,9}))?")
_REFERENCE_RE = re.compile(r"<([^<>]*)>")
# File links of an export made with a token carry it in their query string (slackdump -export-token)
# The query is optional so that a link without one is consumed too: failing on it would rescan the text per link
_SLACK_URL_QUERY_RE = re.compile(
    r"(https?://(?:[\w-]+\.)*(?:slack\.com|slack-files\.com|slack-edge\.com)(?:/[^\s?#<>|()]*)?)(?:\?[^\s<>|()]*)?"
)
_SLACK_TOKEN_RE = re.compile(r"(?:xox[a-z]|xapp)-[\w%-]+")
_BROADCASTS = frozenset({"here", "channel", "everyone"})
# Entries that only record an event or the edit of another message
_SKIPPED_SUBTYPES = frozenset(
    {
        "bot_add",
        "bot_remove",
        "channel_archive",
        "channel_convert_to_private",
        "channel_convert_to_public",
        "channel_join",
        "channel_leave",
        "channel_name",
        "channel_posting_permissions",
        "channel_purpose",
        "channel_topic",
        "channel_unarchive",
        "ekm_access_denied",
        "group_archive",
        "group_join",
        "group_leave",
        "group_name",
        "group_purpose",
        "group_topic",
        "group_unarchive",
        "huddle_thread",
        "joiner_notification",
        "joiner_notification_for_inviter",
        "message_changed",
        "message_deleted",
        "moderated",
        "pinned_item",
        "sh_room_created",
        "tombstone",
        "unpinned_item",
    }
)


def _clean(text: str, limit: int) -> str:
    # PostgreSQL text cannot hold NUL
    return text.replace("\x00", "").strip()[:limit]


def _join(pieces: Iterable[str], separator: str = "", limit: int = MAX_TEXT_LENGTH) -> str:
    """Join pieces until limit characters: what is cut anyway is never built, however many names it repeats."""
    kept: list[str] = []
    length = 0
    for piece in pieces:
        kept.append(piece[:limit])
        length += len(kept[-1]) + len(separator)
        if length >= limit:
            break
    return separator.join(kept)


def _redact_credentials(text: str) -> str:
    """Drop the query string of Slack file links and any Slack token, so no credential is stored."""
    return _SLACK_TOKEN_RE.sub("[redacted]", _SLACK_URL_QUERY_RE.sub(r"\1", text))


def _unescape(text: str) -> str:
    """Decode the three entities Slack escapes in a message text."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass(frozen=True, slots=True)
class _Conversation:
    ref: ChatRef
    folder: str


class _Export:
    """An opened export ZIP, read entry by entry within the size limits."""

    def __init__(self, data: bytes) -> None:
        # Counted in the raw bytes so a huge central directory is refused before it is parsed
        if data.count(_CENTRAL_DIRECTORY_SIGNATURE) > MAX_ZIP_ENTRIES:
            raise ArchiveError(f"The ZIP holds more than {MAX_ZIP_ENTRIES} files")
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, ValueError, NotImplementedError, OSError) as exc:
            raise ArchiveError("The file is not a readable ZIP archive") from exc
        self._read_bytes = 0
        names = [info.filename for info in self._zip.infolist() if not info.is_dir()]
        # Tolerate an export zipped again inside one folder
        candidates = [n for n in names if n.rsplit("/", 1)[-1] in _USERS_FILES and "__MACOSX" not in n]
        if not candidates:
            raise ArchiveError("Not a Slack export: users.json is missing from the ZIP")
        users_path = min(candidates, key=len)
        self._root = users_path[: len(users_path) - len(users_path.rsplit("/", 1)[-1])]
        self._users_name = users_path[len(self._root) :]
        self.days: dict[str, list[str]] = {}
        self._names: set[str] = set()
        nb_days = 0
        for name in names:
            if not name.startswith(self._root):
                continue
            folder, _, file = name[len(self._root) :].partition("/")
            if not file:
                self._names.add(folder)
            # Anything deeper, such as slackdump's attachments/ and __uploads/ folders, is never read
            elif folder != _UPLOADS_FOLDER and _DAY_FILE_RE.fullmatch(file):
                self.days.setdefault(folder, []).append(file)
                nb_days += 1
        if nb_days > MAX_ENTRIES:
            raise ArchiveError(f"The export holds more than {MAX_ENTRIES} day files")

    def close(self) -> None:
        self._zip.close()

    def read_json(self, name: str) -> object:
        """Return the parsed JSON entry, refusing one that inflates past the limits."""
        try:
            with self._zip.open(self._root + name) as entry:
                raw = entry.read(MAX_ENTRY_BYTES + 1)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, OSError) as exc:
            raise ArchiveError(f"Cannot read {name!r} from the ZIP") from exc
        self._read_bytes += len(raw)
        if len(raw) > MAX_ENTRY_BYTES or self._read_bytes > MAX_TOTAL_BYTES:
            raise ArchiveError("The ZIP is too large once uncompressed")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ArchiveError(f"{name!r} is not valid JSON") from exc

    def read_list(self, name: str) -> list[dict]:
        """Return the objects of a JSON list entry."""
        content = self.read_json(name)
        # slackdump is written in Go, which can save an empty list as null
        if content is None:
            return []
        if not isinstance(content, list):
            raise ArchiveError(f"{name!r} is not a JSON list")
        return [item for item in content if isinstance(item, dict)]

    def users(self) -> dict[str, str]:
        """Map each member id to its display name, falling back to the real name."""
        users: dict[str, str] = {}
        for user in self.read_list(self._users_name):
            user_id = user.get("id")
            if not isinstance(user_id, str):
                continue
            profile = user.get("profile")
            profile = profile if isinstance(profile, dict) else {}
            candidates = (
                profile.get("display_name"),
                profile.get("real_name"),
                user.get("real_name"),
                user.get("name"),
            )
            users[user_id] = next(
                (_clean(c, MAX_NAME_LENGTH) for c in candidates if isinstance(c, str) and c.strip()), user_id
            )
        return users

    def conversations(self, users: Mapping[str, str]) -> list[_Conversation]:
        """List the conversations of the index files, then the folders none of them names."""
        found: dict[str, _Conversation] = {}
        folders: Counter[str] = Counter()
        for index_name, named_after_members in _INDEX_FILES:
            if index_name not in self._names:
                continue
            for item in self.read_list(index_name):
                code = item.get("id")
                if not isinstance(code, str) or not 0 < len(code) <= MAX_CODE_LENGTH or code in found:
                    continue
                raw_name = item.get("name")
                name = raw_name if isinstance(raw_name, str) and raw_name.strip() else code
                # The help page names a folder after "that channel name or conversation ID"
                folder = code if code in self.days else name
                members = item.get("members")
                if named_after_members and isinstance(members, list) and members:
                    names = (users.get(m, m) for m in members if isinstance(m, str))
                    name = _join(names, ", ", MAX_NAME_LENGTH) or name
                found[code] = _Conversation(ChatRef(code=code, name=_clean(name, MAX_NAME_LENGTH) or code), folder)
                folders[folder] += 1
        # Nothing tells which of two conversations a shared folder belongs to: offer the folder instead
        found = {code: c for code, c in found.items() if folders[c.folder] == 1}
        for folder in sorted(self.days):
            if folders[folder] != 1 and 0 < len(folder) <= MAX_CODE_LENGTH and folder not in found:
                is_id = _CONVERSATION_ID_RE.fullmatch(folder) is not None
                found[folder] = _Conversation(ChatRef(folder, folder, stable_code=is_id), folder)
        return sorted(found.values(), key=lambda c: c.ref.code)


def _bare_address(url: str) -> str:
    return url.removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")


def _is_shortened(label: str, url: str) -> bool:
    """Return whether label is url as Slack shortens it: without its scheme, `…` standing for what is left out."""
    address = _bare_address(url)
    first, *middle = _bare_address(label).split("…")
    if not middle:
        return first == address
    last = middle.pop()
    if not first or not address.startswith(first) or not address.endswith(last):
        return False
    position = len(first)
    for piece in middle:
        found = address.find(piece, position)
        if found == -1:
            return False
        position = found + len(piece)
    return position <= len(address) - len(last)


def _link(label: str, url: str) -> str:
    """Write a link once, or next to its label when that says something else."""
    return url if not label or _is_shortened(label, url) else f"{label} ({url})"


def _rich_text(element: object, users: Mapping[str, str], channels: Mapping[str, str], depth: int = 0) -> str:
    """Flatten a rich_text block element into plain text."""
    if not isinstance(element, dict) or depth > _MAX_BLOCK_DEPTH:
        return ""
    children = element.get("elements")
    if isinstance(children, list):
        separator = "\n" if element.get("type") in ("rich_text", "rich_text_list") else ""
        return _join((_rich_text(child, users, channels, depth + 1) for child in children), separator)
    match element.get("type"):
        case "text":
            return str(element.get("text") or "")
        case "link":
            return _link(str(element.get("text") or ""), str(element.get("url") or ""))
        case "user":
            user_id = str(element.get("user_id") or "")
            return f"@{users.get(user_id, user_id)}"
        case "channel":
            channel_id = str(element.get("channel_id") or "")
            return f"#{channels.get(channel_id, channel_id)}"
        case "emoji":
            return f":{element.get('name') or ''}:"
        case "broadcast":
            return f"@{element.get('range') or 'channel'}"
        case "usergroup":
            return "@group"
        case _:
            return ""


@dataclass(frozen=True, slots=True)
class _Resolver:
    """Turns Slack's message markup into readable text."""

    users: Mapping[str, str]
    channels: Mapping[str, str]

    def _reference(self, match: re.Match[str]) -> str:
        target, _, label = match.group(1).partition("|")
        if target.startswith("@"):
            return f"@{self.users.get(target[1:]) or label or target[1:]}"
        if target.startswith("#"):
            return f"#{label or self.channels.get(target[1:]) or target[1:]}"
        if target.startswith("!"):
            keyword = target[1:].partition("^")[0]
            if keyword in _BROADCASTS:
                return f"@{keyword}"
            if keyword == "subteam":
                return f"@{label.removeprefix('@') or 'group'}"
            return label or f"@{keyword}"
        return _link(label, target.removeprefix("mailto:"))

    def _pieces(self, raw: str) -> Iterator[str]:
        end = 0
        for match in _REFERENCE_RE.finditer(raw):
            yield _unescape(raw[end : match.start()])
            yield _unescape(self._reference(match))
            end = match.end()
        yield _unescape(raw[end:])

    def text(self, raw: object) -> str:
        """Resolve mentions, links and entities of a mrkdwn text."""
        return _join(self._pieces(raw)) if isinstance(raw, str) else ""

    def blocks(self, blocks: object) -> str:
        """Return the text of Block Kit blocks."""
        return _join((part for part in self._block_texts(blocks) if part.strip()), "\n")

    def _block_texts(self, blocks: object) -> Iterator[str]:
        for block in self._items(blocks):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "rich_text":
                yield _rich_text(block, self.users, self.channels)
                continue
            for item in (block.get("text"), *self._items(block.get("fields")), *self._items(block.get("elements"))):
                if isinstance(item, dict):
                    yield self.text(item.get("text"))

    @staticmethod
    def _items(value: object) -> list[object]:
        return value if isinstance(value, list) else []

    def attachments(self, attachments: object) -> str:
        """Return the text of legacy attachments."""
        return _join(self._attachment_texts(attachments), "\n")

    def _attachment_texts(self, attachments: object) -> Iterator[str]:
        for attachment in self._items(attachments):
            if not isinstance(attachment, dict):
                continue
            texts = [self.text(attachment.get(key)) for key in ("pretext", "title", "text")]
            texts = [t for t in texts if t.strip()] or [self.text(attachment.get("fallback"))]
            yield from (t for t in texts if t.strip())

    def files(self, files: object) -> str:
        """Name the files shared without any text."""
        names = (f.get("title") or f.get("name") for f in self._items(files) if isinstance(f, dict))
        return _join((f"[file: {name}]" for name in names if isinstance(name, str) and name.strip()), "\n")

    def sender(self, msg: Mapping[str, object]) -> tuple[str, str]:
        """Return the code and name of a member or bot."""
        profiles = [msg.get("user_profile"), msg.get("bot_profile")]
        names = [p.get(key) for p in profiles if isinstance(p, dict) for key in ("display_name", "real_name", "name")]
        names.append(msg.get("username"))
        name = next((n for n in names if isinstance(n, str) and n.strip()), None)
        user_id, bot_id = msg.get("user"), msg.get("bot_id")
        if isinstance(user_id, str) and user_id:
            code = user_id
            name = self.users.get(user_id) or name or ("Slackbot" if user_id == "USLACKBOT" else user_id)
        elif isinstance(bot_id, str) and bot_id:
            code = bot_id
        elif name:
            code = f"bot:{name}"
        else:
            code = "unknown"
        return _clean(code, MAX_CODE_LENGTH), _clean(name or code, MAX_NAME_LENGTH)

    def message(self, msg: Mapping[str, object], origin: str) -> ArchiveMessage | None:
        """Return the message to import, or None for an entry without content."""
        if msg.get("type", "message") != "message" or msg.get("subtype") in _SKIPPED_SUBTYPES or msg.get("hidden"):
            return None
        text = self.text(msg.get("text"))
        if not text.strip():
            text = (
                self.blocks(msg.get("blocks"))
                or self.attachments(msg.get("attachments"))
                or self.files(msg.get("files"))
            )
        text = _clean(_redact_credentials(text), MAX_TEXT_LENGTH)
        if not text:
            return None
        ts = msg.get("ts")
        parsed = _TS_RE.fullmatch(ts) if isinstance(ts, str) else None
        if not isinstance(ts, str) or parsed is None:
            raise ArchiveError(f"A message of {origin!r} has no valid 'ts' timestamp")
        sent_at = dt.datetime.fromtimestamp(int(parsed.group(1)), dt.UTC).replace(
            microsecond=int((parsed.group(2) or "0")[:6].ljust(6, "0"))
        )
        thread_ts = msg.get("thread_ts")
        is_reply = isinstance(thread_ts, str) and thread_ts != ts and _TS_RE.fullmatch(thread_ts) is not None
        code, name = self.sender(msg)
        return ArchiveMessage(
            code=ts,
            sent_at=sent_at,
            sender_code=code,
            sender_name=name,
            text=text,
            reply_to_code=thread_ts if isinstance(thread_ts, str) and is_reply else None,
        )


def _only_roots_have_replies(messages: Mapping[str, ArchiveMessage]) -> list[ArchiveMessage]:
    """Unlink replies to a reply, which Slack never makes: a long chain of them would be slow to save."""
    replies = {m.code for m in messages.values() if m.reply_to_code is not None}
    return [replace(m, reply_to_code=None) if m.reply_to_code in replies else m for m in messages.values()]


@dataclass(frozen=True, slots=True)
class SlackSource:
    """Reader for the ZIP of a Slack workspace export."""

    def list_chats(self, data: bytes, filename: str) -> list[ChatRef]:
        """List the channels and direct messages of the export without parsing their messages."""
        export = _Export(data)
        try:
            return [c.ref for c in export.conversations(export.users())]
        finally:
            export.close()

    def load(self, data: bytes, filename: str, *, codes: Collection[str] | None = None) -> Iterator[ChatExport]:
        """Yield the conversations whose code is in `codes`, or all of them when it is None."""
        export = _Export(data)
        try:
            users = export.users()
            conversations = export.conversations(users)
            resolver = _Resolver(users=users, channels={c.ref.code: c.ref.name for c in conversations})
            for conversation in conversations:
                if codes is not None and conversation.ref.code not in codes:
                    continue
                # A message exported twice keeps its last version
                messages: dict[str, ArchiveMessage] = {}
                nb_chars = 0
                for day in sorted(export.days.get(conversation.folder, ())):
                    origin = f"{conversation.folder}/{day}"
                    for item in export.read_list(origin):
                        message = resolver.message(item, origin)
                        if message is None:
                            continue
                        messages[message.code] = message
                        nb_chars += len(message.text)
                        if nb_chars > MAX_CHAT_CHARS:
                            raise ArchiveError("A conversation of the export is too large")
                yield ChatExport(
                    ref=conversation.ref,
                    messages=sorted(_only_roots_have_replies(messages), key=lambda m: (m.sent_at, m.code)),
                )
        finally:
            export.close()
