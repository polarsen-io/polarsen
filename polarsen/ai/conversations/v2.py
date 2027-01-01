from collections.abc import Iterable
import datetime as dt
import json
import time
import uuid
from typing import NotRequired, TypedDict, Unpack

import asyncpg
import msgspec
from padwan_ai import ChatMessage, GeminiClient, GrokClient, MistralClient, OpenAIClient
from padwan_ai.gemini.models import CompletionBody, GenerationConfig
from rich.progress import track

from polarsen.common.models import gemini, mistral
from polarsen.common.models.utils import parse_json_response
from polarsen.common.utils import REASONING_OFF_MODELS, AISource, get_source_from_model, open_llm_client
from polarsen.db import DbChat, GroupMethod, MessageGroup, MessageGroupChat, Requests, UsageToken, get_unique_identifier
from polarsen.logs import logs


class _GeminiGenConfig(GenerationConfig, total=False):
    seed: int


__all__ = (
    "MessageLite",
    "ParamsV2",
    "SEGMENTATION_MODEL",
    "SEGMENTATION_MODELS",
    "SortingConflictError",
    "apply_conversation_segmentation",
    "get_days_to_group",
    "get_messages_by_dates",
    "save_discussions",
    "update_chat_status",
)

GROUPING_V2 = GroupMethod(name="v2", internal_code="v2")

BASE_TEMP = 0

# One small model per provider, in the order the worker falls back through an owner's keys
SEGMENTATION_MODELS: dict[AISource, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "mistral": "mistral-small-latest",
    "openai": "gpt-6-luna",
    "grok": "grok-4.3",
}
SEGMENTATION_MODEL = SEGMENTATION_MODELS["gemini"]
_MESSAGES_LANG = "the main language of the messages"


class MessageLite(TypedDict):
    id: int
    u: int  # User id
    m: str  # Message content
    r_id: int | None  # Reply to message id
    s: str  # sent at UTC
    username: str  # Username


_MESSAGES_BY_DATE = """
                    select cm.id,
                           cm.chat_user_id as u,
                           cu.username     as username,
                           cm.message      as m,
                           cm.reply_to_id  as r_id,
                           (sent_at at time zone 'UTC')::text as s
                    from general.chat_messages cm
                             left join general.chat_users cu on cu.id = cm.chat_user_id
                    where cm.message <> ''
                      and cm.sent_at::date = any ($1)
                      and cm.id > $3
                      and cm.id in (select id from general.message_replies_view)
                      and cm.chat_id = $2
                    order by cm.sent_at asc
                    """


async def get_messages_by_dates(
    conn: asyncpg.Connection, chat_id: int, dates: list[dt.date], force: bool = False, after_id: int = 0
) -> tuple[Iterable[MessageLite], int]:
    """Retrieve messages (and later replies to them) for the given dates, saved after message `after_id`."""
    _data = await conn.fetch(_MESSAGES_BY_DATE, dates, chat_id, after_id)
    return (msgspec.convert(dict(x), MessageLite) for x in _data), len(_data)


NB_MIN_MESSAGES = 3

_PROMPT = """
Group the messages inside [MESSAGES][/MESSAGES] by same topic conversation.
Here is how the data is structured:
- id is the message id
- u is the user id
- m is the message
- s when the message was sent 
- r_id is the reply to message id.
The messages are in chronological order.
Users are inside the [USER][/USER] tags.
Here is how the data is structured:
- id is the message id
- u is the user id
- username is the username
Output the result in JSON format with the following keys:
- title: the title of the conversation in {lang}.
- summary: a succinct summary of the conversation in {lang} (max 500 chars).
- ids: a list of message ids (minimum {nb_min_messages} messages) that belong to the conversation.
Guidelines:
- Classify ALL the messages inside [MESSAGES][/MESSAGES] tags.
- Do not invent ids that are not in the messages.
- Do not overlap the topics.
- ids MUST NOT have less than {nb_min_messages} integers.
- Make sure conversation has a unique title and summary.
- Keep the number of topics to a minimum.
- Do not start the title with "discussion" or "conversation".
- If a message can belong to multiple topics, assign it to the most relevant one based on the context.
Expected output:
"[{{"title": "Conversation title", "summary": "Conversation summary", "ids": [1,2,3]}}]"
"""


