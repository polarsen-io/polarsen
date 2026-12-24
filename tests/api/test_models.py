import pytest

from polarsen.api.models import MODELS
from polarsen.common.chat import DEFAULT_ASK_MODEL
from polarsen.common.utils import get_source_from_model


@pytest.mark.parametrize(
    "name,source",
    [
        pytest.param(DEFAULT_ASK_MODEL, "openai", id="default-ask-model"),
        pytest.param("gemini-4-neon", "gemini", id="gemini"),
        pytest.param("gpt-5.4", "openai", id="openai"),
        pytest.param("mistral-large-latest", "mistral", id="mistral"),
        pytest.param("grok-4.7-latest", "grok", id="grok"),
        pytest.param("gpt-5.2-pro", None, id="not-chat-completions"),
        pytest.param("codex-mini-latest", None, id="legacy-completions"),
        pytest.param("mistral-ocr-latest", None, id="ocr"),
        pytest.param("gemini-transcribe-1", None, id="transcription"),
        pytest.param("gemini-2.5-flash-lite", None, id="closed-to-new-users"),
        pytest.param("gpt-4.1", None, id="openai-shutting-down"),
        pytest.param("codestral-latest", None, id="mistral-shutting-down"),
        pytest.param("grok-4-latest", None, id="grok-retired"),
    ],
)
def test_offered_models(name, source):
    """MODELS is padwan_ai's chat catalogue without non-chat and retired entries."""
    assert {m["name"]: m["source"] for m in MODELS}.get(name) == source


def test_offered_models_map_back_to_their_provider():
    for model in MODELS:
        assert get_source_from_model(model["name"]) == model["source"]
