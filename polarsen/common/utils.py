from collections.abc import AsyncGenerator
import contextlib
from typing import Literal, TypeGuard, get_args

from padwan_ai import GeminiClient, GrokClient, LLMClientBase, MistralClient, OpenAIClient
from padwan_ai.gemini.models import ThinkingConfig

from polarsen import env
from polarsen.logs import logs
from .models import gemini, grok, mistral, openai, self_hosted

__all__ = (
    "AISource",
    "ENV_VARS",
    "create_llm_client",
    "get_source_from_model",
    "is_valid_source",
    "open_llm_client",
)

AISource = Literal["mistral", "gemini", "openai", "grok", "self_hosted"]

ENV_VARS: dict[AISource, str | None] = {
    "mistral": env.MISTRAL_API_KEY,
    "gemini": env.GEMINI_API_KEY,
    "openai": env.OPENAI_API_KEY,
    "grok": env.GROK_API_KEY,
}


def is_valid_source(source: str | None) -> TypeGuard[AISource]:
    """Return whether source is a supported AI provider identifier."""
    return source is not None and source in get_args(AISource)


def get_source_from_model(model_name: str | None = None, agent_name: str | None = None) -> AISource:
    """Determine the AI source from a model or agent name, raising ValueError if unknown."""
    if not model_name and not agent_name:
        raise ValueError("Either model_name or agent_name must be provided")

    _model_name = (model_name or "").replace(" (thinking)", "")
    _agent_name = agent_name or ""

    if mistral.is_mistral_model(_model_name) or mistral.is_mistral_agent(_agent_name):
        return "mistral"
    if gemini.is_gemini_model(_model_name):
        return "gemini"
    if openai.is_openai_model(_model_name):
        return "openai"
    if grok.is_grok_model(_model_name):
        return "grok"
    if self_hosted.is_self_hosted_model(_model_name):
        return "self_hosted"

    raise ValueError(f"Unknown model name {_model_name!r} or agent name {_agent_name!r}")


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
                api_key=api_key or env.MISTRAL_API_KEY,
                temperature=temperature,
                timeout=timeout,
            )
        case "gemini":
            if disable_thinking and gemini.is_thinking_only_model(resolved_model):
                logs.warning(f"Model {resolved_model!r} is a thinking-only model, enabling thinking.")
                disable_thinking = False
            thinking_config: ThinkingConfig | None = {"thinkingBudget": 0} if disable_thinking else None
            return GeminiClient(
                model=resolved_model,
                api_key=api_key or env.GEMINI_API_KEY,
                temperature=temperature,
                timeout=timeout,
                thinking_config=thinking_config,
            )
        case "openai":
            resolved_temp = 1.0 if resolved_model in ("gpt-5-mini", "gpt-5-nano") else temperature
            return OpenAIClient(
                model=resolved_model,
                api_key=api_key or env.OPENAI_API_KEY,
                temperature=resolved_temp,
                timeout=timeout,
            )
        case "grok":
            return GrokClient(
                model=resolved_model,
                api_key=api_key or env.GROK_API_KEY,
                temperature=temperature,
                timeout=timeout,
            )
        case "self_hosted":
            return OpenAIClient(
                model=resolved_model,
                base_url=self_hosted.SELF_HOSTED_ENDPOINTS[resolved_model],
                api_key=api_key or env.SCALEWAY_API_KEY,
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
