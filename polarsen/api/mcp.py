from collections.abc import Mapping
from dataclasses import dataclass
import datetime as dt
import json
import os
from typing import Literal, NotRequired, TypedDict

from fastapi import APIRouter, Depends, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette import status

from polarsen.db.tokens import AuthenticatedToken, TokenScope
from .dependencies import acquire_conn, require_user_token
from .utils import APIException
from .v1 import ask_user_chat, get_user_chat_messages, list_user_chats, search_user_chats
from .v1_models import V1AskRequest, V1SearchRequest

__all__ = ("MAX_MCP_TEXT_BYTES", "MCP_PROTOCOL_VERSION", "mcp_router", "truncate_mcp_text")

MCP_PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-11-25", "2025-06-18", "2025-03-26"})
_SERVER_VERSION = "0.1.0"
# Keep every MCP text content block strictly below 64 KiB for Claude/Codex client compatibility.
MAX_MCP_TEXT_BYTES = 60_000
_TRUNCATED_SUFFIX = "\n...[truncated]"

_JSONRPC_PARSE_ERROR = -32700
_JSONRPC_INVALID_REQUEST = -32600
_JSONRPC_METHOD_NOT_FOUND = -32601
_JSONRPC_INVALID_PARAMS = -32602

mcp_router = APIRouter(tags=["mcp"])


class _ListChatsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(default=0, ge=0, description="Zero-based offset into the user's accessible chats list")
    limit: int = Field(default=100, ge=1, le=200, description="Maximum number of chat summaries to return (1 to 200)")


class _GetMessagesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: int = Field(gt=0, description="Unique chat archive identifier")
    before_id: int | None = Field(default=None, gt=0, description="Return messages strictly older than this message ID")
    after_id: int | None = Field(default=None, gt=0, description="Return messages strictly newer than this message ID")
    around_id: int | None = Field(default=None, gt=0, description="Anchor message ID for a centered context window")
    window: int = Field(default=10, ge=1, le=50, description="Messages to include before and after around_id (1 to 50)")
    since: dt.datetime | None = Field(default=None, description="Inclusive lower bound on message sent_at (ISO-8601)")
    until: dt.datetime | None = Field(default=None, description="Inclusive upper bound on message sent_at (ISO-8601)")
    sender: str | None = Field(default=None, min_length=1, max_length=255, description="Filter by sender username")
    q: str | None = Field(default=None, min_length=1, max_length=500, description="Case-insensitive substring filter")
    limit: int = Field(default=50, ge=1, le=200, description="Maximum number of messages to return (1 to 200)")


class _SearchMessagesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000, description="Natural-language semantic search query")
    chat_id: int | None = Field(default=None, gt=0, description="Optional chat archive ID to narrow search scope")
    limit: int = Field(default=5, ge=1, le=20, description="Maximum number of conversation groups to return (1 to 20)")


class _AskChatArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: int = Field(gt=0, description="Unique chat archive identifier to query")
    question: str = Field(min_length=1, max_length=4000, description="Question to answer using RAG over the chat")
    model: str = Field(
        default="gpt-4.1",
        min_length=1,
        max_length=128,
        description="Supported AI model identifier from /v1/models",
    )
    limit: int = Field(default=5, ge=1, le=10, description="Number of conversation groups to retrieve as RAG context")


@dataclass(frozen=True, slots=True)
class _ToolSpec:
    name: Literal["list_chats", "get_messages", "search_messages", "ask_chat"]
    scope: TokenScope
    description: str
    args_model: type[BaseModel]
    read_only: bool
    idempotent: bool
    open_world: bool

    def to_mcp_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.args_model.model_json_schema(),
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": self.idempotent,
                "openWorldHint": self.open_world,
            },
        }


