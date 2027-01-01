import io
import json
import zipfile
from collections.abc import Mapping

__all__ = ("SLACK_USERS", "gen_slack_export", "make_zip", "slack_message")

SLACK_USERS = [
    {"id": "U1", "name": "alice", "real_name": "Alice Martin", "profile": {"display_name": "ali"}},
    {"id": "U2", "name": "bob", "profile": {"display_name": "", "real_name": "Bob Stone"}},
]


def make_zip(files: Mapping[str, object]) -> bytes:
    """Build a ZIP in memory; bytes are stored as is, anything else as JSON."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content if isinstance(content, bytes) else json.dumps(content))
    return buffer.getvalue()


def slack_message(ts: str, text: str, user: str = "U1", **extra: object) -> dict[str, object]:
    return {"type": "message", "user": user, "text": text, "ts": ts, **extra}


def gen_slack_export(extra_files: Mapping[str, object] | None = None) -> dict[str, object]:
    """Files of a synthetic export: two public channels, one direct message, one thread in #general."""
    return {
        "users.json": SLACK_USERS,
        "channels.json": [
            {"id": "C1", "name": "general", "members": ["U1", "U2"]},
            {"id": "C2", "name": "random", "members": ["U1"]},
        ],
        "dms.json": [{"id": "D1", "members": ["U1", "U2"]}],
        "general/2024-01-01.json": [
            slack_message("1704103200.000100", "Kick-off on Monday"),
            slack_message("1704103260.000200", "Fine for me", user="U2", thread_ts="1704103200.000100"),
        ],
        "general/2024-01-02.json": [slack_message("1704189600.000300", "Minutes are in the wiki")],
        "random/2024-01-01.json": [slack_message("1704103300.000400", "Coffee?")],
        "D1/2024-01-01.json": [slack_message("1704103400.000500", "Private note", user="U2")],
        **(extra_files or {}),
    }
