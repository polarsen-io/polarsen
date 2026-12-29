import hashlib
from typing import AsyncIterator
from urllib.parse import urlparse

from piou import Option, Password

from .env import PG_DATABASE, PG_DSN, PG_HOST, PG_PORT, PG_USER, get_pg_password

# Parse PG_DSN if set, to use as defaults for individual options
_pg_dsn_parsed = urlparse(PG_DSN) if PG_DSN else None

PgHost = Option(_pg_dsn_parsed.hostname or PG_HOST if _pg_dsn_parsed else PG_HOST, "--host", help="PG Host")
PgPort = Option(_pg_dsn_parsed.port or PG_PORT if _pg_dsn_parsed else PG_PORT, "--port", help="PG Port")
PgUser = Option(_pg_dsn_parsed.username or PG_USER if _pg_dsn_parsed else PG_USER, "--pg-user", help="PG User")
PgPassword = Option(_pg_dsn_parsed.password if _pg_dsn_parsed else None, "-p", help="PG Password")
PgDatabase = Option(
    _pg_dsn_parsed.path.lstrip("/") or PG_DATABASE if _pg_dsn_parsed else PG_DATABASE, "--db", help="PG Database"
)


def get_pg_url(
    pg_host: str = PgHost,
    pg_port: int = PgPort,
    pg_user: str = PgUser,
    pg_password: Password | None = PgPassword,
    pg_database: str = PgDatabase,
) -> str:
    pg_password = pg_password or Password(get_pg_password())
    return f"postgres://{pg_user}:{pg_password}@{pg_host}:{pg_port}/{pg_database}"


def compute_md5():
    """Compute MD5 hash incrementally."""
    file_hash = hashlib.md5()

    def _update_hash(chunk: bytes):
        file_hash.update(chunk)

    def _get_hash():
        return file_hash.hexdigest()

    return _get_hash, _update_hash


async def get_stream_chunk(data_stream: AsyncIterator[bytes], min_part_size: int) -> AsyncIterator[bytes]:
    """Yield chunks of at least min_part_size from an async byte stream."""
    buffer: bytes = b""
    buffer_size = 0

    async for chunk in data_stream:
        if not chunk:
            continue
        buffer += chunk
        buffer_size += len(chunk)

        # Yield chunks of min_part_size while we have enough data for at least 2 chunks
        start = 0
        while buffer_size >= min_part_size * 2:
            yield buffer[start : start + min_part_size]
            start += min_part_size
            buffer_size -= min_part_size
        # Cut once per chunk received: cutting per part copies a large body over and over
        buffer = buffer[start:]

    # Handle the final chunk(s)
    if buffer_size >= min_part_size:
        # If we have enough for exactly one chunk, yield it
        if buffer_size < min_part_size * 2:
            yield buffer
        else:
            # We have enough for more than one chunk, split evenly
            mid_point = buffer_size // 2
            yield buffer[:mid_point]
            yield buffer[mid_point:]