async def _fetch_segmentation(
    messages: list[dict],
    users: dict,
    lang: str | None,
    *,
    model_name: str | None = None,
    agent_id: str | None = None,
    temperature: float = BASE_TEMP,
    seed: int | None = 2604,
    disable_thinking: bool = True,
    api_key: str | None = None,
    timeout: float = 60,
) -> tuple[str, UsageToken]:
    """Fetch conversation segmentation JSON from the configured LLM provider via padwan-ai."""
    system_prompt = _PROMPT.format(lang=lang or _MESSAGES_LANG, nb_min_messages=min(NB_MIN_MESSAGES, len(messages)))
    msg_text = "[MESSAGES]" + json.dumps(messages) + "[/MESSAGES]"
    users_text = "[USERS]" + json.dumps(users) + "[/USERS]"
    chat_messages: list[ChatMessage] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": msg_text},
        {"role": "user", "content": users_text},
    ]

    if agent_id is not None:
        return await mistral.fetch_agent_completion(
            agent_id, chat_messages[1:], random_seed=seed, api_key=api_key, timeout=timeout
        )

    if model_name is None:
        raise ValueError("Either model_name or agent_id must be provided")

    async with open_llm_client(
        model_name,
        api_key=api_key,
        temperature=temperature,
        timeout=timeout,
        disable_thinking=disable_thinking,
    ) as client:
        if isinstance(client, GeminiClient) and seed is not None:
            gen_config: _GeminiGenConfig = {"temperature": temperature, "seed": seed}
            if client.thinking_config:
                gen_config["thinkingConfig"] = client.thinking_config
            body: CompletionBody = {
                "contents": [{"role": "user", "parts": [{"text": msg_text}, {"text": users_text}]}],
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "generationConfig": gen_config,
            }
            data, token = await client.complete(body)
            candidates = data.get("candidates") or []
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            content = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            return content, token

        extra_params: dict[str, object] | None = None
        if isinstance(client, (OpenAIClient, GrokClient, MistralClient)):
            extra_params = (
                ({"random_seed": seed} if isinstance(client, MistralClient) else {"seed": seed})
                if seed is not None
                else None
            )
            if disable_thinking and model_name in REASONING_OFF_MODELS:
                extra_params = {**(extra_params or {}), "reasoning_effort": "none"}
            chat_resp, token = await client.complete_chat(chat_messages, extra_params=extra_params)
        else:
            chat_resp, token = await client.complete_chat(chat_messages)
        content = chat_resp["content"]
        if content is None:
            raise ValueError(f"Empty response from model {model_name!r}")
        return content, token


class ConversationSegResult(TypedDict):
    title: str
    summary: str
    ids: list[int]


async def apply_conversation_segmentation(
    messages: Iterable[MessageLite],
    source: AISource,
    lang: str | None,
    user_id: int,
    model_name: str | None = None,
    agent_name: str | None = None,
    conn: asyncpg.Connection | None = None,
    temperature: float = BASE_TEMP,
    seed: int | None = 2604,
    run_id: uuid.UUID | None = None,
    meta: dict | None = None,
    raise_invalid_ids: bool = True,
    disable_thinking: bool = True,
    api_key: str | None = None,
    timeout: float = 60,
) -> tuple[list[ConversationSegResult], set[int], UsageToken, set[int]]:
    """Segment messages into discussions and return `(results, missing_ids, token, invalid_ids)`."""
    _messages, _ids, _users = [], set(), {}
    for x in messages:
        _msg = {k: v for k, v in x.items() if v is not None}
        _messages.append(_msg)
        _ids.add(_msg["id"])
        _users[x["u"]] = _msg.pop("username")

    resolved_model = (model_name or "").replace(" (thinking)", "")
    _thinking: bool | None = (
        (not disable_thinking or " (thinking)" in (model_name or "") or gemini.is_thinking_only_model(resolved_model))
        if source == "gemini"
        else None
    )
    start = time.time()
    agent_id = mistral.MISTRAL_AGENTS[agent_name] if (source == "mistral" and agent_name) else None
    resp, token = await _fetch_segmentation(
        messages=_messages,
        users=_users,
        lang=lang,
        model_name=model_name,
        agent_id=agent_id,
        temperature=temperature,
        seed=seed,
        disable_thinking=disable_thinking,
        api_key=api_key,
        timeout=timeout,
    )

    try:
        result, _ = parse_json_response(resp, model=ConversationSegResult)
    finally:
        if conn:
            _meta: dict = {**(meta or {}), "elapsed": time.time() - start, "thinking": _thinking}
            await Requests.load("completion", user_id=user_id, token=token, meta=_meta, run_id=run_id).save(conn)

    results = result if isinstance(result, list) else [result]

    res_ids = {_id for res in results for _id in res["ids"]}
    _invalid_ids = set()
    for _id in res_ids:
        if _id not in _ids:
            if not raise_invalid_ids:
                _invalid_ids.add(_id)
            else:
                raise ValueError(f"ID {_id} not found in original messages")
    not_classified_ids = _ids - res_ids
    return results, not_classified_ids, token, _invalid_ids


