"""Pydantic schemas for persistent user-specific cart operations."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.catalog import RestaurantSummary
from app.schemas.guardrails import (
    GuardrailDecision,
    GuardrailViolation,
    TemporaryConstraints,
)


class CartItemResponse(BaseModel):
    """Cart line item priced exclusively from trusted database Dish records."""

    id: UUID
    dish_id: str
    restaurant_id: str
    dish_name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    unit_price: int
    quantity: int
    line_total: int
    prep_minutes: int
    eta_minutes: int | None = None
    is_available: bool


class CartResponse(BaseModel):
    """Full persistent cart snapshot returned by view and mutation endpoints."""

    id: UUID
    user_id: UUID
    version: int
    restaurant: RestaurantSummary | None = None
    items: list[CartItemResponse] = Field(default_factory=list)
    item_count: int = 0
    subtotal: int = 0
    delivery_fee: int = 0
    total_amount: int = 0
    estimated_eta_minutes: int | None = None
    requires_high_value_approval: bool = False
    requires_default_budget_approval: bool = False
    invalidated_confirmations_count: int = 0
    warnings: list[GuardrailViolation] = Field(default_factory=list)


class CartAddRequest(BaseModel):
    """Request to add a dish (or increment existing quantity) in the caller's cart."""

    model_config = ConfigDict(extra="forbid")

    dish_id: str = Field(min_length=1, max_length=16)
    quantity: int = 1
    confirm_switch_restaurant: bool = False
    expected_version: int | None = Field(default=None, ge=1)
    constraints: TemporaryConstraints | None = None


class CartUpdateRequest(BaseModel):
    """Request to set the quantity of an existing cart line item."""

    model_config = ConfigDict(extra="forbid")

    quantity: int
    expected_version: int | None = Field(default=None, ge=1)
    constraints: TemporaryConstraints | None = None


class CartReplaceRequest(BaseModel):
    """Request to replace/substitute an existing cart dish with another dish."""

    model_config = ConfigDict(extra="forbid")

    old_dish_id: str = Field(min_length=1, max_length=16)
    new_dish_id: str = Field(min_length=1, max_length=16)
    quantity: int = 1
    confirm_switch_restaurant: bool = False
    expected_version: int | None = Field(default=None, ge=1)
    constraints: TemporaryConstraints | None = None


class CartErrorPayload(BaseModel):
    """Structured error body returned when a cart mutation is rejected."""

    detail: str
    code: str
    requires_restaurant_switch_approval: bool = False
    decision: GuardrailDecision | None = None
