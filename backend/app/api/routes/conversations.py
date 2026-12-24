"""Authenticated REST routes for persistent per-user conversations and messages."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.ownership import get_owned_or_403, scope_query_to_user
from app.db.session import get_db
from app.models.agent import Conversation, Message
from app.models.user import User
from app.schemas.conversations import (
    ConversationCreateRequest,
    ConversationDetailResponse,
    ConversationStateUpdateRequest,
    ConversationSummaryResponse,
    MessageCreateRequest,
    MessageResponse,
)

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


@router.post("", response_model=ConversationSummaryResponse, status_code=status.HTTP_201_CREATED)
def create_conversation(
    payload: ConversationCreateRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ConversationSummaryResponse:
    """Create a new persistent conversation owned by the authenticated user."""
    body = payload or ConversationCreateRequest()
    conv = Conversation(
        user_id=current_user.id,
        title=body.title.strip(),
        state_json=dict(body.state_json),
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return ConversationSummaryResponse.model_validate(conv)


@router.get("", response_model=list[ConversationSummaryResponse])
def list_conversations(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> list[ConversationSummaryResponse]:
    """List the authenticated user's conversations newest-first."""
    stmt = scope_query_to_user(select(Conversation), Conversation, current_user.id).order_by(
        Conversation.updated_at.desc(),
        Conversation.id.desc(),
    )
    rows = db.scalars(stmt).all()
    return [ConversationSummaryResponse.model_validate(row) for row in rows]


@router.get("/{conversation_id}", response_model=ConversationDetailResponse)
def get_conversation(
    conversation_id: UUID,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ConversationDetailResponse:
    """Load an owned conversation together with its state and ordered message history."""
    conv = get_owned_or_403(
        db,
        Conversation,
        conversation_id,
        current_user.id,
        resource_name="conversation",
    )
    messages = db.scalars(
        select(Message)
        .where(Message.conversation_id == conv.id)
        .order_by(Message.sequence_number.asc())
    ).all()
    return ConversationDetailResponse(
        **ConversationSummaryResponse.model_validate(conv).model_dump(),
        messages=[MessageResponse.model_validate(m) for m in messages],
    )


@router.put("/{conversation_id}/state", response_model=ConversationSummaryResponse)
def update_conversation_state(
    conversation_id: UUID,
    payload: ConversationStateUpdateRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ConversationSummaryResponse:
    """Persist updated LangGraph state_json for an owned conversation."""
    conv = get_owned_or_403(
        db,
        Conversation,
        conversation_id,
        current_user.id,
        resource_name="conversation",
    )
    conv.state_json = dict(payload.state_json)
    if payload.title is not None:
        conv.title = payload.title.strip()
    db.commit()
    db.refresh(conv)
    return ConversationSummaryResponse.model_validate(conv)


@router.post(
    "/{conversation_id}/messages",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
)
def append_conversation_message(
    conversation_id: UUID,
    payload: MessageCreateRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> MessageResponse:
    """Append an ordered message to an owned conversation."""
    conv = get_owned_or_403(
        db,
        Conversation,
        conversation_id,
        current_user.id,
        resource_name="conversation",
    )
    max_seq = (
        db.scalar(
            select(func.max(Message.sequence_number)).where(Message.conversation_id == conv.id)
        )
        or 0
    )
    msg = Message(
        conversation_id=conv.id,
        role=payload.role,
        content=payload.content,
        tool_calls_json=payload.tool_calls_json,
        metadata_json=dict(payload.metadata_json),
        sequence_number=int(max_seq) + 1,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return MessageResponse.model_validate(msg)


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation(
    conversation_id: UUID,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> None:
    """Delete an owned conversation and its messages."""
    conv = get_owned_or_403(
        db,
        Conversation,
        conversation_id,
        current_user.id,
        resource_name="conversation",
    )
    if conv is None:  # pragma: no cover - defensive
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")
    db.delete(conv)
    db.commit()
