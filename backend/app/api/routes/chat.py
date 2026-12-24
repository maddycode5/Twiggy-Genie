"""Authenticated FastAPI SSE streaming chat backend connected to the LangGraph agent.

Emits structured events with sequential IDs for reconnection:
    meta, tool_start, tool_result, recommendations, cart_updated, order_preview,
    confirmation_required, order_status, assistant_text, error, cancelled, done

Never emits private model reasoning, secrets, API keys, or bearer tokens.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.auth.dependencies import bearer_scheme, get_current_identity
from app.auth.ownership import get_owned_or_403
from app.auth.security import AuthenticatedIdentity
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.agent import Conversation
from app.schemas.chat import ChatCancelResponse, ChatStreamRequest

router = APIRouter(prefix="/api/chat", tags=["chat"])

_REDACTED_KEYS = frozenset(
    {
        "authorization",
        "bearer",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "gemini_api_key",
        "groq_api_key",
        "secret",
        "password",
        "reasoning",
        "thought",
        "thinking",
        "chain_of_thought",
    }
)


@dataclass
class ChatRuntimeConfig:
    """Injectable runtime wiring connecting /api/chat/stream to the LangGraph agent."""

    api_base_url: str | None = None
    mcp_server_url: str | None = None
    llm_client_factory: Callable[[], Any] | None = None
    http_transport: httpx.AsyncBaseTransport | None = None


def get_chat_runtime_config() -> ChatRuntimeConfig:
    """Default production chat runtime configuration (overridable in tests)."""
    return ChatRuntimeConfig()


def sanitize_sse_payload(data: Any, *, secrets_to_redact: tuple[str, ...] = ()) -> Any:
    """Recursively remove secret/reasoning keys and scrub raw token strings."""
    if isinstance(data, dict):
        return {
            key: sanitize_sse_payload(val, secrets_to_redact=secrets_to_redact)
            for key, val in data.items()
            if key.lower() not in _REDACTED_KEYS
        }
    if isinstance(data, list):
        return [sanitize_sse_payload(item, secrets_to_redact=secrets_to_redact) for item in data]
    if isinstance(data, str):
        text = data
        for secret in secrets_to_redact:
            if secret and secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text
    return data


def _format_sse(seq: int, event_name: str, payload: dict[str, Any]) -> str:
    body = json.dumps(payload, default=str)
    return f"id: {seq}\nevent: {event_name}\ndata: {body}\n\n"


def _chunk_text(text: str, chunk_size: int = 36) -> list[str]:
    if not text:
        return []
    words = text.split(" ")
    chunks: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > chunk_size:
            chunks.append(current + " ")
            current = word
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


@dataclass
class StreamSession:
    """Owner-bound buffered SSE stream enabling reconnection and cancellation."""

    stream_id: str
    user_id: UUID
    conversation_id: str
    events: list[tuple[int, str]] = field(default_factory=list)
    done: bool = False
    cancelled: bool = False
    notify: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    max_buffer: int = 500

    def push(
        self,
        event_name: str,
        payload: dict[str, Any],
        *,
        secrets_to_redact: tuple[str, ...] = (),
    ) -> int:
        seq = (self.events[-1][0] + 1) if self.events else 1
        clean = sanitize_sse_payload(payload, secrets_to_redact=secrets_to_redact)
        frame = _format_sse(seq, event_name, clean)
        self.events.append((seq, frame))
        if len(self.events) > self.max_buffer:
            self.events = self.events[-self.max_buffer :]
        self.notify.set()
        return seq

    def finish(self) -> None:
        self.done = True
        self.notify.set()


class StreamSessionRegistry:
    """Lightweight owner-scoped registry of recent/active SSE chat streams."""

    def __init__(self, max_sessions: int = 200) -> None:
        self._sessions: dict[str, StreamSession] = {}
        self._max_sessions = max_sessions

    def create(self, *, stream_id: str, user_id: UUID, conversation_id: str) -> StreamSession:
        if len(self._sessions) >= self._max_sessions:
            # Drop oldest finished stream first.
            for sid, sess in list(self._sessions.items()):
                if sess.done:
                    self._sessions.pop(sid, None)
                    break
        session = StreamSession(
            stream_id=stream_id,
            user_id=user_id,
            conversation_id=conversation_id,
        )
        self._sessions[stream_id] = session
        return session

    def get_owned(self, stream_id: str, user_id: UUID) -> StreamSession:
        session = self._sessions.get(stream_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Chat stream not found or expired.",
            )
        if session.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to access this chat stream.",
            )
        return session


_stream_registry = StreamSessionRegistry()


def get_stream_registry() -> StreamSessionRegistry:
    return _stream_registry


async def _tail_stream(
    session: StreamSession,
    request: Request,
    *,
    after_seq: int = 0,
    cancel_on_disconnect: bool = False,
) -> AsyncIterator[str]:
    cursor = after_seq
    while True:
        # Flush all buffered events newer than cursor.
        pending = [(seq, frame) for seq, frame in session.events if seq > cursor]
        for seq, frame in pending:
            cursor = seq
            yield frame

        if session.done and not any(seq > cursor for seq, _ in session.events):
            break

        if await request.is_disconnected():
            if cancel_on_disconnect and not session.done and session.task is not None:
                session.cancelled = True
                session.task.cancel()
            break

        session.notify.clear()
        # Re-check after clearing to avoid missed wakeups.
        if session.done or any(seq > cursor for seq, _ in session.events):
            continue
        try:
            await asyncio.wait_for(session.notify.wait(), timeout=1.0)
        except TimeoutError:
            yield ": heartbeat\n\n"


@router.post("/stream", response_model=None)
async def stream_chat(
    payload: ChatStreamRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),  # noqa: B008
    identity: AuthenticatedIdentity = Depends(get_current_identity),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    runtime: ChatRuntimeConfig = Depends(get_chat_runtime_config),  # noqa: B008
    registry: StreamSessionRegistry = Depends(get_stream_registry),  # noqa: B008
) -> StreamingResponse:
    """Stream structured SSE events for one LangGraph turn connected to remote /mcp."""
    from agent.config import GenieAgentConfig
    from agent.runner import run_genie_turn

    raw_token = credentials.credentials if credentials is not None else ""
    if payload.conversation_id is not None:
        conv = get_owned_or_403(
            db,
            Conversation,
            payload.conversation_id,
            identity.user.id,
            resource_name="conversation",
        )
        conversation_id = str(conv.id)
    else:
        title = payload.message.strip()[:80] or "New conversation"
        conv = Conversation(user_id=identity.user.id, title=title, state_json={})
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conversation_id = str(conv.id)

    # Release DB connection explicitly before awaiting streaming LLM / MCP work.
    db.close()

    stream_id = payload.stream_id or f"strm_{uuid4().hex[:16]}"
    session = registry.create(
        stream_id=stream_id,
        user_id=identity.user.id,
        conversation_id=conversation_id,
    )
    secrets_tuple = tuple(
        s
        for s in (raw_token, settings.gemini_api_key, settings.groq_api_key)
        if s
    )

    agent_cfg = GenieAgentConfig(
        provider="groq" if settings.llm_provider.strip().lower() == "groq" else "gemini",
        gemini_api_key=settings.gemini_api_key,
        gemini_model=settings.gemini_model,
        groq_api_key=settings.groq_api_key,
        groq_model=settings.groq_model,
        api_base_url=(runtime.api_base_url or settings.effective_api_base_url).rstrip("/"),
        mcp_server_url=runtime.mcp_server_url or settings.effective_mcp_server_url,
        max_tool_steps=settings.agent_max_tool_steps,
        max_llm_retries=settings.llm_max_retries,
        high_value_threshold_inr=settings.high_value_order_threshold_inr,
        gemini_max_rpm=settings.gemini_max_rpm,
        gemini_max_tpm=settings.gemini_max_tpm,
        gemini_min_request_interval=settings.gemini_min_request_interval,
        fallback_enabled=settings.llm_fallback_enabled,
        fallback_provider=(
            "gemini"
            if settings.llm_fallback_provider.strip().lower() == "gemini"
            else "groq"
        ),
        fallback_cooldown_seconds=settings.llm_fallback_cooldown_seconds,
        eval_allow_fallback=settings.eval_allow_fallback,
    )

    async def _on_agent_event(event_name: str, data: dict[str, Any]) -> None:
        if session.cancelled:
            raise asyncio.CancelledError("Chat stream cancelled by user.")
        session.push(event_name, data, secrets_to_redact=secrets_tuple)

    async def _runner() -> None:
        session.push(
            "meta",
            {
                "stream_id": stream_id,
                "conversation_id": conversation_id,
                "reconnected": False,
            },
            secrets_to_redact=secrets_tuple,
        )
        try:
            llm_client = runtime.llm_client_factory() if runtime.llm_client_factory else None
            result = await run_genie_turn(
                payload.message,
                bearer_token=raw_token,
                conversation_id=conversation_id,
                config=agent_cfg,
                llm_client=llm_client,
                explicit_order_confirmation=payload.explicit_order_confirmation,
                http_transport=runtime.http_transport,
                on_event=_on_agent_event,
            )
            if session.cancelled:
                session.push(
                    "cancelled",
                    {
                        "stream_id": stream_id,
                        "conversation_id": conversation_id,
                        "message": "Generation cancelled.",
                    },
                    secrets_to_redact=secrets_tuple,
                )
                return

            for chunk in _chunk_text(result.reply):
                if session.cancelled:
                    raise asyncio.CancelledError()
                session.push(
                    "assistant_text",
                    {"delta": chunk, "done": False},
                    secrets_to_redact=secrets_tuple,
                )
                await asyncio.sleep(0)

            session.push(
                "assistant_text",
                {"delta": "", "text": result.reply, "done": True},
                secrets_to_redact=secrets_tuple,
            )
            session.push(
                "done",
                {
                    "stream_id": stream_id,
                    "conversation_id": conversation_id,
                    "confirmation_status": result.confirmation_status,
                    "display_mode": result.display_mode,
                    "pending_action": (
                        result.pending_action.model_dump(mode="json")
                        if result.pending_action is not None
                        else None
                    ),
                    "tool_steps": result.tool_steps,
                    "needs_confirmation": result.needs_confirmation,
                    "needs_high_value_approval": result.needs_high_value_approval,
                    "needs_clarification": result.needs_clarification,
                    "loop_limit_reached": result.loop_limit_reached,
                },
                secrets_to_redact=secrets_tuple,
            )
        except asyncio.CancelledError:
            session.cancelled = True
            session.push(
                "cancelled",
                {
                    "stream_id": stream_id,
                    "conversation_id": conversation_id,
                    "message": "Generation cancelled.",
                },
                secrets_to_redact=secrets_tuple,
            )
        except Exception as exc:
            session.push(
                "error",
                {
                    "code": "CHAT_EXECUTION_ERROR",
                    "message": f"Unable to complete request ({type(exc).__name__}).",
                },
                secrets_to_redact=secrets_tuple,
            )
        finally:
            session.finish()

    session.task = asyncio.create_task(_runner())

    return StreamingResponse(
        _tail_stream(session, request, after_seq=0, cancel_on_disconnect=False),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Stream-Id": stream_id,
            "X-Conversation-Id": conversation_id,
        },
    )


@router.get("/streams/{stream_id}/events", response_model=None)
async def reconnect_chat_stream(
    stream_id: str,
    request: Request,
    last_event_id_header: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    last_event_id_query: Annotated[int | None, Query(alias="last_event_id", ge=0)] = None,
    identity: AuthenticatedIdentity = Depends(get_current_identity),  # noqa: B008
    registry: StreamSessionRegistry = Depends(get_stream_registry),  # noqa: B008
) -> StreamingResponse:
    """Replay missed SSE events after Last-Event-ID and tail the owned stream live."""
    session = registry.get_owned(stream_id, identity.user.id)
    after_seq = 0
    if last_event_id_query is not None:
        after_seq = last_event_id_query
    elif last_event_id_header and last_event_id_header.isdigit():
        after_seq = int(last_event_id_header)

    return StreamingResponse(
        _tail_stream(session, request, after_seq=after_seq, cancel_on_disconnect=False),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Stream-Id": stream_id,
            "X-Conversation-Id": session.conversation_id,
        },
    )


@router.post("/streams/{stream_id}/cancel", response_model=ChatCancelResponse)
async def cancel_chat_stream(
    stream_id: str,
    identity: AuthenticatedIdentity = Depends(get_current_identity),  # noqa: B008
    registry: StreamSessionRegistry = Depends(get_stream_registry),  # noqa: B008
) -> ChatCancelResponse:
    """Cancel an active owned chat stream cleanly."""
    session = registry.get_owned(stream_id, identity.user.id)
    if session.done:
        return ChatCancelResponse(stream_id=stream_id, cancelled=False, status="already_finished")
    session.cancelled = True
    if session.task is not None and not session.task.done():
        session.task.cancel()
    return ChatCancelResponse(stream_id=stream_id, cancelled=True, status="cancelling")
