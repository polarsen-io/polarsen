import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
from fastapi import APIRouter, Depends, FastAPI, Path as PathParam, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette import status
from tracktolib.utils import BytesBuffer

from polarsen import env
from polarsen.common.chat import ChatSession
from polarsen.common.utils import AISource, get_source_from_model
from polarsen.db import ChatArchive, ChatBusyError, ChatUpload as ChatUploadDB
from polarsen.db.crypto import get_fernet
from polarsen.logs import logs
from polarsen.s3_utils import s3_delete_object, s3_file_upload
from polarsen.utils import compute_md5
from .data import Question as QuestionDB, User as UserDB, check_access_to_chat
from .dependencies import connect_pg, get_client, get_conn, get_s3_client, require_internal_api_token
from .models import (
    AIModel,
    ApiKeyPayload,
    ChatType,
    ChatUpload,
    MODELS,
    NewUser,
    SourcedAskQuestion,
    SourcedEmbeddingResult,
    Status,
    UploadChatChoice,
    User,
)
from .mcp import lifespan_mcp, mcp_router
from .mini_app import mini_app_router
from .slack import slack as slack_router
from .utils import APIException, ErrorCode, get_user, resolve_upload_chat_codes
from .v1 import v1 as v1_router


VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Fail at API startup rather than at import, so CLI and DB tooling can import polarsen.env.
    env.get_internal_api_token()
    get_fernet()
    async with connect_pg(os.environ["_PG_URL"]), lifespan_mcp():
        yield


app = FastAPI(
    version=VERSION,
    lifespan=lifespan,
)


@app.get("/version")
def read_root():
    return {"version": VERSION}


@app.get("/health")
def health_check():
    return {"status": "ok"}


# Every route on this router needs the shared token
internal = APIRouter(dependencies=[Depends(require_internal_api_token)])

USER_TAG = "user"


@internal.post("/users", tags=[USER_TAG])
async def _create_user(user: NewUser, conn=Depends(get_conn)) -> User:
    """Create a new user."""
    async with conn.transaction():
        await UserDB.upsert(
            conn,
            telegram_id=user.telegram_id,
            first_name=user.first_name,
            last_name=user.last_name,
            meta=user.meta,
            api_keys=user.api_keys,
        )
        data = await get_user(conn, telegram_id=user.telegram_id)
        if data is None:
            raise ValueError(f"Failed to create user with telegram_id {user.telegram_id}")
    return data


@internal.post("/users/bulk", tags=[USER_TAG])
async def _create_users(users: list[NewUser], conn=Depends(get_conn)) -> Status:
    """Create a new user."""
    async with conn.transaction():
        # TODO: optimize this to use a single query
        for user in users:
            await UserDB.upsert(
                conn,
                telegram_id=user.telegram_id,
                first_name=user.first_name,
                last_name=user.last_name,
                meta=user.meta,
                api_keys=user.api_keys,
            )
    return Status(status="ok", message=f"Created {len(users)} users successfully.")


@internal.put("/users/{user_id}/keys/{source}", tags=[USER_TAG])
async def _set_user_api_key(user_id: int, source: AISource, body: ApiKeyPayload, conn=Depends(get_conn)) -> Status:
    """Atomically set one encrypted BYOK provider key for a user."""
    updated = await UserDB.set_api_key(conn, user_id=user_id, source=source, raw_key=body.api_key)
    if not updated:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"User {user_id} not found",
            error_code=ErrorCode.not_found,
        )
    return Status(status="ok", message=f"Updated API key for {source}")


@internal.delete("/users/{user_id}/keys/{source}", tags=[USER_TAG])
async def _delete_user_api_key(user_id: int, source: AISource, conn=Depends(get_conn)) -> Status:
    """Atomically delete one BYOK provider key for a user."""
    updated = await UserDB.delete_api_key(conn, user_id=user_id, source=source)
    if not updated:
        raise APIException(
            status_code=status.HTTP_404_NOT_FOUND,
            reason=f"User {user_id} not found",
            error_code=ErrorCode.not_found,
        )
    return Status(status="ok", message=f"Deleted API key for {source}")


@internal.get("/users", tags=[USER_TAG])
async def _get_user(
    telegram_id: str = Query(description="Telegram user ID in the format 'user{telegram_id}'"),
    conn=Depends(get_conn),
) -> User | None:
    """Get a user by Telegram ID, or null when unknown."""
    return await get_user(conn, telegram_id=telegram_id)


CHAT_TAG = "chat"


