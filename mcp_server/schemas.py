"""Typed Pydantic error and output schemas for Twiggy Genie MCP tools."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class MCPStructuredError(BaseModel):
    """Consistent structured error envelope serialized inside MCP ToolError."""

    ok: bool = False
    code: str
    message: str
    status_code: int
    requires_restaurant_switch_approval: bool = False
    requires_high_value_approval: bool = False
    requires_default_budget_approval: bool = False
    decision: dict[str, Any] | None = None


class MCPConstraintsInput(BaseModel):
    """Optional temporary per-request constraints (can only tighten user safety rules)."""

    model_config = ConfigDict(extra="forbid")

    diet_override: str | None = Field(
        default=None,
        description="Optional tighter diet: veg, jain, eggetarian, or nonveg (cannot weaken).",
    )
    extra_excluded_allergens: list[str] = Field(
        default_factory=list,
        description="Additional allergens to exclude on top of the user profile list.",
    )
    max_budget: int | None = Field(
        default=None,
        gt=0,
        description="Strict hard maximum total budget in INR for this request.",
    )
    max_item_price: int | None = Field(
        default=None,
        gt=0,
        description="Maximum price per dish in INR.",
    )
    min_spice: int | None = Field(default=None, ge=0, le=5)
    max_spice: int | None = Field(default=None, ge=0, le=5)
    max_eta_minutes: int | None = Field(default=None, gt=0)
    require_jain: bool = False
