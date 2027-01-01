from collections import Counter
from collections.abc import Sequence
import datetime as dt
import itertools
from typing import TypedDict
import uuid

import asyncpg

from polarsen.db import GroupMethod
from .v2 import (
    ConversationSegResult,
    SortingConflictError,
    get_days_to_group,
    save_discussions,
    update_chat_status,
)

__all__ = (
    "Batch",
    "BatchDay",
    "BatchMessage",
    "InvalidDiscussionsError",
    "PendingDay",
    "SortingConflictError",
    "get_next_batch",
    "save_batch",
)

GROUPING_AGENT = GroupMethod(name="agent", internal_code="agent")

# About 15,000 tokens: a batch must fit what an agent reads at once
MAX_BATCH_CHARS = 40_000


class InvalidDiscussionsError(ValueError):
    """Raised when discussions do not hold each message of their batch exactly once."""


class BatchDay(TypedDict):
    """Messages of one day, from the one after `after_id` up to `last_id`."""

    day: dt.date
    after_id: int
    last_id: int


class BatchMessage(TypedDict):
    id: int
    time: str
    user: str | None
    message: str
    reply_to_id: int | None


class PendingDay(BatchDay):
    messages: list[BatchMessage]


class Batch(TypedDict):
    days: list[PendingDay]
    remaining_messages: int


_PENDING_MESSAGES = """
                    SELECT cm.id,
                           d.day,
                           to_char(cm.sent_at AT TIME ZONE 'UTC', 'HH24:MI') AS time,
                           cu.username                                       AS user,
                           cm.message,
                           cm.reply_to_id,
                           d.after_id,
                           cm.sent_at,
                           count(*) OVER (PARTITION BY d.day)                AS nb_day,
                           count(*) OVER ()                                  AS nb_total
                    FROM unnest($2::date[], $3::bigint[]) AS d(day, after_id)
                             JOIN general.chat_messages cm ON cm.sent_at::date = d.day AND cm.id > d.after_id
                             LEFT JOIN general.chat_users cu ON cu.id = cm.chat_user_id
                    WHERE cm.chat_id = $1
                      AND cm.message <> ''
                    ORDER BY d.day, cm.id
                    LIMIT $4
                    """


async def _check_sorter(conn: asyncpg.Connection, chat_id: int, user_id: int, *, lock: bool = False) -> None:
    """Raise unless the owner's agent may sort the chat; `lock` keeps it so until the transaction ends."""
    # The chat first, then its owner: every writer takes these locks in this order
    if lock:
        try:
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SELECT FROM general.chats WHERE id = $1 FOR UPDATE", chat_id)
            await conn.execute("SELECT FROM general.users WHERE id = $1 FOR SHARE", user_id)
        except asyncpg.LockNotAvailableError:
            raise SortingConflictError(f"Chat {chat_id} is being written to, try again in a minute") from None
    row = await conn.fetchrow(
        """
        SELECT u.sorter, c.meta ->> 'status' AS status
        FROM general.chats c
                 JOIN general.users u ON u.id = c.created_by
        WHERE c.id = $1
          AND c.created_by = $2
          AND NOT c.quarantined
        """,
        chat_id,
        user_id,
    )
    if row is None:
        raise SortingConflictError(f"Chat {chat_id} is gone")
    if row["sorter"] != "agent":
        raise SortingConflictError("Polarsen sorts the messages of this account: choose the agent as its sorter first")
    if row["status"] == "processing":
        raise SortingConflictError(f"Polarsen is still sorting chat {chat_id}, try again in a few minutes")


