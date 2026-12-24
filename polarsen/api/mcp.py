from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
import contextvars
import datetime as dt
import inspect
import json
import os

from fastapi import APIRouter, Depends, Response
from fastapi.encoders import jsonable_encoder
from mcp.server import MCPServer, MethodMiddleware, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    INVALID_PARAMS,
    ListToolsResult,
    PaginatedRequestParams,
    Result,
    TextContent,
    ToolAnnotations,
)
from pydantic import Field
from starlette import status
from starlette.types import Receive, Scope, Send

from polarsen.common.chat import DEFAULT_ASK_MODEL
from polarsen.db.tokens import AuthenticatedToken, TokenScope
from .dependencies import acquire_conn, require_user_token
from .utils import APIException
from .v1 import ask_user_chat, get_user_chat_messages, list_user_chats, search_user_chats
from .v1_models import V1AskRequest, V1SearchRequest

__all__ = (
    "MAX_HIT_MESSAGES",
    "MCP_PROTOCOL_VERSION",
    "lifespan_mcp",
    "mcp_router",
    "mcp_server",
)

MCP_PROTOCOL_VERSION = "2025-11-25"
_SERVER_VERSION = "0.1.0"
# Conversation groups are unbounded; callers read past this with get_messages.
MAX_HIT_MESSAGES = 20

_TOOL_SCOPES: dict[str, TokenScope] = {
    "list_chats": "read",
    "get_messages": "read",
    "search_messages": "read",
    "ask_chat": "ask",
}

_current_auth: contextvars.ContextVar[AuthenticatedToken | None] = contextvars.ContextVar(
    "mcp_current_auth",
    default=None,
)
_SESSION_MANAGERS: list[StreamableHTTPSessionManager] = []
_TOOL_ARG_KEYS: dict[str, frozenset[str]] = {}

mcp_router = APIRouter(tags=["mcp"])


def _allowed_origins() -> list[str]:
    raw = os.getenv("MCP_ALLOWED_ORIGINS", "")
    return sorted({part.strip() for part in raw.split(",") if part.strip()})


def _require_current_auth() -> AuthenticatedToken:
    auth = _current_auth.get()
    if auth is None:
        raise RuntimeError("MCP request missing authenticated user token context")
    return auth


def _tool_ok(payload: Mapping[str, object]) -> CallToolResult:
    """Build a compact JSON text-only MCP tool result."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return CallToolResult(content=[TextContent(type="text", text=text)])


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _api_exception_to_tool_error(exc: APIException) -> CallToolResult:
    retry = exc.headers.get("Retry-After") if exc.headers else None
    suffix = f" (retry_after={retry}s)" if retry else ""
    return _tool_error(f"{exc.error_code}: {exc.reason}{suffix}")


class _ScopeFilterMiddleware(MethodMiddleware):
    """Filter tools/list and guard tools/call against the caller's PAT scopes."""

    async def on_list_tools(
        self,
        ctx: ServerRequestContext[object, object],
        params: PaginatedRequestParams,
        call_next: Callable[[ServerRequestContext[object, object], PaginatedRequestParams], Awaitable[ListToolsResult]],
    ) -> ListToolsResult:
        result = await call_next(ctx, params)
        auth = _require_current_auth()
        result.tools = [
            tool
            for tool in result.tools
            if (scope := _TOOL_SCOPES.get(tool.name)) is not None and auth.has_scope(scope)
        ]
        return result

    async def on_call_tool(
        self,
        ctx: ServerRequestContext[object, object],
        params: CallToolRequestParams,
        call_next: Callable[[ServerRequestContext[object, object], CallToolRequestParams], Awaitable[Result]],
    ) -> Result:
        auth = _require_current_auth()
        scope = _TOOL_SCOPES.get(params.name)
        if scope is None:
            raise MCPError(INVALID_PARAMS, f"Unknown tool {params.name[:200]!r}")
        if not auth.has_scope(scope):
            return _tool_error(f"Forbidden: token missing required scope {scope!r}")
        if params.arguments:
            extra = sorted(set(params.arguments) - _TOOL_ARG_KEYS.get(params.name, frozenset()))
            if extra:
                return _tool_error(f"Invalid tool arguments: unexpected parameter(s) {', '.join(extra)}")
        return await call_next(ctx, params)


