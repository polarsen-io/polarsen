import asyncio
from collections.abc import Sequence
import contextlib
from pathlib import Path
from typing import TypedDict, cast
import os

import asyncpg
import botocore.client
import msgspec
import niquests


from polarsen import env
from polarsen.ai.conversations import v2
from polarsen.ai.embeddings import DEFAULT_EMBEDDING_MODEL, EmbeddingGroup, gen_groups_embeddings
from polarsen.common.utils import get_source_from_model, AISource
from polarsen.db import DbChat, MessageGroup, MistralGroupEmbeddings
from polarsen.db.crypto import decrypt_secret
from polarsen.db.utils import error_text
from polarsen.logs import logs, WorkerLoggerAdapter
from .ingest import process_uploads

__all__ = ("process_chat_worker", "process_chat_groups_worker", "process_embeddings_worker", "DEFAULT_EMBEDDING_MODEL")

# Health file touched on each loop iteration to signal liveness (e.g., for container health checks)
HEALTH_FILE = Path(os.environ.get("HEALTH_FILE", "/tmp/health"))


async def process_chat_worker(
    pool: asyncpg.pool.Pool,
    s3_client: botocore.client.BaseClient,
    worker_id: int,
    limit: int = 1,
    sleep_no_data: int = 5,
):
    """
    Worker to process chat uploads.
    This will run indefinitely, processing `limit` uploads at a time.
    If no uploads are found, it will sleep for `sleep_no_data` seconds.
    """
    worker_log = WorkerLoggerAdapter(logs, {"worker_id": worker_id, "worker_type": "UploadWorker"})

    async with pool.acquire() as proxy:
        # asyncpg 0.32 types acquire() as a PoolConnectionProxy
        conn = cast(asyncpg.Connection, proxy)
        async with niquests.AsyncSession() as session:
            worker_log.info(f"Worker {worker_id}: starting listener")
            try:
                while True:
                    HEALTH_FILE.touch()
                    _chat_ids = await process_uploads(
                        client=session,
                        conn=conn,
                        s3_client=s3_client,
                        show_progress=False,
                        limit=limit,
                        logger=worker_log,
                    )
                    if not _chat_ids:
                        await asyncio.sleep(sleep_no_data)
            except KeyboardInterrupt:
                worker_log.debug("Received KeyboardInterrupt, exiting...")


class PendingChat(TypedDict):
    id: int
    created_by: int | None
    source: AISource
    api_key: str | None
    user_id: int


def _redact_secret(message: str, secret: str | None) -> str:
    """Scrub a decrypted API key (raw and escaped forms) from exception text before logging or storing it."""
    if not secret:
        return message
    stripped = secret.strip()
    candidates = {
        secret,
        stripped,
        repr(secret),
        repr(secret.encode("utf-8", errors="ignore")),
        secret.encode("unicode_escape").decode("ascii"),
        stripped.encode("unicode_escape").decode("ascii"),
    }
    for candidate in sorted((c for c in candidates if c), key=len, reverse=True):
        message = message.replace(candidate, "[REDACTED]")
    return message


def _pick_source(
    keyed: Sequence[AISource], sources: Sequence[AISource], selected_model: str | None, attempts: int
) -> AISource:
    """Rank `keyed` sources, the selected model's first, and move to the next one after each failed attempt."""
    ranked = [source for source in sources if source in keyed]
    if not ranked:
        return sources[0]
    if selected_model:
        with contextlib.suppress(ValueError):
            selected = get_source_from_model(selected_model)
            ranked.sort(key=lambda source: source != selected)
    return ranked[attempts % len(ranked)]


