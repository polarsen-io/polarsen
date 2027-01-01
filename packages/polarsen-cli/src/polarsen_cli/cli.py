from getpass import getpass
from importlib import resources
from pathlib import Path
import sys
from typing import cast

import msgspec
from piou import Cli, CommandGroup, Option

from polarsen_cli import __version__
from polarsen_cli.auth import StoredToken, clear_token, load_token, save_token
from polarsen_cli.client import DEFAULT_ASK_MODEL, PolarsenAPIError, PolarsenClient
from polarsen_cli.config import resolve_base_url
from polarsen_cli.mcp_bridge import run_stdio_bridge
from polarsen_cli.models import AISource, Discussions, Sorter, TokenScope
from polarsen_cli.output import emit, fail

__all__ = ("cli", "run")

_VALID_SOURCES: frozenset[str] = frozenset({"openai", "mistral", "gemini", "grok", "self_hosted"})
_VALID_SCOPES: frozenset[str] = frozenset({"read", "ask", "upload", "keys", "tokens", "index"})
_VALID_SORTERS: frozenset[str] = frozenset({"polarsen", "agent"})

cli = Cli(description="User and agent CLI + stdio MCP bridge for the Polarsen /v1 API")

chats_group = CommandGroup("chats", help="Inspect accessible chat archives")
discussions_group = CommandGroup("discussions", help="Sort messages into discussions with your own agent")
keys_group = CommandGroup("keys", help="Manage BYOK LLM provider API keys")
tokens_group = CommandGroup("tokens", help="Manage personal API tokens")
links_group = CommandGroup("links", help="See and remove the chat accounts (such as Slack) linked to your account")

cli.add_command_group(chats_group)
cli.add_command_group(discussions_group)
cli.add_command_group(keys_group)
cli.add_command_group(tokens_group)
cli.add_command_group(links_group)


def _require_client(base_url: str | None = None) -> PolarsenClient:
    token = load_token()
    if token is None:
        fail("Not authenticated. Run `polarsen login` or set POLARSEN_TOKEN.", code="unauthorized")
    try:
        return PolarsenClient(token=token, base_url=base_url)
    except ValueError as exc:
        fail(str(exc), code="invalid_value")


def _handle_api_error(exc: PolarsenAPIError) -> None:
    fail(exc.message, code=exc.error_code or f"http_{exc.status_code}", details=_available_chats(exc))


def _available_chats(exc: PolarsenAPIError) -> dict[str, object]:
    """Return the conversations an upload can choose from, as `name (code)` lines."""
    available = exc.payload.get("available_chats")
    if not isinstance(available, list):
        return {}
    chats = [f"{c.get('name')} ({c.get('code')})" for c in available if isinstance(c, dict)]
    total = exc.payload.get("available_chats_total")
    if isinstance(total, int) and total > len(chats):
        chats.append(f"... and {total - len(chats)} more")
    return {"available_chats": chats, "hint": "Choose with --chat <name or code> (repeatable), or --chat '*' for all"}


@cli.command("version", help="Show the CLI version")
def _version() -> None:
    emit({"version": __version__})