async def get_next_batch(conn: asyncpg.Connection, chat_id: int, user_id: int, limit: int) -> Batch:
    """
    Return the oldest messages left to sort: whole days holding up to `limit` messages, or the start of a larger day.

    The batch is not reserved: `save_batch` refuses the later of two answers to it. An import between the two may
    rename a sender or link a reply, and the discussions then keep the names read here.
    """
    await _check_sorter(conn, chat_id, user_id)
    pending = await get_days_to_group(conn, chat_id)
    rows = await conn.fetch(_PENDING_MESSAGES, chat_id, list(pending), list(pending.values()), limit)
    if not rows:
        async with conn.transaction():
            await _check_sorter(conn, chat_id, user_id, lock=True)
            if await update_chat_status(conn, chat_id):
                return {"days": [], "remaining_messages": 0}
        raise SortingConflictError(f"Chat {chat_id} has just received messages, try again")

    sizes = itertools.accumulate(len(row["message"]) for row in rows)
    rows = [row for i, (row, size) in enumerate(zip(rows, sizes)) if i == 0 or size <= MAX_BATCH_CHARS]
    by_day = [(day, list(items)) for day, items in itertools.groupby(rows, key=lambda row: row["day"])]
    if len(by_day) > 1 and len(by_day[-1][1]) < by_day[-1][1][0]["nb_day"]:
        by_day.pop()
    days: list[PendingDay] = [
        {
            "day": day,
            "after_id": items[0]["after_id"],
            "last_id": items[-1]["id"],
            "messages": [
                {
                    "id": row["id"],
                    "time": row["time"],
                    "user": row["user"],
                    "message": row["message"],
                    "reply_to_id": row["reply_to_id"],
                }
                for row in sorted(items, key=lambda row: (row["sent_at"], row["id"]))
            ],
        }
        for day, items in by_day
    ]
    return {"days": days, "remaining_messages": rows[0]["nb_total"] - sum(len(day["messages"]) for day in days)}


def _check_discussions(discussions: Sequence[ConversationSegResult], day_by_id: dict[int, dt.date]) -> None:
    """Raise with every problem at once, naming messages by id and discussions by position, never by their text."""
    placed = Counter(msg_id for discussion in discussions for msg_id in discussion["ids"])
    problems = {
        "messages in no discussion": sorted(day_by_id.keys() - placed.keys()),
        "messages used more than once": sorted(msg_id for msg_id, count in placed.items() if count > 1),
        "messages not in this batch": sorted(placed.keys() - day_by_id.keys()),
        "discussions without messages (by position, from 1)": [
            i for i, discussion in enumerate(discussions, 1) if not discussion["ids"]
        ],
        "discussions over several days (by position, from 1)": [
            i
            for i, discussion in enumerate(discussions, 1)
            if len({day_by_id[msg_id] for msg_id in discussion["ids"] if msg_id in day_by_id}) > 1
        ],
    }
    found = [f"{problem}: {items}" for problem, items in problems.items() if items]
    if found:
        raise InvalidDiscussionsError("; ".join(found))


async def save_batch(
    conn: asyncpg.Connection,
    chat_id: int,
    user_id: int,
    days: Sequence[BatchDay],
    discussions: Sequence[ConversationSegResult],
) -> bool:
    """Save an agent's discussions for a whole batch, or nothing, and return whether the chat is fully sorted."""
    async with conn.transaction():
        await _check_sorter(conn, chat_id, user_id, lock=True)
        pending = await get_days_to_group(conn, chat_id)
        rows = await conn.fetch(
            """
            SELECT cm.id, b.day
            FROM unnest($2::date[], $3::bigint[], $4::bigint[]) AS b(day, after_id, last_id)
                     JOIN general.chat_messages cm
                          ON cm.sent_at::date = b.day AND cm.id > b.after_id AND cm.id <= b.last_id
            WHERE cm.chat_id = $1
              AND cm.message <> ''
            ORDER BY cm.id
            """,
            chat_id,
            [day["day"] for day in days],
            [day["after_id"] for day in days],
            [day["last_id"] for day in days],
        )
        day_by_id: dict[int, dt.date] = {row["id"]: row["day"] for row in rows}
        last_ids = {day: msg_id for msg_id, day in day_by_id.items()}
        if (
            not days
            or len({day["day"] for day in days}) < len(days)
            or any(pending.get(day["day"]) != day["after_id"] for day in days)
            or any(last_ids.get(day["day"]) != day["last_id"] for day in days)
        ):
            raise SortingConflictError("This batch is outdated or already saved, ask for the next one")
        _check_discussions(discussions, day_by_id)

        method_id = await GROUPING_AGENT.upsert(conn)
        run_id = uuid.uuid4()
        for day in days:
            await save_discussions(
                conn,
                [discussion for discussion in discussions if day_by_id[discussion["ids"][0]] == day["day"]],
                chat_id=chat_id,
                day=day["day"],
                last_msg_id=day["last_id"],
                group_method_id=method_id,
                run_id=run_id,
            )
        return await update_chat_status(conn, chat_id)