async def _get_chats_not_grouped(
    conn: asyncpg.Connection, sources: Sequence[AISource], limit: int = 1, only_with_keys: bool = True
) -> list[PendingChat]:
    """
    Lock chats awaiting grouping, with a source among `sources` and its key; `only_with_keys` skips keyless owners.

    Owners who sort with their own agent are skipped, and cannot switch to it until the caller's transaction ends.
    """
    records = await conn.fetch(
        """
        SELECT mg.id, mg.created_by, u.id AS user_id, u.meta ->> 'selected_model' AS selected_model, k.api_keys,
               COALESCE((mg.meta ->> 'attempts')::int, 0) AS attempts
        FROM general.chats mg
                 LEFT JOIN general.users u ON u.id = mg.created_by
                 CROSS JOIN LATERAL (SELECT jsonb_object_agg(source, BTRIM(u.api_keys ->> source)) AS api_keys
                                     FROM unnest($2::text[]) AS source
                                     WHERE NULLIF(BTRIM(u.api_keys ->> source), '') IS NOT NULL) k
        WHERE NOT mg.quarantined
          AND u.sorter IS DISTINCT FROM 'agent'
          AND (mg.meta ->> 'status' IS NULL OR mg.meta ->> 'status' NOT IN ('processing', 'done', 'failed'))
          AND COALESCE((mg.meta ->> 'retry_after')::timestamptz, '-infinity') <= now()
          AND CASE WHEN $3 THEN k.api_keys IS NOT NULL ELSE TRUE END
        ORDER BY mg.id
            FOR UPDATE OF mg SKIP LOCKED
        LIMIT $1
        """,
        limit,
        list(sources),
        only_with_keys,
    )
    # Chats first, then owners: every writer takes these locks in this order
    owners = await conn.fetch(
        "SELECT id FROM general.users WHERE id = ANY($1) AND sorter = 'polarsen' ORDER BY id FOR SHARE",
        [r["user_id"] for r in records],
    )
    owner_ids = {owner["id"] for owner in owners}
    chats: list[PendingChat] = []
    for r in records:
        if r["user_id"] is not None and r["user_id"] not in owner_ids:
            continue
        api_keys: dict[AISource, str] = r["api_keys"] or {}
        source = _pick_source(tuple(api_keys), sources, r["selected_model"], r["attempts"])
        chats.append(
            {
                "id": r["id"],
                "created_by": r["created_by"],
                "source": source,
                "api_key": api_keys.get(source),
                "user_id": r["user_id"],
            }
        )
    return chats


