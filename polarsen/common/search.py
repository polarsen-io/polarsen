import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Protocol, TypedDict

import asyncpg
import msgspec

from polarsen.db import UsageToken
from .models import mistral
from .utils import AISource, detect_rejected_key


class EmbeddingsFn(Protocol):
    def __call__(
        self, inputs: str | list[str], *, api_key: str | None = None
    ) -> Awaitable[tuple[list[list[float]], UsageToken]]: ...


_EMBEDDINGS_FNS: dict[AISource, Callable[..., Awaitable[tuple[list[list[float]], UsageToken]]]] = {
    "mistral": mistral.fetch_embeddings,
}

_SEARCH_EMBEDDINGS_QUERY = """
                           select group_id,
                                  g.summary,
                                  g.title,
                                  (embedding <=> $1)       as distance,
                                  (g.meta ->> 'day')::date as day,
                                  _messages.messages
                           from ai.mistral_group_embeddings
                                    left join ai.message_groups g on g.id = group_id
                                    left join lateral (
                               select coalesce(
                                              jsonb_agg(
                                                      jsonb_build_object(
                                                              'id', cm.id,
                                                              'user', cu.username,
                                                              'message', cm.message,
                                                              'sent_at', (cm.sent_at at time zone 'UTC')::text,
                                                              'reply_to_id', cm.reply_to_id
                                                      )
                                              ),
                                              '[]'::jsonb
                                      ) as messages
                               from ai.message_group_chats mgc
                                        join general.chat_messages cm
                                             on cm.id = mgc.msg_id and cm.chat_id = g.chat_id
                                        left join general.chat_users cu on cu.id = cm.chat_user_id
                               where mgc.group_id = g.id

                               ) _messages on true
                           where g.chat_id = $3
                           ORDER BY 1 - (embedding <=> $1) desc
                           limit $2
                           """


class ChatMessage(TypedDict):
    id: int
    user: str
    message: str
    sent_at: str
    reply_to_id: int | None


class CloseEmbedding(TypedDict):
    group_id: int
    summary: str
    title: str
    distance: float
    day: dt.date
    messages: list[ChatMessage]


class ScopedCloseEmbedding(CloseEmbedding):
    chat_id: int
    chat_name: str


_SEARCH_USER_EMBEDDINGS_QUERY = """
WITH top_groups AS (
    SELECT g.chat_id,
           c.name                   AS chat_name,
           e.group_id,
           g.summary,
           g.title,
           (e.embedding <=> $1)     AS distance,
           (g.meta ->> 'day')::date AS day
    FROM ai.mistral_group_embeddings e
             JOIN ai.message_groups g ON g.id = e.group_id
             JOIN general.chats c ON c.id = g.chat_id
    WHERE c.created_by = $3
      AND NOT c.quarantined
      AND ($4::bigint[] IS NULL OR c.id = ANY($4))
      AND ($5::bigint IS NULL OR c.id = $5)
    ORDER BY (e.embedding <=> $1) ASC
    LIMIT $2
)
SELECT tg.chat_id,
       tg.chat_name,
       tg.group_id,
       tg.summary,
       tg.title,
       tg.distance,
       tg.day,
       _messages.messages
FROM top_groups tg
         LEFT JOIN LATERAL (
    SELECT COALESCE(
                   jsonb_agg(
                           jsonb_build_object(
                                   'id', cm.id,
                                   'user', cu.username,
                                   'message', cm.message,
                                   'sent_at', (cm.sent_at AT TIME ZONE 'UTC')::text,
                                   'reply_to_id', cm.reply_to_id
                           ) ORDER BY cm.sent_at, cm.id
                   ),
                   '[]'::jsonb
           ) AS messages
    FROM ai.message_group_chats mgc
             JOIN general.chat_messages cm
                  ON cm.id = mgc.msg_id AND cm.chat_id = tg.chat_id
             LEFT JOIN general.chat_users cu ON cu.id = cm.chat_user_id
    WHERE mgc.group_id = tg.group_id
      AND mgc.chat_id = tg.chat_id
    ) _messages ON TRUE
ORDER BY tg.distance ASC
"""


async def search_close_messages(
    conn: asyncpg.Connection,
    chat_id: int,
    question: str,
    model_name: AISource = "mistral",
    limit: int = 3,
    api_key: str | None = None,
) -> list[CloseEmbedding]:
    """Embed question and return the closest message groups in chat_id."""
    embeddings_fn = _EMBEDDINGS_FNS[model_name]
    with detect_rejected_key(model_name):
        embeddings, _ = await embeddings_fn(question, api_key=api_key)
    results = await conn.fetch(_SEARCH_EMBEDDINGS_QUERY, embeddings[0], limit, chat_id)
    return [msgspec.convert(dict(x), CloseEmbedding) for x in results]


async def search_user_messages(
    conn: asyncpg.Connection,
    *,
    user_id: int,
    query: str,
    allowed_chat_ids: list[int] | None = None,
    chat_id: int | None = None,
    model_name: AISource = "mistral",
    limit: int = 5,
    api_key: str | None = None,
) -> list[ScopedCloseEmbedding]:
    """Embed query once and return top-k message groups scoped in SQL to user_id and allowed chats."""
    embeddings_fn = _EMBEDDINGS_FNS[model_name]
    with detect_rejected_key(model_name):
        embeddings, _ = await embeddings_fn(query, api_key=api_key)
    rows = await conn.fetch(
        _SEARCH_USER_EMBEDDINGS_QUERY,
        embeddings[0],
        limit,
        user_id,
        allowed_chat_ids,
        chat_id,
    )
    return [msgspec.convert(dict(row), ScopedCloseEmbedding) for row in rows]