class SortingConflictError(Exception):
    """Raised when the messages of a chat may not be sorted now, or were meanwhile."""


class ParamsV2(TypedDict):
    days: NotRequired[list[dt.date]]
    from_date: NotRequired[dt.date]
    temperature: NotRequired[float]
    model_name: NotRequired[str]
    agent_name: NotRequired[str]
    disable_thinking: NotRequired[bool]


async def get_days_to_group(
    conn: asyncpg.Connection, chat_id: int, from_date: dt.date | None = None, force: bool = False
) -> dict[dt.date, int]:
    """Map each day holding ungrouped messages to the last message its previous grouping saw, or 0."""
    # Groups saved without last_msg_id count from their last grouped message
    query = """
            with grouped as (
                select (meta ->> 'day')::date as day,
                       max(coalesce(
                               (meta ->> 'last_msg_id')::bigint,
                               (select max(msg_id) from ai.message_group_chats where group_id = mg.id)
                           )) as last_msg_id
                from ai.message_groups mg
                where chat_id = $1 and not $3
                group by 1
            )
            select cm.sent_at::date as day, coalesce(g.last_msg_id, 0) as last_msg_id
            from general.chat_messages cm
                left join grouped g on g.day = cm.sent_at::date
            where cm.chat_id = $1
              and cm.message <> ''
              and ($2::date is null or cm.sent_at::date >= $2)
              and cm.id > coalesce(g.last_msg_id, 0)
            group by 1, 2
            order by 1
            """
    rows = await conn.fetch(query, chat_id, from_date, force)
    return {x["day"]: x["last_msg_id"] for x in rows}


async def _get_last_group_id(conn: asyncpg.Connection, chat_id: int) -> int | None:
    return await conn.fetchval("SELECT max(id) FROM ai.message_groups WHERE chat_id = $1", chat_id)


async def _lock_sortable_chat(conn: asyncpg.Connection, chat_id: int, last_group_id: int | None) -> None:
    """Lock a chat, or raise if Polarsen may not sort it or anyone else did after `last_group_id`."""
    if not conn.is_in_transaction():
        raise RuntimeError("_lock_sortable_chat must be called in a transaction")
    # The chat first, then its owner: every writer takes these locks in this order
    await conn.execute("SELECT FROM general.chats WHERE id = $1 FOR UPDATE", chat_id)
    sorter = await conn.fetchval(
        """
        SELECT u.sorter
        FROM general.chats c
                 JOIN general.users u ON u.id = c.created_by
        WHERE c.id = $1
          AND NOT c.quarantined
            FOR SHARE OF u
        """,
        chat_id,
    )
    if sorter is None:
        raise SortingConflictError(f"Chat {chat_id} is gone")
    if sorter == "agent":
        raise SortingConflictError(f"The owner of chat {chat_id} sorts their messages with their own agent")
    if await _get_last_group_id(conn, chat_id) != last_group_id:
        raise SortingConflictError(f"Messages of chat {chat_id} were sorted by someone else meanwhile")


async def update_chat_status(conn: asyncpg.Connection, chat_id: int) -> bool:
    """Mark a chat as done or waiting from the messages left to sort, and return whether none is."""
    async with conn.transaction():
        await conn.execute("SELECT FROM general.chats WHERE id = $1 FOR UPDATE", chat_id)
        is_sorted = not await get_days_to_group(conn, chat_id)
        await DbChat.set_sorted(conn, chat_id, is_sorted)
    return is_sorted


async def save_discussions(
    conn: asyncpg.Connection,
    discussions: Iterable[ConversationSegResult],
    *,
    chat_id: int,
    day: dt.date,
    last_msg_id: int,
    group_method_id: int,
    run_id: uuid.UUID,
) -> list[int]:
    """Save one day's discussions, whose messages up to `last_msg_id` then count as grouped, and return their ids."""
    if not conn.is_in_transaction():
        raise RuntimeError("save_discussions must be called in a transaction")
    group_ids: list[int] = []
    for discussion in discussions:
        group_id = await MessageGroup(
            chat_id=chat_id,
            group_method_id=group_method_id,
            summary=discussion["summary"],
            title=discussion["title"],
            internal_code=get_unique_identifier(discussion["ids"], day.isoformat() + str(run_id)),
            meta={"day": day.isoformat(), "last_msg_id": last_msg_id},
            run_id=run_id,
        ).upsert(conn)
        await MessageGroupChat.bulk_save(
            conn, [MessageGroupChat(chat_id=chat_id, group_id=group_id, msg_id=msg_id) for msg_id in discussion["ids"]]
        )
        group_ids.append(group_id)
    return group_ids


