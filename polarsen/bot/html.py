import html
import re

__all__ = ("escape_html", "sanitize_html", "split_html", "tg_len")

_ALLOWED_TAGS = frozenset({"b", "strong", "i", "em", "u", "s", "code", "pre", "blockquote"})
_ALLOWED_TAG_RE = re.compile(r"</?(" + "|".join(sorted(_ALLOWED_TAGS)) + r")>")
_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|#([0-9]+)|#[xX]([0-9a-fA-F]+));")
# Tags, words (entities included) and spaces of sanitized HTML: the units a split never cuts
_ATOM_RE = re.compile(r"<[^>]+>|(?:&#?\w+;|[^<&\s]){1,400}|\s")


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


def tg_len(text: str) -> int:
    """Length in UTF-16 code units, which is never below what Telegram counts."""
    return len(text.encode("utf-16-le")) // 2


def split_html(text: str, limit: int) -> list[str]:
    """Split sanitize_html output into parts of at most limit, closing and reopening tags at each cut."""
    if tg_len(text) <= limit:
        return [text]
    parts: list[str] = []
    opened: list[str] = []
    pending: list[str] = []  # Opening tags wait for their content so no part ends on an empty one
    current, has_text = "", False
    for atom in _ATOM_RE.findall(text):
        if atom.startswith("</"):
            if pending:
                pending.pop()
            else:
                current += atom
                opened.pop()
        elif atom.startswith("<"):
            pending.append(atom[1:-1])
        else:
            chunk = _opening(pending) + atom
            if has_text and tg_len(current + chunk + _closing(opened + pending)) > limit:
                parts.append(current + _closing(opened))
                current, has_text = _opening(opened), False
                chunk = _opening(pending) + atom
            current += chunk
            has_text = has_text or not html.unescape(atom).isspace()
            opened += pending
            pending.clear()
    if has_text:
        parts.append(current)
    return parts


def _opening(names: list[str]) -> str:
    return "".join(f"<{name}>" for name in names)


def _closing(names: list[str]) -> str:
    return "".join(f"</{name}>" for name in reversed(names))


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
