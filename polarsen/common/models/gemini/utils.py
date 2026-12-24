from padwan_ai.gemini import GEMINI_MODELS, is_gemini_model

__all__ = ("GEMINI_MODELS", "is_gemini_model", "is_thinking_only_model", "supports_thinking_budget")

_THINKING_ONLY_MODELS = {"gemini-2.5-pro"}
# Answer 400 to `thinkingBudget: 0`; their default level is already minimal
_NO_THINKING_BUDGET_MODELS = {"gemini-3.5-flash-lite"}


def is_thinking_only_model(model_name: str) -> bool:
    """Return whether a Gemini model requires thinking to remain enabled."""
    return model_name in _THINKING_ONLY_MODELS


def supports_thinking_budget(model_name: str) -> bool:
    """Return whether a Gemini model accepts a numeric thinking budget."""
    return model_name not in _NO_THINKING_BUDGET_MODELS
