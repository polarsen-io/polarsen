from codecs import BOM_UTF8
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Annotated

import msgspec

from .base import ArchiveError, ChatExport, ChatRef

__all__ = ("TelegramSource",)


class _ChatHeader(msgspec.Struct):
    """Identity of the exported chat, read without parsing its messages."""

    id: int
    type: str
    name: str | None  # null for deleted accounts
    messages: Annotated[list[msgspec.Raw], msgspec.Meta(min_length=1)]


def _strip_bom(data: bytes) -> bytes:
    return data.removeprefix(BOM_UTF8)


@dataclass(frozen=True, slots=True)
class TelegramSource:
    """Reader for the JSON export of one Telegram chat."""

    def list_chats(self, data: bytes, filename: str) -> list[ChatRef]:
        """List the single chat of the export."""
        try:
            chat = msgspec.json.decode(_strip_bom(data), type=_ChatHeader)
        except msgspec.DecodeError as exc:
            raise ArchiveError(f"The file is not a Telegram chat export: {exc}") from exc
        return [ChatRef(code=str(chat.id), name=chat.name or "")]

    def load(self, data: bytes, filename: str, *, codes: Collection[str] | None = None) -> Iterator[ChatExport]:
        """Yield the chat of the export when `codes` allows it."""
        # polarsen.db.chat imports polarsen.sources.base, so it cannot be imported at module level
        from polarsen.db.chat import TelegramGroup

        try:
            export = TelegramGroup.load(_strip_bom(data)).to_export()
        except msgspec.DecodeError as exc:
            raise ArchiveError(f"The file is not a Telegram chat export: {exc}") from exc
        del data  # as large as the parsed messages
        if codes is None or export.ref.code in codes:
            yield export
