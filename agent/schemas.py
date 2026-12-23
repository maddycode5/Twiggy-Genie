"""Typed Pydantic schemas for the LangGraph agent (no SQLAlchemy / DB imports)."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]

IntentType = Literal[
    "order",
    "recommend",
    "browse_menu",
    "cart_edit",
    "track_order",
    "cancel_order",
    "clarify",
    "chitchat",
]

GranularIntentType = Literal[
    "SEARCH",
    "ADD_TO_CART",
    "UPDATE_QUANTITY",
    "REMOVE_ITEM",
    "REPLACE_ITEM",
    "REPLACE_CART",
    "VIEW_CART",
    "CLEAR_CART",
    "PREVIEW_ORDER",
    "CONFIRM_ORDER",
    "CANCEL_ORDER",
    "TRACK_ORDER",
    "CLARIFY",
    "CHITCHAT",
]

DisplayMode = Literal[
    "SEARCH",
    "RECOMMENDATION",
    "ADD_TO_CART",
    "UPDATE_QUANTITY",
    "VIEW_CART",
    "PREVIEW_ORDER",
    "TRACK_ORDER",
    "GUARDRAIL_VIOLATION",
    "NONE",
]

SortOption = Literal["recommended", "price_asc", "price_desc", "eta_asc", "rating_desc"]


class UserProfileView(BaseModel):
    """Profile payload loaded strictly over HTTP GET /api/profile."""

    model_config = ConfigDict(extra="ignore")

    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    address_line: str | None = None
    lat: float | None = None
    lng: float | None = None
    default_budget: int | None = None


class UserPreferenceSummary(BaseModel):
    """Soft learned preferences loaded strictly over HTTP GET /api/profile/preferences."""

    model_config = ConfigDict(extra="ignore")

    favorite_cuisines: list[str] = Field(default_factory=list)
    avg_spice: float | None = None
    avg_order_total: float | None = None
    total_orders: int = 0


class ExtractedIntent(BaseModel):
    """Structured intent and constraints extracted from the user request."""

    primary_intent: IntentType = "recommend"
    action_intent: GranularIntentType | None = None
    city: str | None = None
    cuisine: str | None = None
    dish_name: str | None = None
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    dish_id: str | None = None
    quantity: int | None = Field(default=None, ge=1)
    order_id: str | None = None
    cancellation_reason: str | None = None
    diet_preference: DietType | None = None
    excluded_allergens: list[str] = Field(default_factory=list)
    max_budget: int | None = Field(default=None, gt=0)
    max_item_price: int | None = Field(default=None, gt=0)
    min_spice: int | None = Field(default=None, ge=0, le=5)
    max_spice: int | None = Field(default=None, ge=0, le=5)
    max_eta_minutes: int | None = Field(default=None, gt=0)
    require_jain: bool = False
    meal_slot: str | None = None
    sort_by: SortOption | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)
    is_ambiguous: bool = False
    ambiguity_reason: str | None = None
    clarifying_question: str | None = None


class MergedConstraints(BaseModel):
    """Merged profile + request constraints (strictest-wins diet, unioned allergens)."""

    effective_diet: DietType
    effective_excluded_allergens: list[str] = Field(default_factory=list)
    city: str
    default_budget: int | None = None
    max_budget: int | None = None
    max_item_price: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    max_eta_minutes: int | None = None
    require_jain: bool = False
    meal_slot: str | None = None


class LLMToolSpec(BaseModel):
    """Provider-neutral tool declaration converted from MCP Tool metadata."""

    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)


class LLMToolCall(BaseModel):
    """Normalised tool call emitted by Gemini or Groq."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    thought_signature: str | None = None


class LLMMessage(BaseModel):
    """Provider-neutral conversation message for tool-calling loops."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None


class TokenUsage(BaseModel):
    """Token consumption reported by the LLM provider (zero if unavailable)."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


class LLMResponse(BaseModel):
    """Normalised completion returned by Gemini or Groq."""

    text: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    provider: str = ""
    model: str = ""
    fallback_used: bool = False


class ToolCallTrace(BaseModel):
    """Sanitised execution trace for one MCP tool invocation."""

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: Literal["ok", "rejected", "blocked", "error"]
    error_code: str | None = None
    latency_ms: int = 0
    summary: str = ""


class ValidationIssue(BaseModel):
    """Structured issue recorded during post-tool validation."""

    tool_name: str
    code: str
    message: str
    safe_alternatives: list[dict[str, Any]] = Field(default_factory=list)


class AgentTurnResult(BaseModel):
    """Structured result returned after executing one LangGraph turn."""

    reply: str
    conversation_id: str | None = None
    conversation_memory: "ConversationMemory | None" = None
    confirmation_status: "ConfirmationStatus" = "none"
    pending_action: "PendingAction | None" = None
    intent: ExtractedIntent | None = None
    merged_constraints: MergedConstraints | None = None
    tool_traces: list[ToolCallTrace] = Field(default_factory=list)
    validation_issues: list[ValidationIssue] = Field(default_factory=list)
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    display_mode: DisplayMode = "NONE"
    display_dishes: list[dict[str, Any]] = Field(default_factory=list)
    cart: dict[str, Any] | None = None
    order_preview: dict[str, Any] | None = None
    order: dict[str, Any] | None = None
    needs_confirmation: bool = False
    needs_high_value_approval: bool = False
    needs_clarification: bool = False
    loop_limit_reached: bool = False
    tool_steps: int = 0
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    provider: str = ""
    model: str = ""


ConfirmationStatus = Literal[
    "none",
    "awaiting_confirmation",
    "awaiting_high_value_approval",
    "awaiting_restaurant_switch",
    "confirmed",
    "cancelled",
    "invalidated",
]


class PendingAction(BaseModel):
    """Pending action awaiting explicit human approval or clarification."""

    action_type: Literal[
        "confirm_order",
        "confirm_high_value",
        "confirm_default_budget",
        "confirm_switch_restaurant",
        "clarify",
    ]
    confirmation_id: str | None = None
    cart_version: int | None = None
    expected_total: int | None = None
    requires_high_value_approval: bool = False
    requires_default_budget_approval: bool = False
    dish_id: str | None = None
    dish_name: str | None = None
    quantity: int | None = None
    old_dish_id: str | None = None
    active_restaurant_id: str | None = None
    active_restaurant_name: str | None = None
    new_restaurant_id: str | None = None
    new_restaurant_name: str | None = None
    old_cart_summary: str | None = None
    expires_at: str | None = None
    used: bool = False
    question: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ConversationMemory(BaseModel):
    """Persistent per-conversation LangGraph memory stored in conversations.state_json."""

    last_selected_dish_id: str | None = None
    last_selected_dish_name: str | None = None
    last_selected_quantity: int | None = None
    last_restaurant_id: str | None = None
    last_recommended_dishes: list[dict[str, Any]] = Field(default_factory=list)
    last_search_constraints: dict[str, Any] = Field(default_factory=dict)
    active_constraints: MergedConstraints | None = None
    pending_action: PendingAction | None = None
    confirmation_status: ConfirmationStatus = "none"
    order_approved: bool = False
    high_value_approved: bool = False
    default_budget_approved: bool = False
    last_confirmation_id: str | None = None
    last_cart_version: int | None = None
    last_order_summary: dict[str, Any] | None = None
    invalidation_reason: str | None = None


AgentTurnResult.model_rebuild()
