from collections.abc import Sequence
import datetime as dt
import json
import re
import textwrap
from dataclasses import dataclass, field

import asyncpg
from padwan_ai import ChatMessage, GrokClient, OpenAIClient

from polarsen.db import UsageToken
from .search import CloseEmbedding, search_close_messages
from .utils import REASONING_OFF_MODELS, AISource, detect_rejected_key, get_source_from_model, open_llm_client

DEFAULT_ASK_MODEL = "gpt-6-luna"

ASK_SYSTEM_PROMPT = textwrap.dedent("""
You are a helpful assistant that answers questions based on the provided context.
If the question is not related to the context, say "I don't know".
The context summary is provided in the [CONTEXT][/CONTEXT] tags.
The question is provided in the [QUESTION][/QUESTION] tags.
Answer using the same language than the question.
You can use the timestamp of the context to provide a more accurate answer.
The name of the user asking the question is provided in the [USER][/USER] tags.
The current date of the question is provided in the [DATE][/DATE] tags.
""")


_DELIMITER_RE = re.compile(r"\[(/?)(context|question|user|date|system)\]", re.IGNORECASE)


def neutralize_delimiters(text: str) -> str:
    """Escape brackets around prompt delimiters so untrusted text cannot open or close a block."""

    def _escape(match: re.Match[str]) -> str:
        return f"&#91;{match.group(1)}{match.group(2)}&#93;"

    return _DELIMITER_RE.sub(_escape, text)


def fmt_summaries(results: list[CloseEmbedding]) -> list[dict]:
    return [
        {
            "summary": x["summary"],
            "day": x["day"].isoformat(),
            "messages": x["messages"],
        }
        for x in results
    ]


def fmt_context_message(context: list[dict], user: str) -> str:
    context_json = neutralize_delimiters(json.dumps(context))
    message = f"""
    [CONTEXT]{context_json}[/CONTEXT]
    [DATE]{dt.datetime.now().date().isoformat()}[/DATE]
    [USER]{neutralize_delimiters(user)}[/USER]
    """
    return textwrap.dedent(message).strip()


@dataclass
class ChatSession:
    model_name: str
    rag_api_key: str
    api_key: str
    messages: list[ChatMessage] = field(default_factory=list)
    _input_token_count: int = field(default=0, init=False)
    _output_token_count: int = field(default=0, init=False)
    _cached_token_count: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        get_source_from_model(self.model_name)

    @property
    def model_source(self) -> AISource:
        return get_source_from_model(self.model_name)

    @property
    def intput_token_count(self) -> int:
        return self._input_token_count

    @property
    def output_token_count(self) -> int:
        return self._output_token_count

    @property
    def cached_token_count(self) -> int:
        return self._cached_token_count

    @classmethod
    def get_session(cls, model_name: str, rag_api_key: str, api_key: str) -> "ChatSession":
        return cls(model_name=model_name, api_key=api_key, rag_api_key=rag_api_key)

    async def fetch_close_messages(
        self,
        conn: asyncpg.Connection,
        chat_id: int,
        question: str,
        limit: int = 5,
    ) -> list[CloseEmbedding]:
        return await search_close_messages(
            conn,
            chat_id=chat_id,
            question=question,
            limit=limit,
            api_key=self.rag_api_key or None,
        )

    def set_token(self, token: UsageToken) -> None:
        self._cached_token_count += token.get("cached", 0)
        self._input_token_count += token["input"]
        self._output_token_count += token["output"]

    def clear(self) -> None:
        self._cached_token_count = 0
        self._input_token_count = 0
        self._output_token_count = 0
        self.messages = []

    async def ask_rag(
        self,
        conn: asyncpg.Connection,
        chat_id: int,
        question: str,
        user: str,
        limit: int = 5,
    ) -> tuple[str, dict[str, list[CloseEmbedding]]]:
        search_results = await self.fetch_close_messages(
            conn=conn,
            chat_id=chat_id,
            question=question,
            limit=limit,
        )
        summaries = fmt_summaries(search_results)
        messages: list[ChatMessage] = [
            {"role": "system", "content": ASK_SYSTEM_PROMPT},
            {"role": "assistant", "content": fmt_context_message(summaries, user)},
            {"role": "user", "content": f"[QUESTION]{question}[/QUESTION]"},
        ]
        response = await self.ask(messages=messages)
        return response, {"results": search_results}

    async def ask(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.2,
        disable_thinking: bool = True,
    ) -> str:
        pending = [*self.messages, *messages]
        async with open_llm_client(
            self.model_name,
            api_key=self.api_key,
            temperature=temperature,
            disable_thinking=disable_thinking,
        ) as client:
            reasoning_off = disable_thinking and self.model_name in REASONING_OFF_MODELS
            with detect_rejected_key(self.model_source):
                if reasoning_off and isinstance(client, (OpenAIClient, GrokClient)):
                    chat_resp, token = await client.complete_chat(pending, extra_params={"reasoning_effort": "none"})
                else:
                    chat_resp, token = await client.complete_chat(pending)
        content = chat_resp["content"]
        if content is None:
            raise ValueError(
                f"Empty response from model {self.model_name!r} (finish_reason={chat_resp.get('finish_reason')!r})"
            )
        self.messages.extend([*messages, {"role": "assistant", "content": content}])
        self.set_token(token)
        return content
