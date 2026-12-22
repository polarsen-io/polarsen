from polarsen.api.models import MODELS
from polarsen.common.utils import get_source_from_model


def test_models_derived_from_padwan_ai_chat_models():
    """MODELS is sourced from padwan_ai chat models, excludes non-chat entries, and maps back to each provider."""
    by_name = {m["name"]: m["source"] for m in MODELS}
    assert by_name["gemini-4-neon"] == "gemini"
    assert by_name["gpt-5.4"] == "openai"
    assert by_name["mistral-large-latest"] == "mistral"
    assert by_name["grok-4-latest"] == "grok"

    for excluded in ("gpt-5.2-pro", "codex-mini-latest", "mistral-ocr-latest", "gemini-transcribe-1"):
        assert excluded not in by_name

    for model in MODELS:
        assert get_source_from_model(model["name"]) == model["source"]