@internal.get("/chats/{chat_id}/ask", tags=[CHAT_TAG])
async def _ask_question(
    chat_id: int,
    question: str,
    user_id: int,
    model: str,
    api_key: str | None = None,
    conn=Depends(get_conn),
) -> SourcedAskQuestion:
    """Ask a question regarding a chat, resolving the user's live stored BYOK key when api_key is omitted."""
    if not await check_access_to_chat(conn, chat_id, user_id):
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason=f"User {user_id} does not have access to chat {chat_id}",
            error_code=ErrorCode.forbidden,
        )
    resolved_key = api_key.strip() if api_key is not None else None
    if not resolved_key:
        source = get_source_from_model(model)
        resolved_key = await UserDB.get_decrypted_api_key(conn, user_id, source)
        if not resolved_key:
            raise APIException(
                status_code=status.HTTP_400_BAD_REQUEST,
                reason=f"No API key configured for {source}",
                error_code=ErrorCode.missing_api_key,
            )
    chat_sessions = ChatSession.get_session(
        model_name=model, api_key=resolved_key, rag_api_key=env.MISTRAL_API_KEY or ""
    )
    chat_username = await UserDB.get_telegram_chat_username(conn, chat_id, user_id)
    resp, debug = await chat_sessions.ask_rag(
        conn=conn, chat_id=chat_id, question=question, user=chat_username, limit=3
    )
    meta = await conn.fetchval("SELECT meta FROM general.users WHERE id = $1", user_id)
    _question = QuestionDB(
        question=question,
        user_id=user_id,
        chat_id=chat_id,
        meta=meta,
    )
    question_id = await _question.save(conn)

    results: list[SourcedEmbeddingResult] = [
        {
            "summary": result["summary"],
            "title": result["title"],
            "day": result["day"],
            "distance": result["distance"],
            "messages": [
                {
                    "user": msg["user"] or None,
                    "message": msg["message"],
                    "sent_at": dt.datetime.fromisoformat(msg["sent_at"]),
                }
                for msg in sorted(result["messages"], key=lambda m: (m["sent_at"], m["id"]))
            ],
        }
        for result in debug["results"]
    ]
    return SourcedAskQuestion(response=resp, results=results, question_id=question_id)


async def _read_export_body(request: Request, max_bytes: int) -> bytes:
    """Read the export body, rejecting it as soon as it grows past max_bytes."""
    buf = BytesBuffer()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > max_bytes:
            raise APIException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                reason=f"Export exceeds the {max_bytes} byte upload limit",
                error_code=ErrorCode.invalid_file,
            )
        buf.put(chunk)
    return buf.get_all()


async def _iter_body(content: bytes) -> AsyncIterator[bytes]:
    """Yield an already-read body as a stream for the S3 upload."""
    yield content


@internal.post("/chats/upload", tags=[CHAT_TAG])
async def _upload_chat(
    request: Request,
    user_id: int,
    filename: str,
    mime_type: str,
    chat_type: ChatType,
    chat_id: int | None = None,
    chats: list[UploadChatChoice] | None = Query(
        default=None,
        max_length=1000,
        description="Conversations to import from an export holding several (code or name), or * for all",
    ),
    conn=Depends(get_conn),
    s3=Depends(get_s3_client),
    session=Depends(get_client),
) -> ChatUpload:
    """Upload a chat file."""
    if chat_id is not None and not await check_access_to_chat(conn, chat_id, user_id):
        raise APIException(
            status_code=status.HTTP_403_FORBIDDEN,
            reason=f"User {user_id} does not have access to chat {chat_id}",
            error_code=ErrorCode.forbidden,
        )
    # TODO: Fix that later and use Content-Length
    _content_length = request.headers.get("X-Content-Length")
    if _content_length is None:
        raise APIException(
            status_code=status.HTTP_411_LENGTH_REQUIRED,
            reason="Missing X-Content-Length header",
            error_code=ErrorCode.invalid_headers,
        )
    content_length = int(_content_length)
    max_bytes = env.CHAT_UPLOAD_MAX_BYTES
    if content_length > max_bytes:
        raise APIException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            reason=f"Export exceeds the {max_bytes} byte upload limit",
            error_code=ErrorCode.invalid_file,
        )
    content = await _read_export_body(request, max_bytes=max_bytes)
    get_hash, update_hash = compute_md5()

    file_path = f"{user_id}/{uuid.uuid4().hex}-{filename}"

    _chat_type = await conn.fetchrow(
        """
                                       SELECT id, name
                                       FROM general.chat_types
                                       WHERE internal_code = $1
                                       """,
        chat_type,
    )
    if _chat_type is None:
        raise APIException(
            status_code=status.HTTP_400_BAD_REQUEST,
            reason=f"Invalid chat type {chat_type!r}",
            error_code=ErrorCode.invalid_token,
        )
    chat_type_id = _chat_type["id"]
    chat_codes = await resolve_upload_chat_codes(chat_type, content, filename, chats)
    bucket = env.CHAT_UPLOADS_S3_BUCKET
    if not bucket:
        raise ValueError("CHAT_UPLOADS_S3_BUCKET must be set")
    async with conn.transaction():
        await s3_file_upload(
            s3,
            session,
            data=_iter_body(content),
            bucket=bucket,
            key=file_path,
            on_chunk_received=update_hash,
            content_length=content_length,
            # content_length=int(content_length) if content_length is not None else None
        )
        try:
            file_hash = get_hash()
            chat_upload = ChatUploadDB(
                user_id=user_id,
                filename=filename,
                md5=file_hash,
                mime_type=mime_type,
                file_path=file_path,
                file_size=content_length,
                chat_type_id=chat_type_id,
                chat_codes=chat_codes,
            )
            await chat_upload.supersede_failed(conn, max_retries=env.MAX_INGESTION_RETRIES)
            try:
                file_id = await chat_upload.save(conn)
            except asyncpg.UniqueViolationError:
                raise APIException(
                    status_code=status.HTTP_409_CONFLICT,
                    reason=f"File {filename!r} already uploaded by user {user_id!r}",
                    error_code=ErrorCode.already_exists,
                )
        except Exception as e:
            # TODO: Remove the uploaded file from S3 if database operation fails
            try:
                await s3_delete_object(s3=s3, client=session, bucket=bucket, key=file_path)
            except Exception as e2:
                logs.warning(f"Failed to delete S3 object {file_path.partition('-')[0]!r}")
                raise e2 from e
            raise e
    logs.info(f"Uploaded file {file_id} for user {user_id}")

    return ChatUpload(
        file_id=file_id,
        filename=filename,
        chat_type=_chat_type["name"],
        created_at=chat_upload.created_at,
        file_path=file_path,
        processed_at=chat_upload.processed_at,
        status="pending",
    )


