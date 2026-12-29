import datetime as dt
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

__all__ = ("ArchiveError", "ArchiveMessage", "ChatExport", "ChatRef", "ChatSource")


class ArchiveError(ValueError):
    """The file is not a readable export; the message is safe to show to the user."""


@dataclass(frozen=True, slots=True)
class ChatRef:
    """One conversation found in an export: its stable source code (< 100 chars) and display name."""

    code: str
    name: str


@dataclass(frozen=True, slots=True)
class ArchiveMessage:
    """One message; `code` is unique within its chat and identical when the export is imported again."""

    code: str
    sent_at: dt.datetime
    sender_code: str
    sender_name: str
    text: str
    reply_to_code: str | None = None


@dataclass(frozen=True, slots=True)
class ChatExport:
    """One conversation ready to be saved, messages in chronological order; they can be read several times."""

    ref: ChatRef
    messages: Iterable[ArchiveMessage]


class ChatSource(Protocol):
    """Reader for one platform's export file."""

    @property
    def stable_chat_ids(self) -> bool:
        """Whether a chat's code is a platform id, not derived from a name two different chats can share."""
        ...

    def list_chats(self, data: bytes, filename: str) -> list[ChatRef]:
        """List the conversations in the export without parsing their messages."""
        ...

    def load(self, data: bytes, filename: str, *, codes: Collection[str] | None = None) -> Iterator[ChatExport]:
        """Yield the conversations whose code is in `codes`, or all of them when it is None."""
        ...