async def run_group_messages(
    conn: asyncpg.Connection,
    chat_id: int,
    user_id: int,
    show_progress: bool = False,
    force: bool = False,
    lang: str | None = None,
    api_key: str | None = None,
    timeout: float = 60,
    **params: Unpack[ParamsV2],
):
    """Group messages into discussions, summarized in `lang` or else in the messages' main language."""
    model_name = params.get("model_name")
    agent_name = params.get("agent_name")
    source = get_source_from_model(model_name=model_name, agent_name=agent_name)

    _days = params.get("days")
    _temperature = params.get("temperature", BASE_TEMP)
    _disable_thinking = params.get("disable_thinking", True)

    _method_id = await GROUPING_V2.upsert(conn)

    last_group_id = await _get_last_group_id(conn, chat_id)
    # Explicitly requested days are grouped again in full
    days_to_group = (
        dict.fromkeys(_days, 0) if _days else await get_days_to_group(conn, chat_id, params.get("from_date"), force)
    )
    nb_days = len(days_to_group)
    logs.info(f"Found {nb_days} days to process")

    nb_messages, nb_discussions, nb_input_tokens, nb_output_tokens = 0, 0, 0, 0
    run_id = uuid.uuid4()
    for _day, after_id in track(
        days_to_group.items(), disable=not show_progress, show_speed=True, description="Days..."
    ):
        _messages, _nb_messages = await get_messages_by_dates(
            conn, dates=[_day], chat_id=chat_id, force=force, after_id=after_id
        )
        messages = list(_messages)
        nb_messages += _nb_messages
        start = time.time()

        # Allows this day only: a later switch lets its call end, and refuses the result
        async with conn.transaction():
            await _lock_sortable_chat(conn, chat_id, last_group_id)
        discussions, missing_ids, token, invalid_ids = await apply_conversation_segmentation(
            messages,
            conn=conn,
            lang=lang,
            temperature=_temperature,
            source=source,
            agent_name=agent_name,
            model_name=model_name,
            raise_invalid_ids=False,
            run_id=run_id,
            disable_thinking=_disable_thinking,
            user_id=user_id,
            api_key=api_key,
            timeout=timeout,
        )
        if invalid_ids:
            logs.warning(f"Invalid ids found: {invalid_ids}")

        request_meta = {
            "run_id": run_id,
            "meta": {
                "day": _day.isoformat(),
                "chat_id": chat_id,
                "model_name": model_name,
                "invalid_ids": list(invalid_ids) if invalid_ids else None,
                "missing_ids": list(missing_ids) if missing_ids else None,
            },
        }
        # Persist the whole day atomically so a mid-day failure cannot mark the day complete on retry.
        async with conn.transaction():
            await _lock_sortable_chat(conn, chat_id, last_group_id)
            await Requests.update(conn, request_meta)

            valid: list[ConversationSegResult] = []
            for discussion in discussions:
                valid_ids = [msg_id for msg_id in discussion["ids"] if msg_id not in invalid_ids]
                if not valid_ids:
                    logs.warning(f"Skipping a discussion of chat {chat_id} with no valid message IDs")
                    continue
                valid.append({"title": discussion["title"], "summary": discussion["summary"], "ids": valid_ids})
            group_ids = await save_discussions(
                conn,
                valid,
                chat_id=chat_id,
                day=_day,
                last_msg_id=max((m["id"] for m in messages), default=after_id),
                group_method_id=_method_id,
                run_id=run_id,
            )
            last_group_id = max(group_ids, default=last_group_id)
            for group_id, discussion in zip(group_ids, valid):
                if len(discussion["ids"]) < NB_MIN_MESSAGES:
                    logs.warning(f"Discussion {group_id} has less than {NB_MIN_MESSAGES} messages")

        nb_discussions += len(discussions)
        nb_input_tokens += token["input"]
        nb_output_tokens += token["output"]
        logs.debug(
            f"Day {_day} | messages: {_nb_messages} | "
            f"discussions: {len(discussions)} | "
            f"input token: {token['input']} | "
            f"output token: {token['output']} | "
            f"missing ids: {len(missing_ids)} "
            f"(run_id: {run_id}, "
            f"took {time.time() - start:.2f}s, "
            f"total input tokens: {nb_input_tokens}, "
            f"total output tokens: {nb_output_tokens})"
        )

    logs.info(
        f"Finished grouping {nb_messages} messages into {nb_discussions} discussions "
        f"({nb_input_tokens} input token, {nb_output_tokens} output token, run_id: {run_id})"
    )
