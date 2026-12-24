"""Pydantic schemas for the authenticated SSE streaming chat endpoint."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ChatStreamRequest(BaseModel):
    """Request body for POST /api/chat/stream."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=2000)
    conversation_id: UUID | None = None
    explicit_order_confirmation: bool = False
    stream_id: str | None = Field(default=None, min_length=4, max_length=64)


class ChatCancelResponse(BaseModel):
    """Response returned when cancelling an active chat stream."""

    stream_id: str
    cancelled: bool
    status: str