_TOOL_SPECS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        name="list_chats",
        scope="read",
        description="List the user's accessible chat archives with message counts and indexing readiness.",
        args_model=_ListChatsArgs,
        read_only=True,
        idempotent=True,
        open_world=False,
    ),
    _ToolSpec(
        name="get_messages",
        scope="read",
        description="Read messages from an accessible chat archive with cursor pagination, around_id context, or filters.",
        args_model=_GetMessagesArgs,
        read_only=True,
        idempotent=True,
        open_world=False,
    ),
    _ToolSpec(
        name="search_messages",
        scope="read",
        description="Run semantic search across one or all accessible chat archives.",
        args_model=_SearchMessagesArgs,
        read_only=True,
        idempotent=True,
        open_world=False,
    ),
    _ToolSpec(
        name="ask_chat",
        scope="ask",
        description="Answer a question over an accessible chat archive using RAG and the user's stored BYOK LLM key.",
        args_model=_AskChatArgs,
        read_only=False,
        idempotent=False,
        open_world=True,
    ),
)
_TOOLS_BY_NAME: dict[str, _ToolSpec] = {spec.name: spec for spec in _TOOL_SPECS}


def _allowed_origins() -> frozenset[str]:
    raw = os.getenv("MCP_ALLOWED_ORIGINS", "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _check_origin(request: Request) -> JSONResponse | None:
    origin = request.headers.get("origin")
    if origin is not None and origin not in _allowed_origins():
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": "Origin not allowed for /mcp"},
        )
    return None