mcp_server = MCPServer(
    name="polarsen",
    version=_SERVER_VERSION,
    middleware=[_ScopeFilterMiddleware()],
)


@mcp_server.tool(
    name="list_chats",
    description="List the user's accessible chat archives with message counts and indexing readiness.",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    structured_output=False,
)
async def _list_chats(
    offset: int = Field(default=0, ge=0, description="Zero-based offset into the user's accessible chats list"),
    limit: int = Field(default=100, ge=1, le=200, description="Maximum number of chat summaries to return (1 to 200)"),
) -> CallToolResult:
    auth = _require_current_auth()
    try:
        async with acquire_conn() as conn:
            all_chats = await list_user_chats(conn, auth)
    except APIException as exc:
        return _api_exception_to_tool_error(exc)
    sliced = all_chats[offset : offset + limit]
    has_more = offset + len(sliced) < len(all_chats)
    return _tool_ok(
        {
            "chats": [c.model_dump(mode="json") for c in sliced],
            "has_more": has_more,
            "next_offset": offset + len(sliced) if has_more else None,
        }
    )


@mcp_server.tool(
    name="get_messages",
    description="Read messages from an accessible chat archive with cursor pagination, around_id context, or filters.",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    structured_output=False,
)
async def _get_messages(
    chat_id: int = Field(gt=0, description="Unique chat archive identifier"),
    before_id: int | None = Field(
        default=None, gt=0, description="Return messages strictly older than this message ID"
    ),
    after_id: int | None = Field(default=None, gt=0, description="Return messages strictly newer than this message ID"),
    around_id: int | None = Field(default=None, gt=0, description="Anchor message ID for a centered context window"),
    window: int = Field(
        default=10, ge=1, le=50, description="Messages to include before and after around_id (1 to 50)"
    ),
    since: dt.datetime | None = Field(default=None, description="Inclusive lower bound on message sent_at (ISO-8601)"),
    until: dt.datetime | None = Field(default=None, description="Inclusive upper bound on message sent_at (ISO-8601)"),
    sender: str | None = Field(default=None, min_length=1, max_length=255, description="Filter by sender username"),
    q: str | None = Field(default=None, min_length=1, max_length=500, description="Case-insensitive substring filter"),
    limit: int = Field(default=50, ge=1, le=200, description="Maximum number of messages to return (1 to 200)"),
) -> CallToolResult:
    auth = _require_current_auth()
    try:
        async with acquire_conn() as conn:
            page = await get_user_chat_messages(
                conn,
                auth,
                chat_id=chat_id,
                before_id=before_id,
                after_id=after_id,
                around_id=around_id,
                window=window,
                since=since,
                until=until,
                sender=sender,
                q=q,
                limit=limit,
            )
    except APIException as exc:
        return _api_exception_to_tool_error(exc)
    return _tool_ok(page.model_dump(mode="json"))


@mcp_server.tool(
    name="search_messages",
    description=(
        "Run semantic search across one or all accessible chat archives. "
        f"Each hit holds at most {MAX_HIT_MESSAGES} messages; when messages_truncated is true, "
        "read on with get_messages and after_id set to the hit's last message ID."
    ),
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
    structured_output=False,
)
async def _search_messages(
    query: str = Field(min_length=1, max_length=1000, description="Natural-language semantic search query"),
    chat_id: int | None = Field(default=None, gt=0, description="Optional chat archive ID to narrow search scope"),
    limit: int = Field(default=5, ge=1, le=20, description="Maximum number of conversation groups to return (1 to 20)"),
) -> CallToolResult:
    auth = _require_current_auth()
    try:
        async with acquire_conn() as conn:
            resp = await search_user_chats(
                conn,
                auth,
                V1SearchRequest(query=query, chat_id=chat_id, limit=limit),
            )
    except APIException as exc:
        return _api_exception_to_tool_error(exc)
    return _tool_ok(
        {
            "query": resp.query,
            "results": [
                {
                    **hit.model_dump(mode="json", exclude={"messages"}),
                    "messages": [m.model_dump(mode="json") for m in hit.messages[:MAX_HIT_MESSAGES]],
                    "messages_truncated": len(hit.messages) > MAX_HIT_MESSAGES,
                }
                for hit in resp.results
            ],
        }
    )


