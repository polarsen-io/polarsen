import asyncpg
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette import status

from polarsen.db.identities import LINK_CODE_TTL_MINUTES, IdentityLinkCode, UserIdentity
from polarsen.db.tokens import AuthenticatedToken
from .data import User as UserDB
from .dependencies import check_token_chat_access, get_conn, require_internal_api_token
from .models import AIModel, AskQuestion, MODELS, Status
from .utils import APIException, ErrorCode
from .v1 import ask_user_chat, list_user_chats
from .v1_models import V1AskRequest, V1ChatSummary

__all__ = ("slack",)

# Only the Slack app holds the shared token; the user is always resolved here from the Slack identity
slack = APIRouter(prefix="/slack", tags=["slack"], dependencies=[Depends(require_internal_api_token)])

# Kept apart from the Telegram bot's keys, which it rewrites from its own cache
_CHAT_KEY = "slack_selected_chat_id"
_MODEL_KEY = "slack_selected_model"
_SLACK_ID_PATTERN = r"^[A-Z0-9]{2,32}$"


class SlackLinkCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_name: str | None = Field(default=None, max_length=199, description="Slack workspace name, if known")
    account_name: str | None = Field(default=None, max_length=199, description="Slack user name, if known")


class SlackLinkCode(BaseModel):
    code: str = Field(min_length=1, max_length=64, description="One-time code to pass to `polarsen link`")
    expires_in_minutes: int = Field(ge=1, le=1440, description="Minutes until the code stops working")


class SlackChats(BaseModel):
    selected_chat_id: int | None = Field(gt=0, description="Chat questions are asked to, or null when none is set")
    chats: list[V1ChatSummary] = Field(description="Chat archives owned by the linked user")


class SlackSelectChat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: int = Field(gt=0, description="Chat archive to ask questions to")


class SlackModels(BaseModel):
    selected_model: str | None = Field(max_length=128, description="Model answering questions, or null when unset")
    models: list[AIModel] = Field(description="Models of the providers the user has stored an API key for")


class SlackSelectModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=128, description="Supported AI model identifier")


class SlackAskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000, description="Question to answer over the selected chat")


def _external_id(
    team_id: str = Query(pattern=_SLACK_ID_PATTERN, description="Slack workspace ID the request came from"),
    slack_user_id: str = Query(pattern=_SLACK_ID_PATTERN, description="Slack user ID the request came from"),
) -> str:
    return UserIdentity.slack_external_id(team_id, slack_user_id)


def _not_linked() -> APIException:
    return APIException(
        status_code=status.HTTP_404_NOT_FOUND,
        reason="This Slack user is not linked to a Polarsen account",
        error_code=ErrorCode.user_not_found,
    )


async def _linked_user(
    external_id: str = Depends(_external_id),
    conn: asyncpg.Connection = Depends(get_conn),
) -> AuthenticatedToken:
    """Resolve the Slack identity to its linked user, with the read and ask rights a link grants."""
    user_id = await UserIdentity.get_user_id(conn, "slack", external_id)
    if user_id is None:
        raise _not_linked()
    return AuthenticatedToken(token_id=0, user_id=user_id, scopes=frozenset({"read", "ask"}), allowed_chat_ids=None)


@slack.post("/link-codes", status_code=status.HTTP_201_CREATED)
async def _slack_create_link_code(
    body: SlackLinkCodeRequest,
    external_id: str = Depends(_external_id),
    conn: asyncpg.Connection = Depends(get_conn),
) -> SlackLinkCode:
    """Issue the one-time code an unlinked Slack user passes to `polarsen link`."""
    # Checked after the code is stored, so a link made meanwhile is seen and the code rolled back
    async with conn.transaction():
        code = await IdentityLinkCode.create(
            conn,
            provider="slack",
            external_id=external_id,
            workspace_name=body.workspace_name,
            account_name=body.account_name,
        )
        if await UserIdentity.get_user_id(conn, "slack", external_id) is not None:
            raise APIException(
                status_code=status.HTTP_409_CONFLICT,
                reason="This Slack user is already linked to a Polarsen account",
                error_code=ErrorCode.already_exists,
            )
    return SlackLinkCode(code=code, expires_in_minutes=LINK_CODE_TTL_MINUTES)


