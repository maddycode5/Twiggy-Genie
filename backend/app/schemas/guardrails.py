"""Typed Pydantic schemas for the central Twiggy Genie guardrail engine."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.auth import DietType

GuardrailCode = Literal[
    "INVALID_QUANTITY",
    "RESTAURANT_CLOSED",
    "DISH_UNAVAILABLE",
    "DIET_VIOLATION",
    "JAIN_REQUIRED",
    "ALLERGEN_CONFLICT",
    "TEMP_CONSTRAINT_SPICE",
    "TEMP_CONSTRAINT_ITEM_PRICE",
    "TEMP_CONSTRAINT_ETA",
    "TEMP_CONSTRAINT_BUDGET",
    "DEFAULT_BUDGET_EXCEEDED",
    "HIGH_VALUE_ORDER_CONFIRMATION_REQUIRED",
    "RESTAURANT_MISMATCH",
    "EMPTY_CART",
]

GuardrailSeverity = Literal["block", "require_confirmation"]


class TemporaryConstraints(BaseModel):
    """Per-request constraints that may only tighten (never weaken) profile safety rules."""

    model_config = ConfigDict(extra="forbid")

    diet_override: DietType | None = None
    extra_excluded_allergens: list[str] = Field(default_factory=list)
    max_budget: int | None = Field(default=None, gt=0)
    max_item_price: int | None = Field(default=None, gt=0)
    min_spice: int | None = Field(default=None, ge=0, le=5)
    max_spice: int | None = Field(default=None, ge=0, le=5)
    max_eta_minutes: int | None = Field(default=None, gt=0)
    require_jain: bool = False

    @model_validator(mode="after")
    def _validate_spice_range(self) -> "TemporaryConstraints":
        if (
            self.min_spice is not None
            and self.max_spice is not None
            and self.min_spice > self.max_spice
        ):
            raise ValueError("min_spice cannot be greater than max_spice.")
        return self


class GuardrailViolation(BaseModel):
    """Structured rejection or confirmation requirement emitted by the guardrail engine."""

    code: GuardrailCode
    severity: GuardrailSeverity
    message: str
    dish_id: str | None = None
    restaurant_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class SafeAlternative(BaseModel):
    """Verified safe replacement dish (never includes untrusted raw description)."""

    dish_id: str
    restaurant_id: str
    restaurant_name: str
    name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    eta_minutes: int | None = None
    rating: float
    same_restaurant: bool


class GuardrailDecision(BaseModel):
    """Outcome of validating a dish addition or full cart/order against trusted DB rows."""

    allowed: bool
    requires_additional_confirmation: bool
    requires_high_value_approval: bool
    requires_default_budget_approval: bool
    effective_diet: DietType
    effective_excluded_allergens: list[str]
    computed_total: int | None = None
    violations: list[GuardrailViolation] = Field(default_factory=list)
    confirmations_required: list[GuardrailViolation] = Field(default_factory=list)
    safe_alternatives: list[SafeAlternative] = Field(default_factory=list)


class GuardrailCheckRequest(BaseModel):
    """REST payload to pre-check adding a dish using trusted DB state only.

    extra='forbid' prevents callers from spoofing price, veg_type, allergens, or user_id.
    """

    model_config = ConfigDict(extra="forbid")

    dish_id: str = Field(min_length=1, max_length=16)
    quantity: int = Field(default=1)
    constraints: TemporaryConstraints | None = None
