import datetime as dt
import itertools
from typing import NotRequired, TypedDict

import asyncpg
import msgspec
from rich.progress import track

from polarsen.common.models import mistral
from polarsen.db import MessageGroup, MistralGroupEmbeddings, Requests
from polarsen.logs import logs

__all__ = (
    "DEFAULT_EMBEDDING_MODEL",
    "EmbeddingGroup",
    "gen_embeddings",
    "gen_group_embeddings",
    "gen_groups_embeddings",
)

DEFAULT_EMBEDDING_MODEL = "mistral-embed"


class EmbeddingGroup(TypedDict):
    id: int
    title: str
    summary: str
    messages: list[str]
    user_id: int
    day: NotRequired[dt.date]


async def get_groups(
    conn: asyncpg.Connection,
    chat_id: int,
    force: bool = False,
    days: list[dt.date] | None = None,
    from_date: dt.date | None = None,
) -> list[EmbeddingGroup]:
    query = """
            SELECT g.id,
                   g.summary,
                   g.title,
                   msg.messages,
                   (g.meta ->> 'day')::DATE AS day,
                   c.created_by             AS user_id
            FROM ai.message_groups g
                     LEFT JOIN general.chats c ON c.id = g.chat_id
                     LEFT JOIN LATERAL (
                SELECT COALESCE(ARRAY_AGG(cm.message ORDER BY cm.sent_at), '{}'::text[]) AS messages
                FROM ai.message_group_chats m
                         JOIN general.chat_messages cm ON cm.id = m.msg_id AND cm.chat_id = g.chat_id
                WHERE m.group_id = g.id
                  AND m.chat_id = g.chat_id
                  AND cm.message <> ''
                ) msg ON TRUE
                     LEFT JOIN ai.mistral_group_embeddings e ON e.group_id = g.id
            WHERE ($1 IS TRUE OR e.embedding IS NULL)
              AND ($2::DATE[] IS NULL OR (g.meta ->> 'day')::DATE = ANY ($2))
              AND ($3::DATE IS NULL OR (g.meta ->> 'day')::DATE >= $3)
              AND g.chat_id = $4
              AND NOT COALESCE(c.quarantined, FALSE)
            ORDER BY g.meta ->> 'day'
            """
    data = await conn.fetch(query, force, days, from_date, chat_id)
    return [msgspec.convert(dict(row), EmbeddingGroup) for row in data]


def _get_embed_input_from_group(group: EmbeddingGroup) -> str:
    return " ".join([group["title"], group["summary"]] + group["messages"])


async def gen_groups_embeddings(
    conn: asyncpg.Connection,
    groups: list[EmbeddingGroup],
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    *,
    api_key: str | None = None,
    timeout: float = 60,
    failed_group_ids: list[int] | None = None,
):
    """Bulk generate embeddings for message groups and save them to the database."""
    if model_name != DEFAULT_EMBEDDING_MODEL:
        raise ValueError(f"Model {model_name!r} is not supported for embeddings generation")

    # Group by user so token usage is tracked per user (sort first since groupby only merges adjacent keys)
    sorted_groups = sorted(groups, key=lambda g: g["user_id"])
    for user_id, user_groups in itertools.groupby(sorted_groups, key=lambda g: g["user_id"]):
        user_groups_list = list(user_groups)
        # An earlier user's request may have taken a while: never send the text of a chat deleted meanwhile
        existing = await MessageGroup.get_existing_ids(conn, [group["id"] for group in user_groups_list])
        user_groups_list = [group for group in user_groups_list if group["id"] in existing]
        if not user_groups_list:
            continue
        all_inputs = [_get_embed_input_from_group(group) for group in user_groups_list]
        try:
            embeddings, tokens = await mistral.fetch_embeddings(
                inputs=all_inputs, model_name=model_name, api_key=api_key, timeout=timeout
            )
            if len(user_groups_list) != len(embeddings):
                raise ValueError(
                    f"Number of embeddings {len(embeddings)} does not match number of groups {len(user_groups_list)}"
                )
            embedding_records = [
                MistralGroupEmbeddings(group_id=group["id"], embedding=embedding)
                for group, embedding in zip(user_groups_list, embeddings)
            ]
            await MistralGroupEmbeddings.bulk_save(conn, embeddings=embedding_records)
            await Requests.load("embedding", tokens, user_id=user_id).save(conn)
        except Exception:
            if failed_group_ids is not None:
                failed_group_ids.extend(group["id"] for group in user_groups_list)
            raise


async def gen_group_embeddings(
    conn: asyncpg.Connection,
    user_id: int,
    group: EmbeddingGroup,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    api_key: str | None = None,
    timeout: float = 60,
):
    """Generate embeddings for a given group and save them to the database."""
    if model_name != DEFAULT_EMBEDDING_MODEL:
        raise ValueError(f"Model {model_name!r} is not supported for embeddings generation")
    inputs = [_get_embed_input_from_group(group)]
    embeddings, tokens = await mistral.fetch_embeddings(
        inputs=inputs, model_name=model_name, api_key=api_key, timeout=timeout
    )
    await MistralGroupEmbeddings(
        group_id=group["id"],
        embedding=embeddings[0],
    ).save(conn)

    await Requests.load("embedding", tokens, user_id=user_id).save(conn)


async def gen_embeddings(
    conn: asyncpg.Connection,
    chat_id: int,
    user_id: int,
    force: bool = False,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    show_progress: bool = False,
    days: list[dt.date] | None = None,
    from_date: dt.date | None = None,
):
    groups = await get_groups(conn, chat_id=chat_id, force=force, days=days, from_date=from_date)
    nb_groups = len(groups)
    logs.info(f"Found {nb_groups} groups to process")

    for i, group in enumerate(track(groups, show_speed=True, disable=not show_progress)):
        logs.debug(f"Processing group {group['id']} ({group.get('day')}) ({i}/{nb_groups})")
        await gen_group_embeddings(conn, model_name=model_name, group=group, user_id=user_id)
