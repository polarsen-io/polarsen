import asyncio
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

# Seconds before a stuck upload counts as failed; the retry of a failed one holds up the queue
UPLOAD_TIMEOUT = 15 * 60

_QUERY_RE = re.compile(r"\?[^\s'\"]+")


def _redact_urls(message: str) -> str:
    """Strip query strings (e.g. presigned S3 signatures) from logged error messages."""
    return _QUERY_RE.sub("?[REDACTED]", message)


async def _lock_chat_ingest(conn: asyncpg.Connection, owner_id: int, chat_type_id: int, internal_code: str) -> None:
    """Serialize concurrent uploads of the same owner's archive."""
    lock_key = f"{owner_id}:{chat_type_id}:{internal_code}"
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", lock_key)


async def _process_upload(
    client: niquests.AsyncSession,
    conn: asyncpg.Connection,
    s3_client: botocore.client.BaseClient,
    upload: asyncpg.Record,
    *,
    bucket: str,
    max_retries: int,
    logger: logging.Logger | logging.LoggerAdapter,
) -> int | None:
    """Ingest a claimed upload and return its chat id, or record the failed attempt and return None."""
    upload_id, file_path = upload["id"], upload["file_path"]
    async with conn.transaction():
        if not await ChatUpload.lock_claim(conn, upload_id, upload["claimed_at"]):
            logger.warning(f"Chat upload {upload_id} was claimed by another worker, skipping")
            return None
        try:
            # Savepoint: a failure rolls the chat back but keeps the lock on the upload
            async with asyncio.timeout(UPLOAD_TIMEOUT), conn.transaction():
                if upload["chat_source"] != "telegram":
                    raise ValueError(f"Unsupported chat source {upload['chat_source']!r}")
                export = await s3_get_object(s3=s3_client, client=client, bucket=bucket, key=file_path)
                if export is None:
                    raise FileNotFoundError(f"Failed to fetch file {file_path!r} from S3 for chat upload {upload_id}")
                group = TelegramGroup.load(export)
                del export  # as large as the parsed messages
                await _lock_chat_ingest(conn, upload["uploaded_by"], upload["chat_type_id"], str(group.group_id))
                chat_id = await group.save(conn=conn, created_by=upload["uploaded_by"])
                await ChatUpload.mark_processed(conn, chat_id=chat_id, upload_id=upload_id)
            return chat_id
        except Exception as e:
            safe_err = _redact_urls(error_text(e))
            logger.error(f"Failed to process chat upload {upload_id} ({file_path!r}): {safe_err}")
            error_count = await ChatUpload.mark_error(conn, upload_id=upload_id)
            if error_count >= max_retries:
                logger.warning(
                    f"Chat upload {upload_id} failed {error_count} times, "
                    f"no longer retried (MAX_INGESTION_RETRIES={max_retries})"
                )
            return None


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
    """
    Process up to `limit` pending uploads, each in its own transaction, and return their chat ids.
    Call it outside a transaction: a claim must be committed to survive a killed worker.
    """
    if conn.is_in_transaction():
        raise RuntimeError("process_uploads must be called outside a transaction")
    _logs = logger or logs
    _max_retries = env.MAX_INGESTION_RETRIES if max_retries is None else max_retries
    bucket = env.CHAT_UPLOADS_S3_BUCKET
    if not bucket:
        raise ValueError("CHAT_UPLOADS_S3_BUCKET must be set")
    for upload_id in await ChatUpload.fail_abandoned(conn):
        _logs.error(f"Chat upload {upload_id} was abandoned by its worker, counted as a failed attempt")
    nb_pending = min(limit, await ChatUpload.count_pending(conn, max_retries=_max_retries))
    if not nb_pending:
        _logs.debug("No pending chat uploads to process.")
        return []
    _logs.info(f"Found {nb_pending} pending chat uploads to process.")

    tried: list[int] = []
    chat_ids: list[int] = []
    for _ in track(range(nb_pending), disable=not show_progress, show_speed=True, description="Uploads..."):
        upload = await ChatUpload.claim(conn, max_retries=_max_retries, exclude=tried)
        if upload is None:
            break
        tried.append(upload["id"])
        chat_id = await _process_upload(
            client, conn, s3_client, upload, bucket=bucket, max_retries=_max_retries, logger=_logs
        )
        if chat_id is not None:
            chat_ids.append(chat_id)
    return chat_ids
