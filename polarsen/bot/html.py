import html
import re

__all__ = ("escape_html", "sanitize_html")

_ALLOWED_TAGS = frozenset({"b", "strong", "i", "em", "u", "s", "code", "pre", "blockquote"})
_ALLOWED_TAG_RE = re.compile(r"</?(" + "|".join(sorted(_ALLOWED_TAGS)) + r")>")
_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|#([0-9]+)|#[xX]([0-9a-fA-F]+));")


def escape_html(value: object) -> str:
    """Escape a value so Telegram renders it as text instead of HTML."""
    return html.escape(str(value), quote=False)


def sanitize_html(text: str) -> str:
    """Escape all HTML except balanced tags from a small allowlist and valid HTML entities."""
    tokens = _tokenize(text)
    matched = _matching_tag_indexes(tokens)
    return "".join(
        token if is_tag and index in matched else _escape_text(token) for index, (is_tag, token) in enumerate(tokens)
    )


def _is_valid_entity(match: re.Match[str]) -> bool:
    dec, hex_val = match.group(1), match.group(2)
    if dec is None and hex_val is None:
        return True
    codepoint = int(dec, 10) if dec is not None else int(hex_val, 16)
    # Telegram rejects null, out-of-range codepoints, and UTF-16 surrogates.
    return 0 < codepoint <= 0x10FFFF and not (0xD800 <= codepoint <= 0xDFFF)


def _escape_text(text: str) -> str:
    """Escape text, leaving valid HTML entities intact."""
    parts: list[str] = []
    position = 0
    for match in _ENTITY_RE.finditer(text):
        if not _is_valid_entity(match):
            continue
        parts.append(escape_html(text[position : match.start()]))
        parts.append(match.group(0))
        position = match.end()
    parts.append(escape_html(text[position:]))
    return "".join(parts)


def _tokenize(text: str) -> list[tuple[bool, str]]:
    tokens: list[tuple[bool, str]] = []
    position = 0
    for match in _ALLOWED_TAG_RE.finditer(text):
        if match.start() > position:
            tokens.append((False, text[position : match.start()]))
        tokens.append((True, match.group(0)))
        position = match.end()
    if position < len(text):
        tokens.append((False, text[position:]))
    return tokens


def _matching_tag_indexes(tokens: list[tuple[bool, str]]) -> set[int]:
    stack: list[tuple[str, int]] = []
    matched: set[int] = set()
    for index, (is_tag, token) in enumerate(tokens):
        if not is_tag:
            continue
        if token.startswith("</"):
            name = token[2:-1]
            if stack and stack[-1][0] == name:
                _, open_index = stack.pop()
                matched.add(open_index)
                matched.add(index)
        else:
            stack.append((token[1:-1], index))
    return matched
