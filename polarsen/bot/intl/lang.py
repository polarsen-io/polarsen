import contextlib
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

__all__ = ("i18n", "I18n", "TranslateFn")

from collections.abc import Callable, Generator, Iterable

_cur_dir = Path(os.path.dirname(__file__))
LANG_FILE = _cur_dir / "lang.toml"
DEFAULT_LANG = "en"

TranslateFn = Callable[[str, *tuple[object, ...]], str]


@dataclass
class I18n:
    _lang_data: dict[str, dict[str, str]]

    @classmethod
    def load(cls):
        """
        Load translations from the lang.toml file.
        """
        return cls(tomllib.loads(LANG_FILE.read_text()))

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(self._lang_data)

    def get(self, lang: str, key: str, *args, **kwargs) -> str:
        """Translate key into the base language of the Telegram code lang, or English when unknown."""
        _translations = self._lang_data.get(lang.lower().split("-")[0]) or self._lang_data[DEFAULT_LANG]

        _translation = _translations.get(key) or ""
        if args or kwargs:
            return _translation.format(*args, **kwargs)
        return _translation

    def find_key(self, text: str | None, keys: Iterable[str]) -> str | None:
        """Return the key among keys that reads as text in any language, or None."""
        return next((key for key in keys if any(text == lang.get(key) for lang in self._lang_data.values())), None)

    @contextlib.contextmanager
    def set_lang(self, lang: str) -> Generator[TranslateFn, None, None]:
        def t(*args, **kwargs) -> str:
            """
            Translation function that uses the current language.
            """
            return self.get(lang, *args, **kwargs)

        yield t


i18n = I18n.load()