async def process_chat_groups_worker(
    pool: asyncpg.pool.Pool,
    params: v2.ParamsV2,
    worker_id: int = 0,  # Id of the worker for logs
    limit: int = 1,
    sleep_no_data: int = 5,  # Time to sleep when no data is found
    timeout: int = 60,
    run_forever: bool = True,  # Should break or not after 1 pass
    only_with_keys: bool = True,  # Only process chats where the user has an API key
):
    """
    Worker to process chat grouping into discussions.
    This will run indefinitely (unless `run_forever` is False), processing `limit` chats at a time.
    If no chats are found, it will sleep for `sleep_no_data` seconds.
    Chats being processed will be marked as 'processing' to avoid double processing by other worker.
    When `only_with_keys` is True, only chats where the user has an API key for a usable source will be processed.
    This is useful when no global API key is set.
    """
    worker_log = WorkerLoggerAdapter(logs, {"worker_id": worker_id, "worker_type": "ChatGroupWorker"})
    _model_name, _agent_name = params.get("model_name"), params.get("agent_name")
    # Otherwise each chat gets the default model of a source its owner has a key for
    _fixed_model = bool(_model_name or _agent_name)
    _sources: tuple[AISource, ...] = (
        (get_source_from_model(model_name=_model_name, agent_name=_agent_name),)
        if _fixed_model
        else tuple(v2.SEGMENTATION_MODELS)
    )
    async with pool.acquire() as proxy:
        # asyncpg 0.32 types acquire() as a PoolConnectionProxy
        conn = cast(asyncpg.Connection, proxy)
        worker_log.debug("Starting work loop")
        _processing_ids: set[int] | None = None
        try:
            while True:
                HEALTH_FILE.touch()
                async with conn.transaction():
                    _chats = await _get_chats_not_grouped(
                        conn, sources=_sources, limit=limit, only_with_keys=only_with_keys
                    )
                    _processing_ids = {_chat["id"] for _chat in _chats}
                    if _processing_ids:
                        await DbChat.set_is_processing(conn, list(_processing_ids))
                # Outside the transaction, which locks the chats it skips
                if not _chats:
                    worker_log.debug("No chats to process, sleeping...")
                    await asyncio.sleep(sleep_no_data)
                    if not run_forever:
                        break
                    continue
                for _chat in _chats:
                    _chat_id = _chat["id"]
                    _api_key: str | None = None
                    _params: v2.ParamsV2 = (
                        params if _fixed_model else {**params, "model_name": v2.SEGMENTATION_MODELS[_chat["source"]]}
                    )
                    worker_log.debug(f"Processing chat {_chat_id} with {_params.get('model_name')!r}")
                    try:
                        _api_key = decrypt_secret(_chat["api_key"]) if _chat["api_key"] else None
                        await v2.run_group_messages(
                            conn=conn,
                            show_progress=False,
                            chat_id=_chat_id,
                            api_key=_api_key,
                            user_id=_chat["user_id"],
                            timeout=timeout,
                            **_params,
                        )
                    except v2.SortingConflictError as e:
                        # Not a failure: go on with what the others left
                        worker_log.warning(str(e))
                        await v2.update_chat_status(conn, _chat_id)
                        _processing_ids.remove(_chat_id)
                    except Exception as e:
                        safe_err = _redact_secret(error_text(e), _api_key)
                        worker_log.error(f"Error processing chat {_chat_id}: {safe_err}")
                        _results = await DbChat.set_processing_error(
                            conn,
                            [_chat_id],
                            message=safe_err,
                            max_retries=env.MAX_INGESTION_RETRIES,
                            base_delay=env.INGESTION_RETRY_BASE_DELAY,
                            max_delay=env.INGESTION_RETRY_MAX_DELAY,
                        )
                        for _result in _results:
                            if _result["status"] == "failed":
                                worker_log.warning(
                                    f"Chat {_result['id']} ({_result['internal_code']}) failed "
                                    f"{_result['attempts']} times, giving up "
                                    f"(MAX_INGESTION_RETRIES={env.MAX_INGESTION_RETRIES})"
                                )
                        _processing_ids.remove(_chat_id)
                        if not run_forever:
                            raise e
                    else:
                        worker_log.debug(f"Successfully processed chat {_chat_id}")
                        await DbChat.set_processing_done(conn, [_chat_id])
                        _processing_ids.remove(_chat_id)
        except BaseException:
            if _processing_ids:
                worker_log.debug(f"Caught an exception, resetting {len(_processing_ids)}")
                await asyncio.shield(DbChat.reset_processing(conn, list(_processing_ids)))
            raise


async def _get_groups_not_embedded(conn: asyncpg.Connection, limit: int = 1) -> list[EmbeddingGroup]:
    """
    Get chat groups that do not have embeddings yet - i.e., no relation exists in ai.mistral_group_embeddings -
    and lock them for processing.
    """
    records = await conn.fetch(
        """
        SELECT mg.id, mg.title, mg.summary, msg.messages, c.created_by AS user_id
        FROM ai.message_groups mg
        LEFT JOIN ai.mistral_group_embeddings cge ON cge.group_id = mg.id
        LEFT JOIN general.chats c ON c.id = mg.chat_id
        LEFT JOIN LATERAL (
            SELECT COALESCE(ARRAY_AGG(cm.message ORDER BY cm.sent_at), '{}'::text[]) AS messages
            FROM ai.message_group_chats m
                     JOIN general.chat_messages cm ON cm.id = m.msg_id AND cm.chat_id = mg.chat_id
            WHERE m.group_id = mg.id
              AND m.chat_id = mg.chat_id
              AND cm.message <> ''
            ) msg ON TRUE
              -- Ignoring groups currently processing or that exhausted their retries
        WHERE COALESCE(mg.meta ->> 'embeddings_status', '') NOT IN ('processing', 'failed')
             AND NOT COALESCE(c.quarantined, FALSE)
             AND COALESCE((mg.meta ->> 'retry_after')::timestamptz, '-infinity') <= now()
             -- Only groups without embeddings yet
             AND cge.id IS NULL
        ORDER BY mg.id
            FOR UPDATE OF mg SKIP LOCKED
        LIMIT $1
        """,
        limit,
    )
    return [msgspec.convert(dict(row), EmbeddingGroup) for row in records]