def truncate_mcp_text(text: str, max_bytes: int = MAX_MCP_TEXT_BYTES) -> str:
    """Truncate plain text on a valid UTF-8 boundary so it stays strictly below max_bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = _TRUNCATED_SUFFIX.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    clipped = encoded[:budget].decode("utf-8", errors="ignore")
    return f"{clipped}{_TRUNCATED_SUFFIX}"


def _encode_compact(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class _ToolTextContent(TypedDict):
    type: Literal["text"]
    text: str


class _ToolResult(TypedDict):
    content: list[_ToolTextContent]
    isError: NotRequired[bool]


def _fit_json_payload(
    payload: Mapping[str, object],
    *,
    list_key: str | None = None,
    preserve_message_cursor: bool = False,
    anchor_id: int | None = None,
    offset_base: int | None = None,
    max_bytes: int = MAX_MCP_TEXT_BYTES,
) -> str:
    """Serialize payload as valid JSON strictly <= max_bytes, trimming nested/trailing records before strings."""
    text = _encode_compact(payload)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    trimmed = dict(payload)
    raw_items = trimmed.get(list_key) if list_key is not None else None
    if list_key is not None and isinstance(raw_items, list):
        items = list(raw_items)
        trimmed["truncated"] = True
        while items:
            # For search results with a single oversized hit, trim nested messages first to keep hit metadata/summary.
            if (
                list_key == "results"
                and len(items) == 1
                and isinstance(items[0], dict)
                and isinstance(items[0].get("messages"), list)
                and items[0]["messages"]
            ):
                top = dict(items[0])
                nested = list(top["messages"])
                nested.pop()
                top["messages"] = nested
                top["messages_truncated"] = True
                items[0] = top
            elif anchor_id is not None:
                anchor_idx = next(
                    (i for i, item in enumerate(items) if isinstance(item, dict) and item.get("id") == anchor_id),
                    None,
                )
                if anchor_idx is not None and len(items) > 1:
                    # Drop whichever end is farther from anchor_id so the requested message stays in context.
                    if anchor_idx >= (len(items) - 1 - anchor_idx):
                        items.pop(0)
                    else:
                        items.pop()
                elif anchor_idx is not None and len(items) == 1:
                    break
                else:
                    items.pop()
            else:
                items.pop()
            trimmed[list_key] = items
            if preserve_message_cursor and anchor_id is None:
                trimmed["has_more"] = True
                if items and isinstance(items[-1], dict) and isinstance(items[-1].get("id"), int):
                    trimmed["next_cursor"] = items[-1]["id"]
            if offset_base is not None:
                trimmed["has_more"] = True
                trimmed["next_offset"] = offset_base + len(items)
            candidate = _encode_compact(trimmed)
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate
        if anchor_id is None:
            trimmed[list_key] = []
            if preserve_message_cursor:
                trimmed["has_more"] = True
            if offset_base is not None:
                trimmed["has_more"] = True
                trimmed["next_offset"] = offset_base
            candidate = _encode_compact(trimmed)
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate

    if isinstance(trimmed.get("response"), str):
        trimmed["truncated"] = True
        if isinstance(trimmed.get("results"), list):
            trimmed["results"] = []
        raw_resp = str(trimmed["response"])
        # Binary-search character length so JSON escaping (\n, \", \uXXXX) never pushes output over max_bytes.
        lo, hi = 0, len(raw_resp)
        best = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            trimmed["response"] = f"{raw_resp[:mid]}{_TRUNCATED_SUFFIX}"
            candidate = _encode_compact(trimmed)
            if len(candidate.encode("utf-8")) <= max_bytes:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        if best:
            return best

    return _encode_compact({"truncated": True})


def _jsonrpc_headers(protocol_version: str = MCP_PROTOCOL_VERSION) -> dict[str, str]:
    return {"MCP-Protocol-Version": protocol_version}


def _jsonrpc_result(
    req_id: str | int,
    result: Mapping[str, object],
    *,
    protocol_version: str = MCP_PROTOCOL_VERSION,
) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": req_id, "result": result},
        headers=_jsonrpc_headers(protocol_version),
    )


def _jsonrpc_error(
    req_id: str | int | None,
    *,
    code: int,
    message: str,
    http_status: int = status.HTTP_200_OK,
) -> JSONResponse:
    return JSONResponse(
        status_code=http_status,
        content={"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        headers=_jsonrpc_headers(),
    )


def _tool_ok(
    payload: Mapping[str, object],
    *,
    list_key: str | None = None,
    preserve_message_cursor: bool = False,
    anchor_id: int | None = None,
    offset_base: int | None = None,
) -> _ToolResult:
    """Build a valid-JSON text-only MCP tool result, omitting isError on success."""
    text = _fit_json_payload(
        payload,
        list_key=list_key,
        preserve_message_cursor=preserve_message_cursor,
        anchor_id=anchor_id,
        offset_base=offset_base,
    )
    return {"content": [{"type": "text", "text": text}]}


def _tool_error(message: str) -> _ToolResult:
    return {"content": [{"type": "text", "text": truncate_mcp_text(message)}], "isError": True}


def _format_validation_error(exc: ValidationError) -> str:
    parts = [f"{'.'.join(str(loc) for loc in err['loc']) or 'arguments'}: {err['msg']}" for err in exc.errors()]
    return "Invalid tool arguments: " + "; ".join(parts)


async def _dispatch_tool(spec: _ToolSpec, arguments: dict[str, object], auth: AuthenticatedToken) -> _ToolResult:
    if not auth.has_scope(spec.scope):
        return _tool_error(f"Forbidden: token missing required scope {spec.scope!r}")

    try:
        parsed = spec.args_model.model_validate(arguments)
    except ValidationError as exc:
        return _tool_error(_format_validation_error(exc))

    try:
        async with acquire_conn() as conn:
            if isinstance(parsed, _ListChatsArgs):
                all_chats = await list_user_chats(conn, auth)
                sliced = all_chats[parsed.offset : parsed.offset + parsed.limit]
                has_more = parsed.offset + len(sliced) < len(all_chats)
                return _tool_ok(
                    {
                        "chats": [c.model_dump(mode="json") for c in sliced],
                        "has_more": has_more,
                        "next_offset": parsed.offset + len(sliced) if has_more else None,
                    },
                    list_key="chats",
                    offset_base=parsed.offset,
                )
            if isinstance(parsed, _GetMessagesArgs):
                page = await get_user_chat_messages(
                    conn,
                    auth,
                    chat_id=parsed.chat_id,
                    before_id=parsed.before_id,
                    after_id=parsed.after_id,
                    around_id=parsed.around_id,
                    window=parsed.window,
                    since=parsed.since,
                    until=parsed.until,
                    sender=parsed.sender,
                    q=parsed.q,
                    limit=parsed.limit,
                )
                return _tool_ok(
                    page.model_dump(mode="json"),
                    list_key="messages",
                    preserve_message_cursor=True,
                    anchor_id=parsed.around_id,
                )
            if isinstance(parsed, _SearchMessagesArgs):
                resp = await search_user_chats(
                    conn,
                    auth,
                    V1SearchRequest(query=parsed.query, chat_id=parsed.chat_id, limit=parsed.limit),
                )
                return _tool_ok(resp.model_dump(mode="json"), list_key="results")
            if isinstance(parsed, _AskChatArgs):
                answer = await ask_user_chat(
                    conn,
                    auth,
                    chat_id=parsed.chat_id,
                    body=V1AskRequest(question=parsed.question, model=parsed.model, limit=parsed.limit),
                )
                return _tool_ok(jsonable_encoder(answer), list_key="results")
    except APIException as exc:
        retry = exc.headers.get("Retry-After") if exc.headers else None
        suffix = f" (retry_after={retry}s)" if retry else ""
        return _tool_error(f"{exc.error_code}: {exc.reason}{suffix}")

    return _tool_error(f"Unsupported tool {spec.name!r}")


@mcp_router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
async def _mcp_method_not_allowed(request: Request) -> Response:
    """Stateless Streamable HTTP endpoint enforces Origin guard and rejects SSE GET and session DELETE."""
    origin_err = _check_origin(request)
    if origin_err is not None:
        return origin_err
    return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST"})


@mcp_router.post("/mcp")
async def _mcp_post(
    request: Request,
    auth: AuthenticatedToken = Depends(require_user_token),
) -> Response:
    """Handle stateless Streamable HTTP MCP JSON-RPC 2.0 requests (2025-11-25)."""
    origin_err = _check_origin(request)
    if origin_err is not None:
        return origin_err

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body)
    except ValueError:
        return _jsonrpc_error(None, code=_JSONRPC_PARSE_ERROR, message="Invalid JSON payload", http_status=400)

    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
        return _jsonrpc_error(
            None, code=_JSONRPC_INVALID_REQUEST, message="Invalid JSON-RPC 2.0 request", http_status=400
        )

    method: str = payload["method"]
    header_version = request.headers.get("mcp-protocol-version")
    if method != "initialize" and header_version is not None and header_version not in _SUPPORTED_PROTOCOL_VERSIONS:
        return _jsonrpc_error(
            None,
            code=_JSONRPC_INVALID_REQUEST,
            message=f"Unsupported MCP-Protocol-Version header {header_version!r}",
            http_status=status.HTTP_400_BAD_REQUEST,
        )

    has_id = "id" in payload
    if not has_id:
        return Response(status_code=status.HTTP_202_ACCEPTED, headers=_jsonrpc_headers())

    raw_id = payload.get("id")
    # MCP JSON-RPC request IDs MUST be non-null strings or integers (never null or bool).
    if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
        return _jsonrpc_error(None, code=_JSONRPC_INVALID_REQUEST, message="Invalid JSON-RPC id", http_status=400)
    req_id: str | int = raw_id

    params = payload.get("params")
    if params is not None and not isinstance(params, dict):
        return _jsonrpc_error(req_id, code=_JSONRPC_INVALID_PARAMS, message="params must be an object")
    params_dict: dict[str, object] = params if isinstance(params, dict) else {}

    if method == "initialize":
        requested_version = params_dict.get("protocolVersion")
        negotiated = (
            requested_version
            if isinstance(requested_version, str) and requested_version in _SUPPORTED_PROTOCOL_VERSIONS
            else MCP_PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "polarsen", "version": _SERVER_VERSION},
            },
            protocol_version=negotiated,
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        tools = [spec.to_mcp_dict() for spec in _TOOL_SPECS if auth.has_scope(spec.scope)]
        return _jsonrpc_result(req_id, {"tools": tools})

    if method == "tools/call":
        tool_name = params_dict.get("name")
        arguments = params_dict.get("arguments", {})
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return _jsonrpc_error(
                req_id, code=_JSONRPC_INVALID_PARAMS, message="tools/call requires name and arguments object"
            )
        spec = _TOOLS_BY_NAME.get(tool_name)
        if spec is None:
            return _jsonrpc_error(req_id, code=_JSONRPC_INVALID_PARAMS, message=f"Unknown tool {tool_name!r}")
        result = await _dispatch_tool(spec, arguments, auth)
        return _jsonrpc_result(req_id, result)

    return _jsonrpc_error(req_id, code=_JSONRPC_METHOD_NOT_FOUND, message=f"Method {method!r} not found")
