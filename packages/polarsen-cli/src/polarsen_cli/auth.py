from dataclasses import dataclass
import os
import stat
import tempfile

import msgspec

from polarsen_cli.config import DEFAULT_BASE_URL, ENV_TOKEN, token_path

__all__ = ("StoredToken", "clear_token", "load_token", "save_token")


class _TokenFile(msgspec.Struct, frozen=True):
    access_token: str
    token_type: str = "bearer"
    base_url: str | None = None


@dataclass(frozen=True, slots=True)
class StoredToken:
    """Personal API token loaded from the environment or the local 0600 credentials file."""

    access_token: str
    token_type: str = "bearer"
    base_url: str | None = None


def _read_token_file() -> _TokenFile | None:
    path = token_path()
    if not path.exists():
        return None
    return msgspec.json.decode(path.read_bytes(), type=_TokenFile)


def load_token() -> StoredToken | None:
    """Load credentials from POLARSEN_TOKEN if set, else from token.json bound to its origin (or default)."""
    env_token = os.environ.get(ENV_TOKEN)
    if env_token:
        return StoredToken(access_token=env_token.strip(), base_url=None)
    stored = _read_token_file()
    if stored is None:
        return None
    return StoredToken(
        access_token=stored.access_token,
        token_type=stored.token_type,
        base_url=stored.base_url or DEFAULT_BASE_URL,
    )


def save_token(token: StoredToken) -> None:
    """Atomically persist credentials with owner-only 0600 permissions via temp file + os.replace."""
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = msgspec.json.encode(
        _TokenFile(access_token=token.access_token, token_type=token.token_type, base_url=token.base_url)
    )
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".token.", suffix=".tmp")
    tmp_path = path.parent / os.path.basename(tmp_name)
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def clear_token() -> bool:
    """Delete the local credentials file if present."""
    path = token_path()
    if not path.exists():
        return False
    path.unlink()
    return True