async def process_embeddings_worker(
    pool: asyncpg.pool.Pool,
    worker_id: int = 0,
    chunk_size: int = 100,
    sleep_no_data: int = 5,
    timeout: int = 60,
    run_forever: bool = True,
    embedding_model: str = DEFAULT_EMBEDDING_MODEL,
):
    worker_log = WorkerLoggerAdapter(logs, {"worker_id": worker_id, "worker_type": "EmbeddingWorker"})
    async with pool.acquire() as proxy:
        # asyncpg 0.32 types acquire() as a PoolConnectionProxy
        conn = cast(asyncpg.Connection, proxy)
        worker_log.info("Starting embedding work loop")
        _processing_ids: set[int] | None = None
        try:
            while True:
                HEALTH_FILE.touch()
                async with conn.transaction():
                    _groups = await _get_groups_not_embedded(conn, limit=chunk_size)
                    _group_ids = [_group["id"] for _group in _groups]
                    if _group_ids:
                        _processing_ids = set(_group_ids)
                        await MessageGroup.set_is_processing(conn, _group_ids)
                if not _groups:
                    worker_log.debug("No groups found, sleeping...")
                    await asyncio.sleep(sleep_no_data)
                    if not run_forever:
                        break
                    continue
                failed_group_ids: list[int] = []
                try:
                    await gen_groups_embeddings(
                        conn,
                        groups=_groups,
                        model_name=embedding_model,
                        timeout=timeout,
                        failed_group_ids=failed_group_ids,
                    )
                except Exception as e:
                    safe_err = _redact_secret(error_text(e), env.MISTRAL_API_KEY)
                    worker_log.error(f"Error processing {len(_groups)} groups: {safe_err}")
                    # Keep already-embedded groups marked done, charge only the failing user's groups,
                    # and reset subsequent users' untouched groups so they keep their retry budget.
                    done_ids = await MistralGroupEmbeddings.get_embedded_group_ids(conn, _group_ids)
                    if done_ids:
                        await MessageGroup.set_processing_done(conn, list(done_ids))
                    if failed_group_ids:
                        failed_ids = [gid for gid in failed_group_ids if gid not in done_ids]
                        untouched_ids = [gid for gid in _group_ids if gid not in done_ids and gid not in failed_ids]
                    else:
                        failed_ids = [gid for gid in _group_ids if gid not in done_ids]
                        untouched_ids = []
                    if failed_ids:
                        _results = await MessageGroup.set_processing_error(
                            conn,
                            failed_ids,
                            message=safe_err,
                            max_retries=env.MAX_INGESTION_RETRIES,
                            base_delay=env.INGESTION_RETRY_BASE_DELAY,
                            max_delay=env.INGESTION_RETRY_MAX_DELAY,
                        )
                        for _result in _results:
                            if _result["status"] == "failed":
                                worker_log.warning(
                                    f"Group {_result['id']} ({_result['internal_code']}) failed "
                                    f"{_result['attempts']} times, giving up "
                                    f"(MAX_INGESTION_RETRIES={env.MAX_INGESTION_RETRIES})"
                                )
                    if untouched_ids:
                        await MessageGroup.reset_processing(conn, untouched_ids)
                    _processing_ids = None  # Clear to prevent reset in outer except block
                    if not run_forever:
                        raise e
                else:
                    worker_log.debug(f"Successfully processed {len(_groups)} groups")
                    await MessageGroup.set_processing_done(conn, _group_ids)
                    _processing_ids = None

                if not run_forever:
                    break

        except BaseException:
            if _processing_ids:
                worker_log.debug(f"Caught an exception, resetting {len(_processing_ids)}")
                # Preserve done status for any groups whose embeddings were already written before cancellation.
                done_ids = await asyncio.shield(
                    MistralGroupEmbeddings.get_embedded_group_ids(conn, list(_processing_ids))
                )
                if done_ids:
                    await asyncio.shield(MessageGroup.set_processing_done(conn, list(done_ids)))
                remaining_ids = [gid for gid in _processing_ids if gid not in done_ids]
                if remaining_ids:
                    await asyncio.shield(MessageGroup.reset_processing(conn, remaining_ids))
            raise