@internal.delete("/chats/{chat_id}", tags=[CHAT_TAG])
async def _delete_chat(
    chat_id: int = PathParam(gt=0, description="Chat to delete"),
    user_id: int = Query(gt=0, description="Owner of the chat"),
    conn=Depends(get_conn),
    s3=Depends(get_s3_client),
    session=Depends(get_client),
) -> Status:
    """Delete an owner's chat for good: its exports, messages, index and questions."""
    bucket = env.CHAT_UPLOADS_S3_BUCKET
    if not bucket:
        raise ValueError("CHAT_UPLOADS_S3_BUCKET must be set")
    try:
        async with conn.transaction():
            archive = await ChatArchive.load(conn, chat_id, user_id)
            if archive is None:
                raise APIException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    reason=f"Chat {chat_id} not found",
                    error_code=ErrorCode.not_found,
                )
            # Files before the commit: after a failure the chat is still listed and can be deleted again
            for file_path in archive.file_paths:
                await s3_delete_object(s3=s3, client=session, bucket=bucket, key=file_path)
            await archive.delete(conn)
    except ChatBusyError as e:
        raise APIException(
            status_code=status.HTTP_409_CONFLICT, reason=str(e), error_code=ErrorCode.invalid_action
        ) from e
    logs.info(f"Deleted chat {chat_id} of user {user_id}")
    return Status(status="ok", message=f"Deleted chat {chat_id}")


@internal.patch("/questions/{question_id}", tags=[CHAT_TAG])
async def _update_question(question_id: int, feedback: str, conn=Depends(get_conn)) -> Status:
    """Update a question with feedback."""
    await QuestionDB.update_feedback(conn, question_id, feedback)
    return Status(status="ok", message=f"Updated question {question_id} with feedback '{feedback}'.")


@internal.get("/models", tags=[CHAT_TAG])
async def _get_models() -> list[AIModel]:
    """Get a list of available AI models."""
    return MODELS


app.include_router(internal)
app.include_router(slack_router)
app.include_router(v1_router)
app.include_router(mcp_router)
app.include_router(mini_app_router)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError):
    # Strip raw input from 422 details so secrets (e.g. api_keys) are never echoed back or logged.
    sanitized = [{k: v for k, v in err.items() if k != "input"} for err in exc.errors()]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(sanitized)},
    )


@app.exception_handler(APIException)
async def api_exception_handler(_: Request, exc: APIException):
    content: dict[str, object] = {
        "error_code": exc.error_code,
        "reason": exc.reason,
    }
    if exc.payload:
        content["payload"] = exc.payload

    return JSONResponse(status_code=exc.status_code, headers=exc.headers, content=content)


@app.exception_handler(status.HTTP_500_INTERNAL_SERVER_ERROR)
async def exception_500_handler(request: Request, exc):
    return JSONResponse(
        content={"message": "Internal server error"},
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )
