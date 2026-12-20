import datetime as dt
from collections.abc import Awaitable, Callable
from typing import Protocol, TypedDict

import asyncpg
import msgspec

from polarsen.db import UsageToken
from .models import mistral


class EmbeddingsFn(Protocol):
    def __call__(
        self, inputs: str | list[str], *, api_key: str | None = None
    ) -> Awaitable[tuple[list[list[float]], UsageToken]]: ...


_EMBEDDINGS_FNS: dict[str, Callable[..., Awaitable[tuple[list[list[float]], UsageToken]]]] = {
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


async def search_close_messages(
    conn: asyncpg.Connection,
    chat_id: int,
    question: str,
    model_name: str = "mistral",
    limit: int = 3,
    api_key: str | None = None,
) -> list[CloseEmbedding]:
    """Embed question and return the closest message groups in chat_id."""
    embeddings_fn = _EMBEDDINGS_FNS[model_name]
    embeddings, _ = await embeddings_fn(question, api_key=api_key)
    results = await conn.fetch(_SEARCH_EMBEDDINGS_QUERY, embeddings[0], limit, chat_id)
    return [msgspec.convert(dict(x), CloseEmbedding) for x in results]
