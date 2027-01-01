from collections.abc import Sequence
from typing import Literal

from .base import ArchiveError, ChatRef, ChatSource
from .slack import SlackSource
from .telegram import TelegramSource
from .whatsapp import WhatsAppSource

__all__ = (
    "ALL_CHATS",
    "CHAT_TYPE_IDS",
    "MULTI_CHAT_SOURCES",
    "SOURCES",
    "ChatChoiceError",
    "ChatType",
    "choose_chats",
    "get_source",
)

ChatType = Literal["telegram", "slack", "whatsapp"]

# Same ids as the general.chat_types rows
CHAT_TYPE_IDS: dict[str, int] = {"telegram": 0, "slack": 1, "whatsapp": 2}

SOURCES: dict[str, ChatSource] = {
    "telegram": TelegramSource(),
    "slack": SlackSource(),
    "whatsapp": WhatsAppSource(),
}

# Sources whose export can hold several conversations, so the uploader picks which ones to import
MULTI_CHAT_SOURCES: frozenset[str] = frozenset({"slack"})

ALL_CHATS = "*"


def get_source(chat_type: str) -> ChatSource | None:
    """Return the export reader registered for chat_type, or None when there is none."""
    return SOURCES.get(chat_type)


class ChatChoiceError(ArchiveError):
    """The conversations asked for do not match the export; `available` lists what it holds."""

    def __init__(self, message: str, available: Sequence[ChatRef]) -> None:
        super().__init__(message)
        self.available = list(available)


def _normalise(value: str) -> str:
    return value.strip().removeprefix("#").casefold()


def choose_chats(refs: Sequence[ChatRef], choices: Sequence[str] | None) -> list[str]:
    """Return the sorted codes of the conversations picked by code or name, `*` meaning all of them."""
    if not refs:
        raise ArchiveError("The export holds no conversation")
    wanted = [c.strip() for c in choices or () if c.strip()]
    if not wanted:
        if len(refs) > 1:
            raise ChatChoiceError(
                f"The export holds {len(refs)} conversations: choose the ones to import, or '{ALL_CHATS}' for all",
                refs,
            )
        return [refs[0].code]
    if ALL_CHATS in wanted:
        return sorted(ref.code for ref in refs)

    codes_in_export = {ref.code for ref in refs}
    by_code: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for ref in refs:
        by_code.setdefault(ref.code.casefold(), []).append(ref.code)
        by_name.setdefault(_normalise(ref.name), []).append(ref.code)

    codes: set[str] = set()
    for choice in wanted:
        key = _normalise(choice)
        # The exact code first: a folder can be named like the id of another conversation
        if choice in codes_in_export:
            codes.add(choice)
            continue
        found = by_code.get(choice.casefold()) or by_code.get(key) or by_name.get(key)
        if not found:
            raise ChatChoiceError(f"No conversation named {choice[:100]!r} in the export", refs)
        if len(found) > 1:
            raise ChatChoiceError(f"Several conversations match {choice[:100]!r}: use their exact code", refs)
        codes.add(found[0])
    return sorted(codes)
