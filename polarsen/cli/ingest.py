import asyncio
import logging
import re

import asyncpg
import botocore.client
import niquests
from rich.progress import track

from polarsen import env
from polarsen.db import ChatUpload, save_chat_export
from polarsen.db.utils import error_text
from polarsen.logs import logs
from polarsen.s3_utils import s3_get_object
from polarsen.sources import get_source
from polarsen.sources.base import ArchiveError

# Seconds before a stuck upload counts as failed; the retry of a failed one holds up the queue
UPLOAD_TIMEOUT = 15 * 60

_URL_RE = re.compile(r"https?://[^\s'\"]+")


def _redact_urls(message: str) -> str:
    """Drop URLs from logged error messages: S3 ones hold a signature and the file name."""
    return _URL_RE.sub("[URL REDACTED]", message)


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
) -> list[int]:
    """Ingest a claimed upload and return its chat ids, or record the failed attempt and return none."""
    upload_id, file_path = upload["id"], upload["file_path"]
    async with conn.transaction():
        if not await ChatUpload.lock_claim(conn, upload_id, upload["claimed_at"]):
            logger.warning(f"Chat upload {upload_id} was claimed by another worker, skipping")
            return []
        try:
            # Savepoint: a failure rolls all its chats back but keeps the lock on the upload
            async with asyncio.timeout(UPLOAD_TIMEOUT), conn.transaction():
                source = get_source(upload["chat_source"]) if upload["chat_source"] else None
                if source is None:
                    raise ValueError(f"Unsupported chat source {upload['chat_source']!r}")
                export = await s3_get_object(s3=s3_client, client=client, bucket=bucket, key=file_path)
                if export is None:
                    raise FileNotFoundError(f"Failed to fetch the file of chat upload {upload_id} from S3")
                chats = source.load(export, upload["filename"], codes=upload["chat_codes"])
                del export  # as large as the parsed messages; the reader drops it as soon as it can
                chat_ids: list[int] = []
                for chat in chats:
                    await _lock_chat_ingest(conn, upload["uploaded_by"], upload["chat_type_id"], chat.ref.code)
                    chat_id = await save_chat_export(
                        conn,
                        chat,
                        created_by=upload["uploaded_by"],
                        chat_type_id=upload["chat_type_id"],
                        stable_chat_ids=source.stable_chat_ids,
                    )
                    chat_ids.append(chat_id)
                if not chat_ids:
                    raise ArchiveError("The export holds none of the chosen conversations")
                await ChatUpload.mark_processed(conn, upload_id=upload_id, chat_ids=chat_ids)
            return chat_ids
        except Exception as e:
            safe_err = _redact_urls(error_text(e))
            logger.error(f"Failed to process chat upload {upload_id}: {safe_err}")
            # An unreadable export stays unreadable: its reason is kept for the user and it is not retried
            unreadable = isinstance(e, ArchiveError)
            error_count = await ChatUpload.mark_error(
                conn,
                upload_id=upload_id,
                message=safe_err if unreadable else None,
                final_count=max_retries if unreadable else None,
            )
            if error_count >= max_retries:
                logger.warning(
                    f"Chat upload {upload_id} failed {error_count} times, "
                    f"no longer retried (MAX_INGESTION_RETRIES={max_retries})"
                )
            return []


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
        chat_ids += await _process_upload(
            client, conn, s3_client, upload, bucket=bucket, max_retries=_max_retries, logger=_logs
        )
    return chat_ids