@slack.delete("/link")
async def _slack_unlink(
    external_id: str = Depends(_external_id),
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Remove the link between the Slack user and its Polarsen account."""
    if not await UserIdentity.unlink(conn, "slack", external_id, user_id=auth.user_id):
        raise _not_linked()
    return Status(status="ok", message="Unlinked")


@slack.get("/chats")
async def _slack_list_chats(
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> SlackChats:
    """List the linked user's chat archives and the one questions are asked to."""
    chats = await list_user_chats(conn, auth)
    meta = await UserDB.get_meta(conn, auth.user_id)
    return SlackChats(selected_chat_id=_current_chat_id(meta, chats), chats=chats)


@slack.put("/chats/selected")
async def _slack_select_chat(
    body: SlackSelectChat,
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Choose which of the linked user's chat archives questions are asked to."""
    if not await check_token_chat_access(conn, auth, body.chat_id):
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"Chat {body.chat_id} not found",
            error_code=ErrorCode.not_found,
        )
    await UserDB.merge_meta(conn, auth.user_id, {_CHAT_KEY: body.chat_id})
    return Status(status="ok", message=f"Selected chat {body.chat_id}")


async def _usable_models(conn: asyncpg.Connection, user_id: int) -> list[AIModel]:
    """Return the models of the providers the user has stored an API key for."""
    with_key = await UserDB.list_api_key_sources(conn, user_id)
    return [model for model in MODELS if with_key.get(model["source"])]


@slack.get("/models")
async def _slack_list_models(
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> SlackModels:
    """List the models the linked user can use with the API keys they stored, and the selected one."""
    meta = await UserDB.get_meta(conn, auth.user_id)
    selected = meta.get(_MODEL_KEY)
    return SlackModels(
        selected_model=selected if isinstance(selected, str) else None,
        models=await _usable_models(conn, auth.user_id),
    )


@slack.put("/models/selected")
async def _slack_select_model(
    body: SlackSelectModel,
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> Status:
    """Choose the model that answers the linked user's questions."""
    source = next((model["source"] for model in MODELS if model["name"] == body.model), None)
    if source is None:
        raise APIException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            reason=f"Unknown model name {body.model!r}",
            error_code=ErrorCode.invalid_value,
        )
    if all(model["name"] != body.model for model in await _usable_models(conn, auth.user_id)):
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"No API key configured for {source}",
            error_code=ErrorCode.missing_api_key,
        )
    await UserDB.merge_meta(conn, auth.user_id, {_MODEL_KEY: body.model})
    return Status(status="ok", message=f"Selected model {body.model}")


def _current_chat_id(meta: dict, chats: list[V1ChatSummary]) -> int | None:
    """Return the selected chat if the user still owns it, else their only chat, else None."""
    chat_ids = {chat.id for chat in chats}
    selected = meta.get(_CHAT_KEY)
    if isinstance(selected, int) and selected in chat_ids:
        return selected
    return next(iter(chat_ids)) if len(chat_ids) == 1 else None


@slack.post("/ask")
async def _slack_ask(
    body: SlackAskRequest,
    auth: AuthenticatedToken = Depends(_linked_user),
    conn: asyncpg.Connection = Depends(get_conn),
) -> AskQuestion:
    """Answer a question over the linked user's selected chat, through the same checks and limits as /v1."""
    meta = await UserDB.get_meta(conn, auth.user_id)
    chat_id = _current_chat_id(meta, await list_user_chats(conn, auth))
    if chat_id is None:
        raise APIException(
            status_code=status.HTTP_409_CONFLICT,
            reason="No chat selected",
            error_code=ErrorCode.invalid_action,
            missing="chat",
        )
    model = meta.get(_MODEL_KEY)
    if not isinstance(model, str):
        raise APIException(
            status_code=status.HTTP_409_CONFLICT,
            reason="No model selected",
            error_code=ErrorCode.invalid_action,
            missing="model",
        )
    return await ask_user_chat(conn, auth, chat_id=chat_id, body=V1AskRequest(question=body.question, model=model))