@cli.command("login", help="Store a personal API token (pls_...) after verifying it against /v1/me")
def _login(
    token: str | None = Option(None, "--token", help="Personal API token (prefer --token-stdin or prompt)"),
    token_stdin: bool = Option(False, "--token-stdin", help="Read the personal API token from stdin"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    no_verify: bool = Option(False, "--no-verify", help="Save the token without verifying against /v1/me"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    raw = (
        sys.stdin.read().strip()
        if token_stdin
        else (token.strip() if token else getpass("Polarsen PAT (pls_...): ").strip())
    )
    if not raw:
        fail("Personal API token must not be empty", code="invalid_value")
    resolved_base = resolve_base_url(base_url)
    stored = StoredToken(access_token=raw, base_url=resolved_base)
    user_info = None
    if not no_verify:
        try:
            with PolarsenClient(token=stored, base_url=resolved_base) as client:
                user_info = client.me()
        except PolarsenAPIError as exc:
            _handle_api_error(exc)
    save_token(stored)
    emit(
        {
            "status": "ok",
            "base_url": resolved_base,
            "verified": not no_verify,
            "user_id": user_info.user_id if user_info else None,
            "scopes": user_info.scopes if user_info else None,
        },
        pretty=pretty,
    )


@cli.command("logout", help="Delete the locally stored personal API token")
def _logout() -> None:
    emit({"status": "ok", "removed": clear_token()})


@cli.command("me", help="Show the authenticated user and token scope metadata")
def _me(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.me(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("models", help="List supported AI models")
def _models(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.models(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@chats_group.command("list", help="List accessible chat archives")
def _chats_list(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.list_chats(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@chats_group.command("get", help="Show details for one chat archive")
def _chats_get(
    chat_id: int = Option(..., help="Chat archive ID"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.get_chat(chat_id), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("messages", help="Read messages from one chat archive")
def _messages(
    chat_id: int = Option(..., help="Chat archive ID"),
    before_id: int | None = Option(None, "--before-id", help="Cursor: messages before this ID"),
    after_id: int | None = Option(None, "--after-id", help="Cursor: messages after this ID"),
    around_id: int | None = Option(None, "--around-id", help="Anchor message ID for context window"),
    window: int = Option(10, "--window", help="Context window size around --around-id"),
    since: str | None = Option(None, "--since", help="ISO-8601 lower bound on sent_at"),
    until: str | None = Option(None, "--until", help="ISO-8601 upper bound on sent_at"),
    sender: str | None = Option(None, "--sender", help="Filter by sender username"),
    q: str | None = Option(None, "-q", "--query", help="Literal substring search inside messages"),
    limit: int = Option(50, "--limit", help="Maximum messages to return (1-200)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            page = client.get_messages(
                chat_id,
                before_id=before_id,
                after_id=after_id,
                around_id=around_id,
                window=window if around_id is not None else None,
                since=since,
                until=until,
                sender=sender,
                q=q,
                limit=limit,
            )
            emit(page, pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("search", help="Run semantic search across accessible chat archives")
def _search(
    query: str = Option(..., help="Semantic search query"),
    chat_id: int | None = Option(None, "--chat-id", help="Restrict search to one chat archive ID"),
    limit: int = Option(5, "--limit", help="Maximum groups to return (1-20)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if not 1 <= limit <= 20:
        fail("--limit must be between 1 and 20", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.search(query, chat_id=chat_id, limit=limit), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("ask", help="Ask a RAG question over one chat archive")
def _ask(
    chat_id: int = Option(..., help="Chat archive ID"),
    question: str = Option(..., help="Question to ask"),
    model: str = Option(DEFAULT_ASK_MODEL, "--model", help="AI model name"),
    limit: int = Option(5, "--limit", help="Number of context groups (1-10)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if not 1 <= limit <= 10:
        fail("--limit must be between 1 and 10", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.ask(chat_id, question, model=model, limit=limit), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@discussions_group.command("sorter", help="Choose who sorts the messages of your account: polarsen or agent")
def _discussions_sorter(
    sorter: str = Option(..., help="polarsen (with your AI key) or agent (your own, with next and save)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if sorter not in _VALID_SORTERS:
        fail(f"Invalid sorter {sorter!r}. Expected one of: {', '.join(sorted(_VALID_SORTERS))}", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.set_sorter(cast(Sorter, sorter)), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@discussions_group.command("next", help="Get the oldest messages of a chat still to sort")
def _discussions_next(
    chat_id: int = Option(..., help="Chat archive ID"),
    limit: int = Option(100, "--limit", help="Maximum number of messages (1-500)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if not 1 <= limit <= 500:
        fail("--limit must be between 1 and 500", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.next_discussions(chat_id, limit=limit), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@discussions_group.command("save", help="Save the discussions of the messages given by next, all or none")
def _discussions_save(
    chat_id: int = Option(..., help="Chat archive ID"),
    path: str = Option(..., help='JSON file with "days" and "discussions", or - for stdin'),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        raw = sys.stdin.buffer.read() if path == "-" else Path(path).expanduser().read_bytes()
        discussions = msgspec.json.decode(raw, type=Discussions)
    except (OSError, msgspec.DecodeError) as exc:
        fail(f"Cannot read the discussions: {exc}", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.save_discussions(chat_id, discussions), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("skill", help="Print the instructions that teach an AI agent to sort and search your chats")
def _skill() -> None:
    sys.stdout.write(resources.files("polarsen_cli").joinpath("SKILL.md").read_text(encoding="utf-8"))


@cli.command("upload", help="Upload a chat export file for ingestion")
def _upload(
    file_path: Path = Option(
        ..., help="Path to export file (Telegram result.json, Slack export ZIP, WhatsApp .txt or .zip)"
    ),
    filename: str | None = Option(None, "--filename", help="Override upload filename"),
    chat_type: str = Option("telegram", "--chat-type", help="Archive chat type: telegram, slack or whatsapp"),
    mime_type: str | None = Option(
        None, "--mime-type", help="Upload MIME type (default depends on --chat-type and the file name)"
    ),
    # piou only accumulates a repeated flag for a plain list type
    chats: list[str] = Option(
        [], "--chat", help="Conversation to import from a Slack export, by name or code (repeatable, '*' for all)"
    ),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(
                client.upload_file(file_path, filename=filename, chat_type=chat_type, mime_type=mime_type, chats=chats),
                pretty=pretty,
            )
    except FileNotFoundError as exc:
        fail(str(exc), code="not_found")
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("uploads", help="List active chat export uploads and their ingestion status")
def _uploads(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.list_uploads(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@keys_group.command("list", help="Show which BYOK provider API keys are configured (status only)")
def _keys_list(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.list_keys(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@keys_group.command("set", help="Set or rotate a BYOK provider API key")
def _keys_set(
    source: str = Option(..., help="Provider name: openai, mistral, gemini, grok, or self_hosted"),
    api_key_stdin: bool = Option(False, "--api-key-stdin", help="Read the provider API key from stdin"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if source not in _VALID_SOURCES:
        fail(f"Invalid source {source!r}; expected one of {sorted(_VALID_SOURCES)}", code="invalid_value")
    raw_key = sys.stdin.read().strip() if api_key_stdin else getpass(f"{source} API key: ").strip()
    if not raw_key:
        fail("API key must not be empty", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.set_key(cast(AISource, source), raw_key), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@keys_group.command("delete", help="Delete a stored BYOK provider API key")
def _keys_delete(
    source: str = Option(..., help="Provider name: openai, mistral, gemini, grok, or self_hosted"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    if source not in _VALID_SOURCES:
        fail(f"Invalid source {source!r}; expected one of {sorted(_VALID_SOURCES)}", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            emit(client.delete_key(cast(AISource, source)), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@tokens_group.command("list", help="List personal API tokens for your account")
def _tokens_list(
    include_revoked: bool = Option(False, "--include-revoked", help="Include revoked tokens"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.list_tokens(include_revoked=include_revoked), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@tokens_group.command("create", help="Create an attenuated personal API token")
def _tokens_create(
    name: str = Option(..., help="Human-readable token name"),
    scopes: str = Option("read", "--scopes", help="Comma-separated scopes (read,ask,upload,keys,tokens,index)"),
    chat_ids: str | None = Option(None, "--chat-ids", help="Optional comma-separated chat ID allowlist"),
    expires_in_days: int | None = Option(None, "--expires-in-days", help="Optional lifetime in days (1-3650)"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    raw_scopes = [s.strip() for s in scopes.split(",") if s.strip()]
    if not raw_scopes or any(s not in _VALID_SCOPES for s in raw_scopes):
        fail(
            f"Invalid scopes {scopes!r}; expected comma-separated subset of {sorted(_VALID_SCOPES)}",
            code="invalid_value",
        )
    parsed_scopes = [cast(TokenScope, s) for s in raw_scopes]
    allowed_chats: list[int] | None = None
    if chat_ids is not None:
        try:
            allowed_chats = [int(part.strip()) for part in chat_ids.split(",") if part.strip()]
        except ValueError:
            fail(f"Invalid --chat-ids {chat_ids!r}; expected comma-separated integers", code="invalid_value")
    try:
        with _require_client(base_url) as client:
            created = client.create_token(
                name=name,
                scopes=parsed_scopes,
                allowed_chat_ids=allowed_chats,
                expires_in_days=expires_in_days,
            )
            emit(created, pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@tokens_group.command("revoke", help="Revoke one personal API token by ID")
def _tokens_revoke(
    token_id: int = Option(..., help="Token ID to revoke"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.revoke_token(token_id), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


def _describe(name: str | None, identifier: str) -> str:
    return f"{name} ({identifier})" if name else identifier


@cli.command("link", help="Link a chat account (such as Slack) to your Polarsen account with its one-time code")
def _link(
    code: str = Option(..., help="One-time code the Polarsen app showed you"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    # No flag skips the question: the person owning the token must see who they are letting in
    if not sys.stdin.isatty():
        fail("`polarsen link` asks for confirmation and needs an interactive terminal", code="invalid_action")
    try:
        with _require_client(base_url) as client:
            preview = client.link(code, confirm=False)
            sys.stderr.write(
                f"This links the {preview.provider} user {_describe(preview.account_name, preview.account_id)}"
                f" in workspace {_describe(preview.workspace_name, preview.workspace_id)} to your Polarsen account.\n"
                "Whoever uses that account will be able to ask questions about all your chats.\n"
                "Go on only if you asked for this code yourself and the user above is you.\n"
            )
            sys.stderr.flush()
            if input("Link this account? [y/N] ").strip().lower() not in ("y", "yes"):
                fail("Nothing was linked", code="cancelled")
            emit(client.link(code, confirm=True), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@links_group.command("list", help="List the chat accounts that can ask about your chats")
def _links_list(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.list_links(), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@links_group.command("remove", help="Remove a linked chat account, so it can no longer ask about your chats")
def _links_remove(
    provider: str = Option(..., help="Platform of the account, as shown by `polarsen links list` (e.g. slack)"),
    workspace_id: str = Option(..., help="workspace_id shown by `polarsen links list`"),
    account_id: str = Option(..., help="account_id shown by `polarsen links list`"),
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
    pretty: bool = Option(False, "--pretty", help="Pretty-print JSON output"),
) -> None:
    try:
        with _require_client(base_url) as client:
            emit(client.remove_link(provider, workspace_id, account_id), pretty=pretty)
    except PolarsenAPIError as exc:
        _handle_api_error(exc)


@cli.command("mcp", help="Run a stdio-to-Streamable-HTTP MCP bridge against /mcp")
def _mcp(
    base_url: str | None = Option(None, "--base-url", help="Polarsen API base URL"),
) -> None:
    with _require_client(base_url) as client:
        run_stdio_bridge(client, sys.stdin, sys.stdout)


def run() -> None:
    cli.run()
