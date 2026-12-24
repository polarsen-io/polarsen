import json
import logging
import re

import asyncpg
import botocore.client
import niquests
from rich.progress import track

from polarsen import env
from polarsen.db import ChatUpload, TelegramGroup
from polarsen.db.utils import error_text
from polarsen.logs import logs
from polarsen.s3_utils import s3_get_object

PENDING_CHAT_UPLOADS_QUERY = """
WITH next_uploads AS (
  SELECT id, user_id
  FROM general.chat_uploads
  WHERE processed_at IS NULL
    AND error_count < $2
  ORDER BY created_at
  FOR UPDATE SKIP LOCKED
  LIMIT $1
)
SELECT
  cu.id,
  cu.file_path,
  cu.chat_type_id,
  c.internal_code AS chat_source,
  cu.user_id as uploaded_by
FROM next_uploads n
JOIN general.chat_uploads cu ON cu.id = n.id
LEFT JOIN general.chat_types c ON c.id = cu.chat_type_id;
"""


_QUERY_RE = re.compile(r"\?[^\s'\"]+")


def _redact_urls(message: str) -> str:
    """Strip query strings (e.g. presigned S3 signatures) from logged error messages."""
    return _QUERY_RE.sub("?[REDACTED]", message)


async def fetch_pending_uploads(
    conn: asyncpg.Connection, limit: int = 10_000, *, max_retries: int | None = None
) -> list[asyncpg.Record]:
    _max_retries = env.MAX_INGESTION_RETRIES if max_retries is None else max_retries
    records = await conn.fetch(PENDING_CHAT_UPLOADS_QUERY, limit, _max_retries)
    return records


async def _lock_chat_ingest(conn: asyncpg.Connection, owner_id: int, chat_type_id: int, internal_code: str) -> None:
    """Serialize concurrent uploads of the same owner's archive."""
    lock_key = f"{owner_id}:{chat_type_id}:{internal_code}"
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", lock_key)


async def process_uploads(
    client: niquests.AsyncSession,
    conn: asyncpg.Connection,
    s3_client: botocore.client.BaseClient,
    *,
    show_progress: bool = False,
    limit: int = 10_000,
    max_retries: int | None = None,
    logger: None | logging.LoggerAdapter = None,
) -> list[int]:
    """Process pending chat uploads from S3; isolate per-upload failures and cap retries."""
    _logs = logger or logs
    _max_retries = env.MAX_INGESTION_RETRIES if max_retries is None else max_retries
    bucket = env.CHAT_UPLOADS_S3_BUCKET
    if not bucket:
        raise ValueError("CHAT_UPLOADS_S3_BUCKET must be set")
    pending_uploads = await fetch_pending_uploads(conn, limit=limit, max_retries=_max_retries)
    if not pending_uploads:
        _logs.debug("No pending chat uploads to process.")
        return []
    _logs.info(f"Found {len(pending_uploads)} pending chat uploads to process.")

    chat_ids = []
    for _upload in track(pending_uploads, disable=not show_progress, show_speed=True, description="Uploads..."):
        upload_id = _upload["id"]
        file_path = _upload["file_path"]
        chat_type_id = _upload["chat_type_id"]
        chat_source = _upload["chat_source"]
        uploaded_by = _upload["uploaded_by"]

        _logs.debug(f"Processing chat upload {upload_id=} {file_path=} {chat_source=}")

        try:
            file_data = await s3_get_object(s3=s3_client, client=client, bucket=bucket, key=file_path)
            if file_data is None:
                raise FileNotFoundError(f"Failed to fetch file {file_path!r} from S3 for chat upload {upload_id}")

            match chat_source:
                case "telegram":
                    group = TelegramGroup.load(json.loads(file_data.decode("utf-8")), show_progress=show_progress)
                    # Each upload runs in its own savepoint so a DB failure rolls back cleanly without aborting the batch.
                    async with conn.transaction():
                        await _lock_chat_ingest(conn, uploaded_by, chat_type_id, str(group.group_id))
                        chat_id = await group.save(conn=conn, created_by=uploaded_by)
                        await ChatUpload.mark_processed(conn, chat_id=chat_id, upload_id=upload_id)
                case _:
                    raise ValueError(f"Unsupported chat source {chat_source!r}")
            chat_ids.append(chat_id)
        except Exception as e:
            safe_err = _redact_urls(error_text(e))
            _logs.error(f"Failed to process chat upload {upload_id} ({file_path!r}): {safe_err}")
            error_count = await ChatUpload.mark_error(conn, upload_id=upload_id)
            if error_count >= _max_retries:
                _logs.warning(
                    f"Chat upload {upload_id} failed {error_count} times, "
                    f"no longer retried (MAX_INGESTION_RETRIES={_max_retries})"
                )
    return chat_ids
