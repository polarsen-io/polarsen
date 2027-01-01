import re

__all__ = ("SLACK_TEXT_LIMIT", "escape", "split_text", "to_mrkdwn", "unescape")

# chat.postMessage asks for at most 4,000 characters in `text`
SLACK_TEXT_LIMIT = 4000

# Code and URLs are set aside before converting, so their content is never read as markup;
# a URL does not end with an emphasis mark, which closes the text around it
_HELD_RE = re.compile(r"```.*?```|`[^`\n]+`|https?://[^\s<>()\[\]`]*[^\s<>()\[\]`*_~.,;:!?]", re.DOTALL)
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+([^\n]+)$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[-*][ \t]+", re.MULTILINE)
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*|(?<!\w)__([^_\n]+)__(?!\w)")
_ITALIC_RE = re.compile(r"(?<![*\w])\*([^*\s][^*\n]*)\*(?![*\w])")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")
_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\(([^()\s]+)\)")
_QUOTE_RE = re.compile(r"^&gt;[ \t]?", re.MULTILINE)
_SLACK_LINK_RE = re.compile(r"<([^<>|]+)(?:\|[^<>]*)?>")
# Private-use characters, removed from the text first so it cannot contain a marker of its own
_HELD_OPEN, _HELD_CLOSE, _BOLD_MARK = "\ue000", "\ue001", "\ue002"
_MARKS = str.maketrans("", "", _HELD_OPEN + _HELD_CLOSE + _BOLD_MARK)
_HELD_MARK_RE = re.compile(f"{_HELD_OPEN}([0-9]+){_HELD_CLOSE}")
_FENCE = "```"


def escape(value: object) -> str:
    """Escape the three characters Slack treats as markup, so text cannot mention or link."""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text: str) -> str:
    """Turn the text of a received Slack message back into plain text."""
    plain = _SLACK_LINK_RE.sub(r"\1", text)
    return plain.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _heading(match: re.Match[str]) -> str:
    title = match.group(1).replace("*", "").strip()
    return f"{_BOLD_MARK}{title}{_BOLD_MARK}" if title else ""


def to_mrkdwn(markdown: str) -> str:
    """Convert a Markdown answer to Slack mrkdwn; links are written out so a label cannot hide its target."""
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        held.append(escape(match.group(0)))
        return f"{_HELD_OPEN}{len(held) - 1}{_HELD_CLOSE}"

    def restore(text: str) -> str:
        return _HELD_MARK_RE.sub(lambda m: held[int(m.group(1))], text)

    def link(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        return url if restore(label) == restore(url) else f"{label} ({url})"

    text = escape(_HELD_RE.sub(hold, markdown.translate(_MARKS)))
    text = _QUOTE_RE.sub("> ", text)
    text = _HEADING_RE.sub(_heading, text)
    text = _BULLET_RE.sub(r"\1• ", text)
    text = _BOLD_RE.sub(lambda m: f"{_BOLD_MARK}{m.group(1) or m.group(2)}{_BOLD_MARK}", text)
    text = _ITALIC_RE.sub(r"_\1_", text)
    text = _STRIKE_RE.sub(r"~\1~", text)
    text = _LINK_RE.sub(link, text)
    return restore(text.replace(_BOLD_MARK, "*"))


def split_text(text: str, limit: int = SLACK_TEXT_LIMIT) -> list[str]:
    """Split text into messages of at most limit characters, at paragraph, line or word ends when possible."""
    room = limit - 2 * (len(_FENCE) + 1)
    if room < 16:
        raise ValueError(f"limit must be at least {16 + 2 * (len(_FENCE) + 1)}, got {limit}")
    chunks: list[str] = []
    rest = text.strip("\n")
    while len(rest) > limit:
        window = rest[:room]
        cut = skip = 0
        for separator in ("\n\n", "\n", " "):
            index = window.rfind(separator)
            if index >= room // 2:
                cut, skip = index, len(separator)
                break
        else:
            cut = room
            # Never cut through an entity such as &amp;
            entity = window.rfind("&", room - 5)
            if entity != -1 and ";" not in window[entity:]:
                cut = entity
            # Never cut through a ``` delimiter; a longer move back than the reopened fence keeps progress
            if rest[cut] == "`" and (before := len(rest[:cut].rstrip("`"))) > len(_FENCE) + 1:
                cut = before
        chunk, rest = rest[:cut].rstrip(), rest[cut + skip :].lstrip("\n")
        # A code block cut in two is closed here and reopened in the next message, unless it ended there
        if chunk.count(_FENCE) % 2:
            chunk = f"{chunk}\n{_FENCE}"
            rest = rest[len(_FENCE) :].lstrip("\n") if rest.startswith(_FENCE) else f"{_FENCE}\n{rest}"
        if chunk:
            chunks.append(chunk)
    if rest.strip():
        chunks.append(rest)
    return chunks
