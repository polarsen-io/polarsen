from collections.abc import Sequence

from padwan_ai import ChatMessage, MistralClient, UsageToken, vectors
from padwan_ai.openai.client import _check_resp

from polarsen import env

__all__ = ("UsageToken", "fetch_agent_completion", "fetch_embeddings")


def _resolve_mistral_key(api_key: str | None) -> str:
    if api_key is not None:
        if not api_key.strip():
            raise ValueError("API key must not be empty")
        return api_key
    if not env.MISTRAL_API_KEY or not env.MISTRAL_API_KEY.strip():
        raise ValueError("MISTRAL_API_KEY is not set")
    return env.MISTRAL_API_KEY


async def fetch_embeddings(
    inputs: str | list[str],
    model_name: str = "mistral-embed",
    *,
    api_key: str | None = None,
    timeout: float = 60,
) -> tuple[list[list[float]], UsageToken]:
    """Fetch embeddings from Mistral via padwan-ai and return index-ordered vectors plus usage."""
    resolved_key = _resolve_mistral_key(api_key)
    async with MistralClient(model=model_name, api_key=resolved_key, timeout=timeout) as client:
        client.session.max_redirects = 0
        data = await client.fetch_embeddings(inputs, model=model_name)
    usage = data["usage"]
    token: UsageToken = {
        "total": usage["total_tokens"],
        "input": usage["prompt_tokens"],
        "output": usage.get("completion_tokens", 0),
    }
    return vectors(data, "mistral"), token


async def fetch_agent_completion(
    agent_id: str,
    messages: Sequence[ChatMessage],
    *,
    random_seed: int | None = None,
    api_key: str | None = None,
    timeout: float = 60,
) -> tuple[str, UsageToken, dict[str, object]]:
    """Fetch a completion from Mistral's agents endpoint via padwan-ai's MistralClient."""
    payload: dict[str, object] = {
        "agent_id": agent_id,
        "messages": list(messages),
    }
    if random_seed is not None:
        payload["random_seed"] = random_seed

    resolved_key = _resolve_mistral_key(api_key)
    async with MistralClient(api_key=resolved_key, timeout=timeout) as client:
        client.session.max_redirects = 0
        resp = await client.session.post("/agents/completions", json=payload)
        data = _check_resp(resp)

    content = data["choices"][0]["message"]["content"]
    usage = data["usage"]
    token: UsageToken = {
        "total": usage["total_tokens"],
        "input": usage["prompt_tokens"],
        "output": usage["completion_tokens"],
    }
    return content, token, payload