@mcp_server.tool(
    name="ask_chat",
    description="Answer a question over an accessible chat archive using RAG and the user's stored BYOK LLM key.",
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
    structured_output=False,
)
async def _ask_chat(
    chat_id: int = Field(gt=0, description="Unique chat archive identifier to query"),
    question: str = Field(min_length=1, max_length=4000, description="Question to answer using RAG over the chat"),
    model: str = Field(
        default=DEFAULT_ASK_MODEL,
        min_length=1,
        max_length=128,
        description="Supported AI model identifier from /v1/models",
    ),
    limit: int = Field(default=5, ge=1, le=10, description="Number of conversation groups to retrieve as RAG context"),
) -> CallToolResult:
    auth = _require_current_auth()
    try:
        async with acquire_conn() as conn:
            answer = await ask_user_chat(
                conn,
                auth,
                chat_id=chat_id,
                body=V1AskRequest(question=question, model=model, limit=limit),
            )
    except APIException as exc:
        return _api_exception_to_tool_error(exc)
    return _tool_ok(jsonable_encoder(answer))


_TOOL_ARG_KEYS.update(
    {
        "list_chats": frozenset(inspect.signature(_list_chats).parameters),
        "get_messages": frozenset(inspect.signature(_get_messages).parameters),
        "search_messages": frozenset(inspect.signature(_search_messages).parameters),
        "ask_chat": frozenset(inspect.signature(_ask_chat).parameters),
    }
)


@asynccontextmanager
async def lifespan_mcp() -> AsyncGenerator[None]:
    """Run a fresh stateless StreamableHTTPSessionManager for the FastAPI app lifespan."""
    # streamable_http_app creates a fresh single-use session manager so repeated TestClient lifespans succeed.
    mcp_server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            validate_host=False,
            validate_origin=True,
            allowed_origins=_allowed_origins(),
        ),
    )
    manager = mcp_server.session_manager
    _SESSION_MANAGERS.append(manager)
    try:
        async with manager.run():
            yield
    finally:
        _SESSION_MANAGERS.remove(manager)


def _get_session_manager() -> StreamableHTTPSessionManager:
    if not _SESSION_MANAGERS:
        raise RuntimeError("MCP session manager is not initialized; enter lifespan_mcp() first")
    return _SESSION_MANAGERS[-1]


def _has_empty_origin_header(scope: Scope) -> bool:
    for name, value in scope.get("headers", ()):
        if name.lower() == b"origin" and not value.strip():
            return True
    return False


class _MCPASGIResponse(Response):
    """Delegate ASGI handling to the active StreamableHTTPSessionManager under the caller's PAT context."""

    def __init__(self, manager: StreamableHTTPSessionManager, auth: AuthenticatedToken | None = None) -> None:
        super().__init__()
        self._manager = manager
        self._auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if _has_empty_origin_header(scope):
            await Response("Invalid Origin header", status_code=status.HTTP_403_FORBIDDEN)(scope, receive, send)
            return
        if self._auth is None:
            await self._manager.handle_request(scope, receive, send)
            return
        tok = _current_auth.set(self._auth)
        try:
            await self._manager.handle_request(scope, receive, send)
        finally:
            _current_auth.reset(tok)


@mcp_router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
async def _mcp_method_not_allowed() -> Response:
    """Delegate GET/DELETE to the stateless MCP session manager for Origin guard and 405 Allow: POST."""
    return _MCPASGIResponse(_get_session_manager())


@mcp_router.post("/mcp")
async def _mcp_post(auth: AuthenticatedToken = Depends(require_user_token)) -> Response:
    """Handle stateless Streamable HTTP MCP JSON-RPC 2.0 requests via the official mcp SDK."""
    return _MCPASGIResponse(_get_session_manager(), auth)
