"""Pydantic schemas for persistent multi-turn conversations and messages."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.auth.security import ensure_utc

MessageRole = Literal["user", "assistant", "system", "tool"]


class ConversationCreateRequest(BaseModel):
    """Create a new conversation owned by the authenticated user."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="New conversation", min_length=1, max_length=200)
    state_json: dict[str, Any] = Field(default_factory=dict)


class ConversationStateUpdateRequest(BaseModel):
    """Replace the persisted LangGraph conversation state snapshot."""

    model_config = ConfigDict(extra="forbid")

    state_json: dict[str, Any]
    title: str | None = Field(default=None, min_length=1, max_length=200)


class MessageCreateRequest(BaseModel):
    """Append an ordered message to an owned conversation."""

    model_config = ConfigDict(extra="forbid")

    role: MessageRole
    content: str = Field(min_length=1)
    tool_calls_json: list[dict[str, Any]] | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)


class MessageResponse(BaseModel):
    """Persisted message record."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    conversation_id: UUID
    role: MessageRole
    content: str
    tool_calls_json: list[dict[str, Any]] | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    sequence_number: int
    created_at: datetime

    @field_validator("created_at", mode="after")
    @classmethod
    def _ensure_created_at_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ConversationSummaryResponse(BaseModel):
    """Conversation header summary for sidebar listings."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    title: str
    state_json: dict[str, Any] = Field(default_factory=dict)
    is_archived: bool
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _ensure_timestamps_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class ConversationDetailResponse(ConversationSummaryResponse):
    """Conversation state together with its ordered message history."""

    messages: list[MessageResponse] = Field(default_factory=list)
