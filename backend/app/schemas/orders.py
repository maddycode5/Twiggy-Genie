"""Pydantic schemas for order preview, confirmation, and atomic order placement."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.catalog import RestaurantSummary
from app.schemas.guardrails import (
    GuardrailDecision,
    GuardrailViolation,
    TemporaryConstraints,
)


class OrderPreviewItem(BaseModel):
    """Itemised dish entry in an order preview snapshot."""

    dish_id: str
    dish_name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    allergens: list[str]
    unit_price: int
    quantity: int
    line_total: int
    prep_minutes: int
    eta_minutes: int | None = None


class PreviewOrderRequest(BaseModel):
    """Request payload for preview_order (zero client-supplied totals allowed)."""

    model_config = ConfigDict(extra="forbid")

    constraints: TemporaryConstraints | None = None


class OrderPreviewResponse(BaseModel):
    """Result of preview_order bound to user, cart version, total, and profile snapshot."""

    confirmation_id: str
    restaurant: RestaurantSummary
    items: list[OrderPreviewItem]
    item_count: int
    subtotal: int
    delivery_fee: int
    total_amount: int
    estimated_eta_minutes: int
    cart_version: int
    expires_at: datetime
    requires_high_value_approval: bool
    requires_default_budget_approval: bool
    requires_additional_confirmation: bool
    confirmations_required: list[GuardrailViolation] = Field(default_factory=list)


class PlaceOrderRequest(BaseModel):
    """Request payload for place_order requiring a valid confirmation_id."""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: str = Field(min_length=1, max_length=64)
    high_value_approved: bool = False
    default_budget_approved: bool = False


class OrderItemSnapshotResponse(BaseModel):
    """Immutable dish snapshot saved on a placed order."""

    dish_id: str
    dish_name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    allergens_snapshot: list[str]
    unit_price: int
    quantity: int
    line_total: int


class OrderEventResponse(BaseModel):
    """Lifecycle event entry belonging to an order."""

    from_status: str | None
    to_status: str
    message: str
    occurred_at: datetime


class OrderResponse(BaseModel):
    """Placed order summary with immutable item snapshots and lifecycle events."""

    id: UUID
    order_number: str
    user_id: UUID
    restaurant: RestaurantSummary
    status: str
    subtotal: int
    delivery_fee: int
    total_amount: int
    estimated_eta_minutes: int
    delivery_address: str | None
    delivery_city: str
    placed_at: datetime
    accepted_at: datetime | None = None
    preparing_at: datetime | None = None
    out_for_delivery_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    items: list[OrderItemSnapshotResponse]
    events: list[OrderEventResponse]


class OrderTrackingResponse(OrderResponse):
    """Live order tracking payload produced by the persistent simulator."""

    remaining_eta_minutes: int
    cancellable: bool
    is_terminal: bool
    next_status: str | None = None
    next_status_at: datetime | None = None
    step_seconds: int
    cancellation_policy: str


class OrderHistoryResponse(BaseModel):
    """Paginated list of orders owned by the authenticated user."""

    total: int
    limit: int
    offset: int
    orders: list[OrderTrackingResponse]


class CancelOrderRequest(BaseModel):
    """Request payload for cancelling an eligible order."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=255)


class OrderErrorPayload(BaseModel):
    """Structured error body returned when preview_order or place_order is rejected."""

    detail: str
    code: str
    requires_high_value_approval: bool = False
    requires_default_budget_approval: bool = False
    decision: GuardrailDecision | None = None
