from padwan_ai.gemini import GEMINI_MODELS, is_gemini_model

__all__ = ("GEMINI_MODELS", "is_gemini_model", "is_thinking_only_model")

_THINKING_ONLY_MODELS = {"gemini-2.5-pro"}


def is_thinking_only_model(model_name: str) -> bool:
    """Return whether a Gemini model requires thinking to remain enabled."""
    return model_name in _THINKING_ONLY_MODELS
