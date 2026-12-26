import re
import string
import tomllib

import pytest

from polarsen.bot.bot import _COMMAND_HANDLERS
from polarsen.bot.intl import i18n
from polarsen.bot.intl.lang import LANG_FILE

_TRANSLATIONS: dict[str, dict[str, str]] = tomllib.loads(LANG_FILE.read_text())
_COMMAND_REF_RE = re.compile(r"(?<![<\w])/([a-z_]+)")


def _placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}


@pytest.mark.parametrize("key", [pytest.param(k, id=k) for k in sorted(set().union(*_TRANSLATIONS.values()))])
def test_translations_match(key: str):
    en, fr = _TRANSLATIONS["en"].get(key), _TRANSLATIONS["fr"].get(key)
    assert en and fr
    assert _placeholders(en) == _placeholders(fr)
    assert set(_COMMAND_REF_RE.findall(f"{en} {fr}")) <= _COMMAND_HANDLERS.keys()


@pytest.mark.parametrize(
    "lang_code,expected",
    [
        pytest.param("fr", "fr", id="known"),
        pytest.param("fr-CA", "fr", id="regional-to-base"),
        pytest.param("de", "en", id="unknown"),
        pytest.param("pt-br", "en", id="unknown-regional"),
    ],
)
def test_language_fallback(lang_code: str, expected: str):
    assert i18n.get(lang_code, "cancel_btn") == _TRANSLATIONS[expected]["cancel_btn"]
