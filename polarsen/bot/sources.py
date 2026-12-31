import re
from dataclasses import dataclass
from typing import Literal

from polarsen.sources.base import ArchiveError
from polarsen.sources.telegram import TelegramSource
from polarsen.sources.whatsapp import WhatsAppSource

__all__ = ("TELEGRAM_MAX_DOWNLOAD_BYTES", "DetectedSource", "detect_source")

# "Bots can download files of up to 20MB in size" (Bot API, getFile)
TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

# Matched in place, so the file is not copied to skip its BOM and leading blanks
_LEADING_RE = re.compile(rb"(?:\xef\xbb\xbf)?\s*")
_NOT_TELEGRAM = "This JSON file is not a Telegram chat export (result.json)"


@dataclass(frozen=True, slots=True)
class DetectedSource:
    """What an uploaded document is: the chat type and MIME type to send to the API."""

    chat_type: Literal["telegram", "whatsapp"]
    mime_type: str


def detect_source(data: bytes, filename: str) -> DetectedSource:
    """Tell a Telegram JSON export from a WhatsApp .txt or .zip export, or raise ArchiveError."""
    leading = _LEADING_RE.match(data)
    if data.startswith(b"{", leading.end() if leading else 0):
        if b'"messages"' not in data:
            raise ArchiveError(_NOT_TELEGRAM)
        try:
            TelegramSource().list_chats(data, filename)
        except ArchiveError as exc:
            raise ArchiveError(_NOT_TELEGRAM) from exc
        return DetectedSource("telegram", "application/json")
    # Raises ArchiveError when the file is not a WhatsApp export
    WhatsAppSource().list_chats(data, filename)
    is_zip = data.startswith(b"PK\x03\x04")
    return DetectedSource("whatsapp", "application/zip" if is_zip else "text/plain")
