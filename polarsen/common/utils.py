from collections.abc import AsyncGenerator, Generator
import contextlib
from http import HTTPStatus
from typing import Literal, TypeGuard, get_args

import niquests
from padwan_ai import GeminiClient, GrokClient, LLMClientBase, MistralClient, OpenAIClient
from padwan_ai.errors import LLMError
from padwan_ai.gemini.models import ThinkingConfig

from polarsen import env
from polarsen.logs import logs
from .models import gemini, grok, mistral, openai, self_hosted

__all__ = (
    "AISource",
    "ENV_VARS",
    "REASONING_OFF_MODELS",
    "RejectedAPIKeyError",
    "create_llm_client",
    "detect_rejected_key",
    "get_source_from_model",
    "is_valid_source",
    "open_llm_client",
    "resolve_api_key",
)

AISource = Literal["mistral", "gemini", "openai", "grok", "self_hosted"]

ENV_VARS: dict[AISource, str | None] = {
    "mistral": env.MISTRAL_API_KEY,
    "gemini": env.GEMINI_API_KEY,
    "openai": env.OPENAI_API_KEY,
    "grok": env.GROK_API_KEY,
}

# These reason unless told `reasoning_effort: none`
REASONING_OFF_MODELS = ("gpt-6-luna", "grok-4.3")


class RejectedAPIKeyError(Exception):
    """An AI provider refused the API key it was sent."""

    def __init__(self, provider: AISource) -> None:
        super().__init__(f"{provider} rejected the API key")
        self.provider = provider


def _is_rejected_key(exc: LLMError | niquests.HTTPError) -> bool:
    # padwan-ai chains the HTTPError; it raises it bare when the body is not JSON
    http_error = exc.__cause__ if isinstance(exc, LLMError) else exc
    if not isinstance(http_error, niquests.HTTPError) or http_error.response is None:
        return False
    if http_error.response.status_code == HTTPStatus.UNAUTHORIZED:
        return True
    # Gemini and Grok answer 400 for an invalid key
    if http_error.response.status_code != HTTPStatus.BAD_REQUEST or not isinstance(exc, LLMError):
        return False
    match (exc.body or {}).get("error"):
        case str(message):
            return message.startswith("Incorrect API key")
        case {"details": list(details)}:
            return any(isinstance(d, dict) and d.get("reason") == "API_KEY_INVALID" for d in details)
    return False


@contextlib.contextmanager
def detect_rejected_key(provider: AISource) -> Generator[None]:
    """Turn a provider's refusal of the API key into RejectedAPIKeyError, leaving other failures as is."""
    try:
        yield
    except (LLMError, niquests.HTTPError) as exc:
        if not _is_rejected_key(exc):
            raise
        raise RejectedAPIKeyError(provider) from exc


def resolve_api_key(api_key: str | None, env_key: str | None, env_var: str) -> str:
    """Return an explicit non-empty api_key or fall back to env_key, raising if missing or blank."""
    if api_key is not None:
        if not api_key.strip():
            raise ValueError("API key must not be empty")
        return api_key
    if not env_key or not env_key.strip():
        raise ValueError(f"{env_var} is not set")
    return env_key


def is_valid_source(source: str | None) -> TypeGuard[AISource]:
    """Return whether source is a supported AI provider identifier."""
    return source is not None and source in get_args(AISource)


def get_source_from_model(model_name: str | None = None, agent_name: str | None = None) -> AISource:
    """Determine the AI source from a model or agent name, raising ValueError if unknown or conflicting."""
    if not model_name and not agent_name:
        raise ValueError("Either model_name or agent_name must be provided")

    model_source: AISource | None = None
    if model_name:
        _model_name = model_name.replace(" (thinking)", "")
        if mistral.is_mistral_model(_model_name):
            model_source = "mistral"
        elif gemini.is_gemini_model(_model_name):
            model_source = "gemini"
        elif openai.is_openai_model(_model_name):
            model_source = "openai"
        elif grok.is_grok_model(_model_name):
            model_source = "grok"
        elif self_hosted.is_self_hosted_model(_model_name):
            model_source = "self_hosted"
        else:
            raise ValueError(f"Unknown model name {_model_name!r}")

    agent_source: AISource | None = None
    if agent_name:
        if mistral.is_mistral_agent(agent_name):
            agent_source = "mistral"
        else:
            raise ValueError(f"Unknown agent name {agent_name!r}")

    if model_source is not None and agent_source is not None and model_source != agent_source:
        raise ValueError(
            f"Conflicting sources for model {model_name!r} ({model_source}) and agent {agent_name!r} ({agent_source})"
        )

    source = agent_source or model_source
    if source is None:
        raise ValueError("Either model_name or agent_name must be provided")
    return source


def create_llm_client(
    model_name: str,
    *,
    api_key: str | None = None,
    temperature: float = 0.2,
    timeout: float = 60,
    disable_thinking: bool = True,
) -> LLMClientBase:
    """Build a padwan-ai client configured for model_name and its provider credentials."""
    if " (thinking)" in model_name:
        resolved_model = model_name.replace(" (thinking)", "")
        disable_thinking = False
    else:
        resolved_model = model_name

    source = get_source_from_model(resolved_model)
    match source:
        case "mistral":
            return MistralClient(
                model=resolved_model,
                api_key=resolve_api_key(api_key, env.MISTRAL_API_KEY, "MISTRAL_API_KEY"),
                temperature=temperature,
                timeout=timeout,
            )
        case "gemini":
            if disable_thinking and gemini.is_thinking_only_model(resolved_model):
                logs.warning(f"Model {resolved_model!r} is a thinking-only model, enabling thinking.")
                disable_thinking = False
            thinking_config: ThinkingConfig | None = (
                {"thinkingBudget": 0} if disable_thinking and gemini.supports_thinking_budget(resolved_model) else None
            )
            return GeminiClient(
                model=resolved_model,
                api_key=resolve_api_key(api_key, env.GEMINI_API_KEY, "GEMINI_API_KEY"),
                temperature=temperature,
                timeout=timeout,
                thinking_config=thinking_config,
            )
        case "openai":
            resolved_temp = 1.0 if resolved_model in ("gpt-5-mini", "gpt-5-nano", "gpt-6-luna") else temperature
            return OpenAIClient(
                model=resolved_model,
                api_key=resolve_api_key(api_key, env.OPENAI_API_KEY, "OPENAI_API_KEY"),
                temperature=resolved_temp,
                timeout=timeout,
            )
        case "grok":
            return GrokClient(
                model=resolved_model,
                api_key=resolve_api_key(api_key, env.GROK_API_KEY, "GROK_API_KEY"),
                temperature=temperature,
                timeout=timeout,
            )
        case "self_hosted":
            return OpenAIClient(
                model=resolved_model,
                base_url=self_hosted.SELF_HOSTED_ENDPOINTS[resolved_model],
                api_key=resolve_api_key(api_key, env.SCALEWAY_API_KEY, "SCALEWAY_API_KEY"),
                temperature=temperature,
                timeout=timeout,
            )


@contextlib.asynccontextmanager
async def open_llm_client(
    model_name: str,
    *,
    api_key: str | None = None,
    temperature: float = 0.2,
    timeout: float = 60,
    disable_thinking: bool = True,
) -> AsyncGenerator[LLMClientBase]:
    """Open a padwan-ai client with redirects disabled so auth headers are never forwarded cross-origin."""
    client = create_llm_client(
        model_name,
        api_key=api_key,
        temperature=temperature,
        timeout=timeout,
        disable_thinking=disable_thinking,
    )
    async with client:
        client.session.max_redirects = 0
        yield client
