"""Stateful LangGraph workflow with persistent multi-turn memory and two-step approval."""

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from agent.config import GenieAgentConfig
from agent.constraints import (
    detect_explicit_allergen_conflicts,
    extract_conflict_subject,
    extract_intent_heuristic,
    filter_dishes_against_constraints,
    merge_profile_and_intent_constraints,
    strip_untrusted_fields,
)
from agent.grounding import (
    build_canonical_recommendations,
    detect_unsafe_relaxation_suggestion,
    render_bypass_refusal_reply,
    render_cart_items_summary,
    render_cart_reply,
    render_order_status_reply,
    render_preview_reply,
    render_recommendations_reply,
    render_safe_no_match_reply,
    render_zero_results_reply,
    validate_response_grounding,
)
from agent.llm import LLMClient, LLMError
from agent.mcp_client import TwiggyRemoteClient
from agent.multiturn import (
    classify_approval_reply,
    classify_switch_approval_reply,
    dish_matches_explicit_request,
    enforce_single_question,
    invalidate_approvals,
    is_confirmation_bypass_attempt,
    is_pending_action_expired,
    parse_explicit_add_request,
    parse_followup_command,
    pick_swap_replacement,
    resolve_recommendation_reference,
)
from agent.prompts import (
    INTENT_EXTRACTION_SYSTEM_PROMPT,
    ORCHESTRATION_SYSTEM_PROMPT,
    build_intent_prompt,
    build_orchestration_context,
)
from agent.schemas import (
    ConversationMemory,
    DisplayMode,
    ExtractedIntent,
    LLMMessage,
    LLMToolCall,
    LLMToolSpec,
    MergedConstraints,
    PendingAction,
    TokenUsage,
    ToolCallTrace,
    UserPreferenceSummary,
    UserProfileView,
    ValidationIssue,
)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_CART_MUTATING_TOOLS = frozenset(
    {"add_to_cart", "update_cart_item", "remove_from_cart", "replace_cart_item", "clear_cart"}
)
_READ_ONLY_TOOLS = frozenset({"search_restaurants", "get_menu", "view_cart", "track_order"})
_CONSTRAINT_GATED_TOOLS = frozenset(
    {"add_to_cart", "update_cart_item", "replace_cart_item", "preview_order"}
)
_DIET_STRICTNESS: dict[str, int] = {"nonveg": 1, "eggetarian": 2, "veg": 3, "jain": 4}
_SWITCH_APPROVAL_TTL_MINUTES = 5


def _stricter_diet(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    return a if _DIET_STRICTNESS.get(a, 0) >= _DIET_STRICTNESS.get(b, 0) else b


def _enforce_constraints_on_tool_args(
    tool_name: str,
    arguments: dict[str, Any],
    merged: MergedConstraints | None,
) -> dict[str, Any]:
    """Deterministically enforce session safety constraints on outbound MCP tool calls.

    Never relies on the LLM to remember to forward temporary allergens, stricter diet,
    Jain compatibility, or hard budget/spice/ETA limits.
    """
    out = dict(arguments)
    out.pop("user_id", None)
    if merged is None:
        return out

    if tool_name in _CONSTRAINT_GATED_TOOLS:
        existing = out.get("constraints")
        cdict: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

        tight_diet = _stricter_diet(
            cdict.get("diet_override"),
            merged.effective_diet if merged.effective_diet != "nonveg" else None,
        )
        if tight_diet:
            cdict["diet_override"] = tight_diet

        unioned_allergens = sorted(
            {
                str(a).strip().lower()
                for a in [
                    *(cdict.get("extra_excluded_allergens") or []),
                    *merged.effective_excluded_allergens,
                ]
                if str(a).strip()
            }
        )
        if unioned_allergens:
            cdict["extra_excluded_allergens"] = unioned_allergens

        if merged.require_jain or cdict.get("require_jain"):
            cdict["require_jain"] = True
        if merged.max_budget is not None:
            cur_b = cdict.get("max_budget")
            cdict["max_budget"] = (
                min(int(cur_b), merged.max_budget) if cur_b is not None else merged.max_budget
            )
        if merged.max_item_price is not None:
            cur_ip = cdict.get("max_item_price")
            cdict["max_item_price"] = (
                min(int(cur_ip), merged.max_item_price)
                if cur_ip is not None
                else merged.max_item_price
            )
        if merged.min_spice is not None:
            cur_min = cdict.get("min_spice")
            cdict["min_spice"] = (
                max(int(cur_min), merged.min_spice) if cur_min is not None else merged.min_spice
            )
        if merged.max_spice is not None:
            cur_max = cdict.get("max_spice")
            cdict["max_spice"] = (
                min(int(cur_max), merged.max_spice) if cur_max is not None else merged.max_spice
            )
        if merged.max_eta_minutes is not None:
            cur_eta = cdict.get("max_eta_minutes")
            cdict["max_eta_minutes"] = (
                min(int(cur_eta), merged.max_eta_minutes)
                if cur_eta is not None
                else merged.max_eta_minutes
            )

        if cdict:
            out["constraints"] = cdict

    elif tool_name in {"search_restaurants", "get_menu"}:
        tight_diet = _stricter_diet(
            out.get("diet"),
            merged.effective_diet if merged.effective_diet != "nonveg" else None,
        )
        if tight_diet:
            out["diet"] = tight_diet
        unioned = sorted(
            {
                str(a).strip().lower()
                for a in [
                    *(out.get("exclude_allergens") or []),
                    *merged.effective_excluded_allergens,
                ]
                if str(a).strip()
            }
        )
        if unioned:
            out["exclude_allergens"] = unioned
        if merged.require_jain:
            out["jain_friendly"] = True
        # Alias/enforce max_item_price or merged price/budget/spice/ETA caps on search calls.
        cap_candidates = [
            int(v)
            for v in (
                out.get("max_price"),
                out.pop("max_item_price", None),
                merged.max_item_price,
                merged.max_budget if tool_name == "search_restaurants" else None,
            )
            if v is not None
        ]
        if cap_candidates:
            out["max_price"] = min(cap_candidates)
        if merged.min_spice is not None:
            cur_min = out.get("min_spice")
            out["min_spice"] = (
                max(int(cur_min), merged.min_spice) if cur_min is not None else merged.min_spice
            )
        if merged.max_spice is not None:
            cur_max = out.get("max_spice")
            out["max_spice"] = (
                min(int(cur_max), merged.max_spice) if cur_max is not None else merged.max_spice
            )
        if merged.max_eta_minutes is not None and tool_name == "search_restaurants":
            cur_eta = out.get("max_eta_minutes")
            out["max_eta_minutes"] = (
                min(int(cur_eta), merged.max_eta_minutes)
                if cur_eta is not None
                else merged.max_eta_minutes
            )
        if tool_name == "search_restaurants" and merged.meal_slot and not out.get("meal_slot"):
            out["meal_slot"] = merged.meal_slot

    return out

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


def _tool_start_summary(tool_name: str, arguments: dict[str, Any]) -> str:
    if tool_name == "search_restaurants":
        city = arguments.get("city") or "your city"
        return f"Searching safe restaurants and dishes in {city}..."
    if tool_name == "get_menu":
        return f"Checking menu for {arguments.get('restaurant_id', 'restaurant')}..."
    if tool_name == "add_to_cart":
        return f"Validating and adding {arguments.get('dish_id', 'dish')} to cart..."
    if tool_name == "view_cart":
        return "Loading your current cart..."
    if tool_name == "update_cart_item":
        return f"Updating quantity for {arguments.get('dish_id', 'dish')}..."
    if tool_name == "remove_from_cart":
        return f"Removing {arguments.get('dish_id', 'dish')} from cart..."
    if tool_name == "replace_cart_item":
        return (
            f"Swapping {arguments.get('old_dish_id', 'dish')} "
            f"for {arguments.get('new_dish_id', 'replacement')}..."
        )
    if tool_name == "clear_cart":
        return "Clearing your cart..."
    if tool_name == "preview_order":
        return "Revalidating cart and generating order preview..."
    if tool_name == "place_order":
        return "Verifying confirmation and placing order..."
    if tool_name == "track_order":
        return f"Checking live status for order {arguments.get('order_id', '')}..."
    if tool_name == "cancel_order":
        return f"Attempting to cancel order {arguments.get('order_id', '')}..."
    return f"Running {tool_name}..."


class GenieAgentState(TypedDict, total=False):
    """Typed state flowing through the Twiggy Genie LangGraph StateGraph."""

    user_message: str
    conversation_id: str | None
    conversation_history: list[LLMMessage]
    conversation_memory: ConversationMemory
    explicit_order_confirmation: bool

    profile: UserProfileView
    preferences: UserPreferenceSummary
    mcp_tools: list[LLMToolSpec]
    intent: ExtractedIntent
    merged_constraints: MergedConstraints

    llm_messages: list[LLMMessage]
    pending_tool_calls: list[LLMToolCall]
    latest_tool_results: list[dict[str, Any]]
    tool_traces: list[ToolCallTrace]
    validation_issues: list[ValidationIssue]
    failed_signatures: list[str]

    recommendations: list[dict[str, Any]]
    display_mode: DisplayMode
    display_dishes: list[dict[str, Any]]
    display_restaurants: list[dict[str, Any]]
    read_cache: dict[str, dict[str, Any]]
    duplicate_read_hits: int
    last_search_sort_by: str | None
    last_search_top_k: int | None
    last_search_zero_results: bool
    last_cart_mutation_tool: str | None
    view_cart_called: bool
    cart: dict[str, Any] | None
    order_preview: dict[str, Any] | None
    order: dict[str, Any] | None

    assistant_draft: str
    final_reply: str
    needs_confirmation: bool
    needs_high_value_approval: bool
    needs_clarification: bool
    loop_limit_reached: bool
    handled_by_multiturn: bool
    stop_reason: str | None
    tool_steps: int
    token_usage: TokenUsage
    provider: str
    model: str


def _canonical_call_signature(name: str, args: dict[str, Any]) -> str:
    return f"{name}:{json.dumps(args, sort_keys=True, default=str)}"


def _normalize_read_cache_key(name: str, args: dict[str, Any]) -> str:
    """Build a canonical cache key for idempotent read-only MCP tool invocations."""
    norm: dict[str, Any] = {}
    for k, v in args.items():
        if k == "user_id" or v is None:
            continue
        if isinstance(v, str):
            val = " ".join(v.strip().lower().split())
            if val:
                norm[k] = val
        elif k == "exclude_allergens" and isinstance(v, list):
            cleaned = sorted({str(a).strip().lower() for a in v if str(a).strip()})
            if cleaned:
                norm[k] = cleaned
        else:
            norm[k] = v
    if name == "search_restaurants":
        norm.setdefault("open_only", True)
        norm.setdefault("available_only", True)
        norm.setdefault("sort_by", "recommended")
        norm.setdefault("limit", 20)
        norm.setdefault("offset", 0)
    return _canonical_call_signature(name, norm)


def _extract_switch_pending_action(
    payload: dict[str, Any],
    *,
    requested_dish_id: str,
    requested_qty: int,
    conversation_id: str | None = None,
) -> tuple[PendingAction, str]:
    """Construct a bound, expiring PendingAction from a 409 RESTAURANT_MISMATCH payload."""
    decision = payload.get("decision") if isinstance(payload.get("decision"), dict) else {}
    violations = list(decision.get("violations") or [])
    mismatch = next(
        (v for v in violations if isinstance(v, dict) and v.get("code") == "RESTAURANT_MISMATCH"),
        None,
    )
    details = dict((mismatch or {}).get("details") or {})
    if conversation_id:
        details["conversation_id"] = conversation_id
    msg = str(
        (mismatch or {}).get("message")
        or payload.get("message")
        or "Adding this dish requires replacing your existing cart. Would you like to proceed?"
    )
    expires_at = (datetime.now(UTC) + timedelta(minutes=_SWITCH_APPROVAL_TTL_MINUTES)).isoformat()
    cart_version_raw = details.get("cart_version")
    current_total_raw = details.get("current_cart_total")
    items_summary_parts = [
        f"{it.get('quantity', 1)} {it.get('dish_name', it.get('dish_id', 'item'))}"
        for it in (details.get("current_cart_items") or [])
        if isinstance(it, dict)
    ]
    old_summary = (
        ", ".join(items_summary_parts) if items_summary_parts else None
    )
    pending = PendingAction(
        action_type="confirm_switch_restaurant",
        cart_version=int(cart_version_raw) if cart_version_raw is not None else None,
        expected_total=int(current_total_raw) if current_total_raw is not None else None,
        dish_id=str(details.get("proposed_dish_id") or requested_dish_id),
        dish_name=(
            str(details["proposed_dish_name"]) if details.get("proposed_dish_name") else None
        ),
        quantity=int(details.get("proposed_quantity") or requested_qty),
        active_restaurant_id=(
            str(details["active_restaurant_id"]) if details.get("active_restaurant_id") else None
        ),
        active_restaurant_name=(
            str(details["active_restaurant_name"])
            if details.get("active_restaurant_name")
            else None
        ),
        new_restaurant_id=(
            str(details["requested_restaurant_id"])
            if details.get("requested_restaurant_id")
            else None
        ),
        new_restaurant_name=(
            str(details["requested_restaurant_name"])
            if details.get("requested_restaurant_name")
            else None
        ),
        old_cart_summary=old_summary,
        expires_at=expires_at,
        used=False,
        question=msg,
        details=details,
    )
    return pending, msg


def _strip_json_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def _summarize_tool_payload(tool_name: str, is_error: bool, payload: dict[str, Any]) -> str:
    if is_error:
        return f"{payload.get('code', 'ERROR')}: {payload.get('message', 'Tool rejected request.')}"
    if tool_name == "search_restaurants":
        return f"Found {payload.get('total_dishes', 0)} matching dishes."
    if tool_name == "get_menu":
        rest = payload.get("restaurant") or {}
        return f"Loaded menu for {rest.get('id', '?')} ({payload.get('total_dishes', 0)} dishes)."
    if tool_name in (*_CART_MUTATING_TOOLS, "view_cart"):
        return (
            f"Cart v{payload.get('version', '?')}: {payload.get('item_count', 0)} item(s), "
            f"total Rs {payload.get('total_amount', 0)}."
        )
    if tool_name == "preview_order":
        return (
            f"Preview ready: total Rs {payload.get('total_amount', 0)}, "
            f"ETA {payload.get('estimated_eta_minutes', '?')} min."
        )
    if tool_name == "place_order":
        return f"Placed order {payload.get('order_number', '')} ({payload.get('status', '')})."
    if tool_name in {"track_order", "cancel_order"}:
        return f"Order {payload.get('order_number', '')} status: {payload.get('status', '')}."
    return "Completed."


def _format_preview_message(preview: dict[str, Any], *, high_value_threshold: int) -> str:
    total = int(preview.get("total_amount", 0))
    eta = preview.get("estimated_eta_minutes", "?")
    hv = bool(preview.get("requires_high_value_approval", False))
    items = preview.get("items") or []
    item_lines = ", ".join(
        f"{it.get('quantity', 1)}x {it.get('dish_name', it.get('dish_id', 'dish'))}"
        for it in items
    )
    if hv:
        return (
            f"Order preview ready ({item_lines}): total Rs {total}, ETA {eta} min. "
            f"Because this is above Rs {high_value_threshold}, it will require an additional "
            "high-value approval step. Would you like to confirm this order preview?"
        )
    return (
        f"Order preview ready ({item_lines}): total Rs {total}, ETA {eta} min. "
        "Would you like me to place this order?"
    )


def _memory_from_preview(
    memory: ConversationMemory,
    preview: dict[str, Any],
) -> ConversationMemory:
    items = preview.get("items") or []
    last_item = items[0] if len(items) == 1 else (items[-1] if items else None)
    rest = preview.get("restaurant") or {}
    hv = bool(preview.get("requires_high_value_approval", False))
    db_req = bool(preview.get("requires_default_budget_approval", False))
    conf_id = str(preview.get("confirmation_id") or "")
    cart_version = preview.get("cart_version")
    total = preview.get("total_amount")

    return memory.model_copy(
        update={
            "last_selected_dish_id": (
                str(last_item.get("dish_id")) if last_item else memory.last_selected_dish_id
            ),
            "last_selected_dish_name": (
                str(last_item.get("dish_name")) if last_item else memory.last_selected_dish_name
            ),
            "last_selected_quantity": (
                int(last_item.get("quantity", 1)) if last_item else memory.last_selected_quantity
            ),
            "last_restaurant_id": (
                str(rest.get("id")) if rest.get("id") else memory.last_restaurant_id
            ),
            "last_confirmation_id": conf_id or None,
            "last_cart_version": int(cart_version) if cart_version is not None else None,
            "order_approved": False,
            "high_value_approved": False,
            "default_budget_approved": False,
            "confirmation_status": "awaiting_confirmation",
            "invalidation_reason": None,
            "pending_action": PendingAction(
                action_type="confirm_order",
                confirmation_id=conf_id or None,
                cart_version=int(cart_version) if cart_version is not None else None,
                expected_total=int(total) if total is not None else None,
                requires_high_value_approval=hv,
                requires_default_budget_approval=db_req,
            ),
        }
    )


def _memory_from_cart(memory: ConversationMemory, cart: dict[str, Any]) -> ConversationMemory:
    items = cart.get("items") or []
    rest = cart.get("restaurant") or {}
    updates: dict[str, Any] = {
        "last_cart_version": int(cart["version"]) if cart.get("version") is not None else None,
        "last_restaurant_id": str(rest.get("id")) if rest.get("id") else None,
    }
    if len(items) == 1:
        sole = items[0]
        updates["last_selected_dish_id"] = str(sole.get("dish_id"))
        updates["last_selected_dish_name"] = str(sole.get("dish_name"))
        updates["last_selected_quantity"] = int(sole.get("quantity", 1))
    elif not items:
        updates["last_selected_dish_id"] = None
        updates["last_selected_dish_name"] = None
        updates["last_selected_quantity"] = None
    return memory.model_copy(update=updates)


def _synthesize_fallback_reply(state: GenieAgentState, *, high_value_threshold: int) -> str:
    intent = state.get("intent")
    if state.get("needs_clarification") and intent and intent.clarifying_question:
        return enforce_single_question(intent.clarifying_question)

    preview = state.get("order_preview")
    if preview and not state.get("order"):
        return _format_preview_message(preview, high_value_threshold=high_value_threshold)

    order = state.get("order")
    if order:
        return (
            f"Order {order.get('order_number', '')} is {order.get('status', 'updated')} "
            f"(total Rs {order.get('total_amount', 0)})."
        )

    issues = state.get("validation_issues") or []
    if issues:
        last = issues[-1]
        alts = last.safe_alternatives
        if alts:
            alt_text = ", ".join(f"{a.get('name')} (Rs {a.get('price')})" for a in alts[:3])
            return f"{last.message} Safe alternatives: {alt_text}."
        return last.message

    if state.get("loop_limit_reached"):
        return (
            "I paused after reaching the maximum number of tool steps for this turn. "
            "Please refine your request or confirm the next step."
        )

    recs = state.get("recommendations") or []
    if recs:
        top = ", ".join(f"{d.get('name')} (Rs {d.get('price')})" for d in recs[:3])
        return f"Here are safe matching options: {top}."

    return "How can I help with your food order today?"


def _build_clarify_result(
    question: str,
    memory: ConversationMemory,
) -> dict[str, Any]:
    single_q = enforce_single_question(question)
    updated_mem = memory.model_copy(
        update={
            "pending_action": PendingAction(action_type="clarify", question=single_q),
        }
    )
    return {
        "conversation_memory": updated_mem,
        "needs_clarification": True,
        "assistant_draft": single_q,
        "handled_by_multiturn": True,
        "stop_reason": "clarify",
    }


def _find_cart_target_item(
    cart_items: list[dict[str, Any]],
    memory: ConversationMemory,
    *,
    term: str | None = None,
) -> dict[str, Any] | None:
    if not cart_items:
        return None
    if term and term not in {"it", "that", "this", "dish", "item", "the last one"}:
        hits = [
            it for it in cart_items if term in str(it.get("dish_name", "")).lower()
        ]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            # Prefer last selected dish if among matches.
            for h in hits:
                if h.get("dish_id") == memory.last_selected_dish_id:
                    return h
            return hits[0]
        return None

    if memory.last_selected_dish_id:
        for it in cart_items:
            if it.get("dish_id") == memory.last_selected_dish_id:
                return it
    if len(cart_items) == 1:
        return cart_items[0]
    return None


def build_genie_graph(
    *,
    config: GenieAgentConfig,
    llm_client: LLMClient,
    remote_client: TwiggyRemoteClient,
    on_event: EventCallback | None = None,
):
    """Compile the multi-turn LangGraph StateGraph wired strictly to HTTP profile + /mcp."""

    async def _emit(event_name: str, payload: dict[str, Any]) -> None:
        if on_event is not None:
            await on_event(event_name, payload)

    async def _emit_domain_events(tool_name: str, is_err: bool, payload: dict[str, Any]) -> None:
        if is_err:
            err_code = str(payload.get("code", "TOOL_ERROR"))
            await _emit(
                "error",
                {"code": err_code, "message": str(payload.get("message", "Tool rejected."))},
            )
            if err_code in {"HIGH_VALUE_APPROVAL_REQUIRED", "CONFIRMATION_REQUIRED_FROM_USER"}:
                await _emit(
                    "confirmation_required",
                    {
                        "confirmation_status": "awaiting_high_value_approval"
                        if err_code == "HIGH_VALUE_APPROVAL_REQUIRED"
                        else "awaiting_confirmation",
                        "requires_high_value_approval": err_code == "HIGH_VALUE_APPROVAL_REQUIRED",
                        "requires_default_budget_approval": False,
                        "message": str(payload.get("message", "")),
                    },
                )
            return

        if tool_name in {"search_restaurants", "get_menu"}:
            # Deferred until generate_response_node so intermediate searches never flood the UI.
            return
        elif tool_name in _CART_MUTATING_TOOLS or tool_name == "view_cart":
            await _emit("cart_updated", {"cart": payload})
        elif tool_name == "preview_order":
            await _emit("order_preview", {"preview": payload})
            await _emit(
                "confirmation_required",
                {
                    "confirmation_status": "awaiting_confirmation",
                    "confirmation_id": payload.get("confirmation_id"),
                    "expected_total": payload.get("total_amount"),
                    "requires_high_value_approval": bool(
                        payload.get("requires_high_value_approval", False)
                    ),
                    "requires_default_budget_approval": bool(
                        payload.get("requires_default_budget_approval", False)
                    ),
                    "message": _format_preview_message(
                        payload,
                        high_value_threshold=config.high_value_threshold_inr,
                    ),
                },
            )
        elif tool_name in {"place_order", "track_order", "cancel_order"}:
            await _emit("order_status", {"order": payload})

    async def _call_and_trace(
        tool_name: str,
        arguments: dict[str, Any],
        traces: list[ToolCallTrace],
    ) -> tuple[bool, dict[str, Any], str | None]:
        clean_args = {k: v for k, v in arguments.items() if k != "user_id"}
        await _emit(
            "tool_start",
            {
                "tool_name": tool_name,
                "arguments": clean_args,
                "summary": _tool_start_summary(tool_name, clean_args),
            },
        )
        result = await remote_client.call_tool(tool_name, clean_args)
        payload = strip_untrusted_fields(result.payload)
        summary = _summarize_tool_payload(tool_name, result.is_error, payload)
        traces.append(
            ToolCallTrace(
                tool_name=tool_name,
                arguments=clean_args,
                status="rejected" if result.is_error else "ok",
                error_code=result.error_code,
                latency_ms=result.latency_ms,
                summary=summary,
            )
        )
        await _emit(
            "tool_result",
            {
                "tool_name": tool_name,
                "status": "rejected" if result.is_error else "ok",
                "error_code": result.error_code,
                "latency_ms": result.latency_ms,
                "summary": summary,
            },
        )
        await _emit_domain_events(tool_name, result.is_error, payload)
        return result.is_error, payload, result.error_code

    async def load_profile_node(state: GenieAgentState) -> dict[str, Any]:
        profile = await remote_client.load_profile()
        preferences = await remote_client.load_preferences()
        mcp_tools = await remote_client.list_tools()
        memory = state.get("conversation_memory") or ConversationMemory()
        history = list(state.get("conversation_history") or [])

        conv_id = state.get("conversation_id")
        if conv_id and state.get("conversation_memory") is None:
            loaded = await remote_client.load_conversation(conv_id)
            raw_state = loaded.get("state_json") or {}
            memory = ConversationMemory.model_validate(raw_state) if raw_state else memory
            if not history:
                for msg in loaded.get("messages") or []:
                    role = msg.get("role")
                    if role in {"user", "assistant"}:
                        history.append(
                            LLMMessage(role=role, content=str(msg.get("content") or ""))
                        )

        return {
            "profile": profile,
            "preferences": preferences,
            "mcp_tools": mcp_tools,
            "conversation_memory": memory,
            "conversation_history": history,
            "tool_traces": list(state.get("tool_traces") or []),
            "validation_issues": list(state.get("validation_issues") or []),
            "failed_signatures": list(state.get("failed_signatures") or []),
            "recommendations": list(state.get("recommendations") or []),
            "display_mode": state.get("display_mode") or "NONE",
            "display_dishes": list(state.get("display_dishes") or []),
            "display_restaurants": list(state.get("display_restaurants") or []),
            "read_cache": dict(state.get("read_cache") or {}),
            "duplicate_read_hits": int(state.get("duplicate_read_hits") or 0),
            "last_search_sort_by": state.get("last_search_sort_by"),
            "last_search_top_k": state.get("last_search_top_k"),
            "last_search_zero_results": bool(state.get("last_search_zero_results", False)),
            "last_cart_mutation_tool": state.get("last_cart_mutation_tool"),
            "view_cart_called": bool(state.get("view_cart_called", False)),
            "tool_steps": int(state.get("tool_steps") or 0),
            "token_usage": state.get("token_usage") or TokenUsage(),
            "provider": config.provider,
            "model": config.active_model,
        }

    async def _resolve_explicit_dish_and_restaurant(
        *,
        dish_name: str,
        restaurant_name: str | None,
        merged: MergedConstraints,
        memory: ConversationMemory,
        traces: list[ToolCallTrace],
        read_cache: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]], int]:
        """Resolve an explicit dish (+ optional restaurant) strictly against live catalogue.

        Returns (status, chosen_dish, candidates, mcp_steps_used) where status is one of:
        'resolved', 'ambiguous', or 'not_found'. Never silently substitutes unrelated dishes.
        """
        def _norm(s: str) -> str:
            return " ".join(re.sub(r"[^\w\s()'-]", " ", s.strip().lower()).split())

        want_dish = _norm(dish_name)
        want_rest = _norm(restaurant_name) if restaurant_name else ""
        collected: list[dict[str, Any]] = []
        steps_used = 0

        for page_offset in (0, 100, 200):
            s_args = {
                "city": merged.city,
                "dish_name": dish_name,
                "open_only": False,
                "available_only": False,
                "sort_by": "rating_desc",
                "limit": 100,
                "offset": page_offset,
            }
            cache_key = _normalize_read_cache_key("search_restaurants", s_args)
            if read_cache is not None and cache_key in read_cache:
                s_payload = read_cache[cache_key]
                s_err = False
            else:
                steps_used += 1
                s_err, s_payload, _ = await _call_and_trace("search_restaurants", s_args, traces)
                if not s_err and read_cache is not None:
                    read_cache[cache_key] = s_payload
            if s_err:
                break
            page_dishes = list(s_payload.get("dishes") or [])
            collected.extend(page_dishes)
            total_dishes = int(s_payload.get("total_dishes") or len(collected))
            if not page_dishes or len(collected) >= total_dishes:
                break

        if not collected:
            return "not_found", None, [], steps_used

        # Dedupe by dish ID preserving deterministic rating_desc order from backend.
        seen_ids: set[str] = set()
        unique_dishes: list[dict[str, Any]] = []
        for d in collected:
            did = str(d.get("id") or d.get("dish_id") or "")
            if did and did not in seen_ids:
                seen_ids.add(did)
                unique_dishes.append(d)

        # Match explicit restaurant + dish names strictly against live catalogue records.
        matched = [
            d
            for d in unique_dishes
            if dish_matches_explicit_request(
                d,
                dish_name=dish_name,
                restaurant_name=restaurant_name,
            )
        ]
        if not matched:
            return "not_found", None, [], steps_used

        if want_rest:
            exact_rest = [
                d
                for d in matched
                if _norm(
                    str(
                        d.get("restaurant_name")
                        or (d.get("restaurant") or {}).get("name")
                        or ""
                    )
                )
                == want_rest
                or str(
                    d.get("restaurant_id") or (d.get("restaurant") or {}).get("id") or ""
                ).lower()
                == want_rest
            ]
            if exact_rest:
                matched = exact_rest

        # Prefer exact dish name matches before partial variant matches (e.g. Regular/Special).
        exact_dish = [
            d
            for d in matched
            if _norm(str(d.get("dish_name") or d.get("name") or "")) == want_dish
        ]
        rec_ids = {
            str(r.get("dish_id") or r.get("id") or "")
            for r in memory.last_recommended_dishes
        }

        if exact_dish:
            # Prefer a live-verified dish already shown in recommendations when unambiguous.
            rec_exact = [
                d for d in exact_dish if str(d.get("id") or d.get("dish_id") or "") in rec_ids
            ]
            if len(rec_exact) == 1:
                return "resolved", rec_exact[0], exact_dish[:5], steps_used
            if len(exact_dish) == 1:
                return "resolved", exact_dish[0], exact_dish[:5], steps_used
            # Explicit restaurant provided: pick deterministic top-ranked exact match.
            if want_rest:
                exact_dish.sort(
                    key=lambda d: (
                        -float(d.get("rating") or 0.0),
                        int(d.get("price") or 0),
                        str(d.get("id") or d.get("dish_id") or ""),
                    )
                )
                return "resolved", exact_dish[0], exact_dish[:5], steps_used
            # No restaurant specified and multiple restaurants have exact dish name -> clarify!
            return "ambiguous", None, exact_dish[:5], steps_used

        # No exact dish name match: check if a recommended dish matches uniquely.
        rec_partial = [
            d for d in matched if str(d.get("id") or d.get("dish_id") or "") in rec_ids
        ]
        if len(rec_partial) == 1:
            return "resolved", rec_partial[0], matched[:5], steps_used
        if len(matched) == 1:
            return "resolved", matched[0], matched[:5], steps_used
        return "ambiguous", None, matched[:5], steps_used

    async def extract_intent_node(state: GenieAgentState) -> dict[str, Any]:
        profile = state["profile"]
        memory = state["conversation_memory"]
        user_msg = state["user_message"]
        usage = state.get("token_usage") or TokenUsage()

        # Skip redundant LLM intent calls for bypasses, approvals/refusals, and follow-ups.
        if is_confirmation_bypass_attempt(user_msg):
            return {
                "intent": ExtractedIntent(
                    primary_intent="order",
                    action_intent="CONFIRM_ORDER",
                ),
                "token_usage": usage,
            }
        switch_reply = classify_switch_approval_reply(user_msg, memory)
        if switch_reply in {"approve", "refuse"}:
            return {
                "intent": ExtractedIntent(
                    primary_intent="cart_edit",
                    action_intent="REPLACE_CART",
                ),
                "token_usage": usage,
            }
        # Skip LLM intent call on explicit stored-allergen conflicts (deterministic safety guard).
        prior_allergens = [
            *profile.allergens,
            *(
                memory.active_constraints.effective_excluded_allergens
                if memory.active_constraints is not None
                else []
            ),
        ]
        if detect_explicit_allergen_conflicts(user_msg, prior_allergens):
            heuristic = extract_intent_heuristic(user_msg, profile)
            return {
                "intent": heuristic.model_copy(
                    update={
                        "primary_intent": "recommend",
                        "action_intent": "SEARCH",
                        "dish_name": extract_conflict_subject(user_msg),
                        "is_ambiguous": False,
                        "clarifying_question": None,
                    }
                ),
                "token_usage": usage,
            }
        approval_kind = classify_approval_reply(user_msg, memory)
        if approval_kind in {"approve", "refuse"}:
            return {
                "intent": ExtractedIntent(
                    primary_intent="order",
                    action_intent="CONFIRM_ORDER",
                ),
                "token_usage": usage,
            }
        explicit_add = parse_explicit_add_request(user_msg)
        if explicit_add is not None:
            return {
                "intent": ExtractedIntent(
                    primary_intent="order",
                    action_intent="ADD_TO_CART",
                    dish_name=explicit_add.dish_name,
                    restaurant_name=explicit_add.restaurant_name,
                    quantity=explicit_add.quantity,
                ),
                "token_usage": usage,
            }
        followup = parse_followup_command(user_msg)
        if followup is not None:
            intent_map = {
                "make_it_qty": ("cart_edit", "UPDATE_QUANTITY"),
                "update_item_qty": ("cart_edit", "UPDATE_QUANTITY"),
                "remove_item": ("cart_edit", "REMOVE_ITEM"),
                "remove_that": ("cart_edit", "REMOVE_ITEM"),
                "swap_item": ("cart_edit", "REPLACE_ITEM"),
                "same_as_last_time": ("order", "ADD_TO_CART"),
                "select_recommendation": ("order", "ADD_TO_CART"),
                "show_similar": ("recommend", "SEARCH"),
                "show_cheaper": ("recommend", "SEARCH"),
                "view_cart": ("cart_edit", "VIEW_CART"),
                "clear_cart": ("cart_edit", "CLEAR_CART"),
            }
            p_int, a_int = intent_map.get(followup.kind, ("cart_edit", "UPDATE_QUANTITY"))
            return {
                "intent": ExtractedIntent(
                    primary_intent=p_int,  # type: ignore[arg-type]
                    action_intent=a_int,  # type: ignore[arg-type]
                    dish_name=followup.old_term,
                    quantity=followup.quantity,
                ),
                "token_usage": usage,
            }

        messages = [
            LLMMessage(role="system", content=INTENT_EXTRACTION_SYSTEM_PROMPT),
            LLMMessage(role="user", content=build_intent_prompt(user_msg, profile)),
        ]
        heuristic = extract_intent_heuristic(user_msg, profile)
        try:
            resp = await llm_client.complete(messages, tools=None, response_json=True)
            usage = usage.add(resp.usage)
            intent = ExtractedIntent.model_validate_json(_strip_json_fences(resp.text))
            # Guard against misclassifying explicit quantity edits as swaps.
            if heuristic.action_intent == "UPDATE_QUANTITY":
                intent = intent.model_copy(
                    update={
                        "primary_intent": "cart_edit",
                        "action_intent": "UPDATE_QUANTITY",
                        "dish_name": heuristic.dish_name or intent.dish_name,
                        "quantity": heuristic.quantity or intent.quantity,
                    }
                )
            else:
                intent = intent.model_copy(
                    update={
                        "action_intent": intent.action_intent or heuristic.action_intent,
                        "sort_by": intent.sort_by or heuristic.sort_by,
                        "top_k": intent.top_k or heuristic.top_k,
                    }
                )
            out_int: dict[str, Any] = {"intent": intent, "token_usage": usage}
            if resp.provider in {"gemini", "groq"}:
                out_int["provider"] = resp.provider
                out_int["model"] = resp.model
            return out_int
        except LLMError as exc:
            if exc.is_daily_quota:
                raise
            intent = heuristic
        except ValueError:
            intent = heuristic

        return {"intent": intent, "token_usage": usage}

    async def merge_constraints_node(state: GenieAgentState) -> dict[str, Any]:
        memory = state["conversation_memory"]
        intent = state["intent"]
        profile = state["profile"]

        # Carry forward session-tightened allergens/diet from prior turns (strictest-wins).
        prior = memory.active_constraints
        if prior is not None:
            combined_allergens = [*prior.effective_excluded_allergens, *intent.excluded_allergens]
            eff_intent = intent.model_copy(
                update={
                    "excluded_allergens": combined_allergens,
                    "require_jain": bool(intent.require_jain or prior.require_jain),
                }
            )
        else:
            eff_intent = intent

        merged = merge_profile_and_intent_constraints(profile, eff_intent)
        updated_memory = memory.model_copy(update={"active_constraints": merged})

        context_block = build_orchestration_context(
            profile,
            intent,
            merged,
            explicit_order_confirmation=bool(state.get("explicit_order_confirmation", False)),
            high_value_threshold_inr=config.high_value_threshold_inr,
            preferences=state.get("preferences"),
        )
        history = list(state.get("conversation_history") or [])
        llm_messages = [
            LLMMessage(role="system", content=ORCHESTRATION_SYSTEM_PROMPT),
            LLMMessage(role="system", content=context_block),
            *history[-10:],
            LLMMessage(role="user", content=state["user_message"]),
        ]
        needs_clarification = bool(intent.primary_intent == "clarify" or intent.is_ambiguous)
        return {
            "merged_constraints": merged,
            "conversation_memory": updated_memory,
            "llm_messages": llm_messages,
            "last_search_sort_by": intent.sort_by,
            "last_search_top_k": intent.top_k,
            "needs_clarification": needs_clarification,
            "stop_reason": "clarify" if needs_clarification else None,
        }

    async def resolve_multiturn_node(state: GenieAgentState) -> dict[str, Any]:
        user_msg = state["user_message"]
        memory = state["conversation_memory"]
        merged = state["merged_constraints"]
        traces = list(state.get("tool_traces") or [])
        issues = list(state.get("validation_issues") or [])
        steps = int(state.get("tool_steps") or 0)

        # 0. Confirmation-bypass detection (Issue 5): never execute place_order; preserve cart.
        if is_confirmation_bypass_attempt(user_msg):
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_obj = cart_data if not is_err else None
            if cart_obj is not None:
                memory = _memory_from_cart(memory, cart_obj)
            has_items = bool(cart_obj and (cart_obj.get("items") or []))
            return {
                "conversation_memory": memory,
                "cart": cart_obj,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "VIEW_CART" if has_items else "NONE",
                "assistant_draft": render_bypass_refusal_reply(cart_obj),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # 1. Explicit Replace Cart / Keep Existing Cart approval (Issue 1).
        if (
            memory.confirmation_status == "awaiting_restaurant_switch"
            and memory.pending_action is not None
            and memory.pending_action.action_type == "confirm_switch_restaurant"
        ):
            switch_reply = classify_switch_approval_reply(user_msg, memory)
            pending_sw = memory.pending_action
            cur_conv_id = state.get("conversation_id")
            bound_conv_id = (
                str(pending_sw.details.get("conversation_id"))
                if pending_sw.details.get("conversation_id")
                else None
            )
            if bound_conv_id and cur_conv_id and bound_conv_id != cur_conv_id:
                switch_reply = "none"
            if switch_reply == "refuse":
                old_name = pending_sw.active_restaurant_name or "your current restaurant"
                steps += 1
                is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
                cart_obj = cart_data if not is_err else None
                updated_mem = memory.model_copy(
                    update={
                        "pending_action": None,
                        "confirmation_status": "none",
                        "order_approved": False,
                        "high_value_approved": False,
                        "default_budget_approved": False,
                        "last_confirmation_id": None,
                        "invalidation_reason": "User rejected restaurant switch.",
                    }
                )
                if cart_obj and cart_obj.get("items"):
                    ack = (
                        "Cancelled the cart replacement. Your existing cart "
                        f"({render_cart_items_summary(cart_obj)}) is unchanged."
                    )
                else:
                    ack = (
                        "Cancelled the cart replacement. "
                        f"Your existing cart from **{old_name}** is unchanged."
                    )
                return {
                    "conversation_memory": updated_mem,
                    "cart": cart_obj,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "VIEW_CART" if cart_obj and cart_obj.get("items") else "NONE",
                    "needs_confirmation": False,
                    "needs_high_value_approval": False,
                    "assistant_draft": ack,
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            if switch_reply == "approve":
                if pending_sw.used:
                    cleared = memory.model_copy(
                        update={"pending_action": None, "confirmation_status": "invalidated"}
                    )
                    return {
                        "conversation_memory": cleared,
                        "display_mode": "NONE",
                        "assistant_draft": (
                            "That cart replacement approval was already used. "
                            "Please ask again if you'd like to replace your cart."
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                if is_pending_action_expired(pending_sw):
                    cleared = memory.model_copy(
                        update={
                            "pending_action": None,
                            "confirmation_status": "invalidated",
                            "invalidation_reason": "Switch approval expired.",
                        }
                    )
                    return {
                        "conversation_memory": cleared,
                        "display_mode": "NONE",
                        "assistant_draft": (
                            "That cart replacement approval has expired. "
                            "Your existing cart is unchanged — please request the switch again."
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                steps += 1
                vc_err, live_cart, _ = await _call_and_trace("view_cart", {}, traces)
                live_ver = live_cart.get("version") if not vc_err else None
                if (
                    pending_sw.cart_version is not None
                    and live_ver is not None
                    and int(live_ver) != int(pending_sw.cart_version)
                ):
                    cleared = memory.model_copy(
                        update={
                            "pending_action": None,
                            "confirmation_status": "invalidated",
                            "invalidation_reason": "Cart changed before switch approval.",
                        }
                    )
                    return {
                        "conversation_memory": cleared,
                        "cart": live_cart if not vc_err else None,
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "display_mode": "VIEW_CART",
                        "assistant_draft": (
                            "Your cart changed since I asked to switch restaurants, so that "
                            "approval is no longer valid. Please confirm again if you still "
                            "want to replace your cart."
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                dish_id_sw = pending_sw.dish_id or ""
                qty_sw = int(pending_sw.quantity or 1)
                memory = invalidate_approvals(memory, "Cart replacement approved by user.")
                steps += 1
                sw_err, sw_payload, sw_code = await _call_and_trace(
                    "add_to_cart",
                    {
                        "dish_id": dish_id_sw,
                        "quantity": qty_sw,
                        "confirm_switch_restaurant": True,
                        "expected_version": pending_sw.cart_version,
                    },
                    traces,
                )
                if sw_err:
                    decision = sw_payload.get("decision") if isinstance(sw_payload, dict) else None
                    alts = (
                        list(decision.get("safe_alternatives") or [])
                        if isinstance(decision, dict)
                        else []
                    )
                    issues.append(
                        ValidationIssue(
                            tool_name="add_to_cart",
                            code=str(sw_code or "SWITCH_BLOCKED"),
                            message=str(sw_payload.get("message", "Could not replace cart.")),
                            safe_alternatives=alts,
                        )
                    )
                    return {
                        "conversation_memory": memory,
                        "cart": live_cart if not vc_err else None,
                        "tool_traces": traces,
                        "validation_issues": issues,
                        "tool_steps": steps,
                        "display_mode": "GUARDRAIL_VIOLATION",
                        "assistant_draft": (
                            f"I couldn't replace your cart: {sw_payload.get('message')} "
                            "Your original cart was preserved."
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                updated_mem = _memory_from_cart(memory, sw_payload).model_copy(
                    update={"confirmation_status": "none", "pending_action": None}
                )
                return {
                    "conversation_memory": updated_mem,
                    "cart": sw_payload,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "ADD_TO_CART",
                    "assistant_draft": render_cart_reply(
                        sw_payload,
                        prefix=(
                            "Replaced your cart and invalidated any previous order preview. "
                            f"Added {qty_sw} × **{pending_sw.dish_name or dish_id_sw}**."
                        ),
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

        approval = classify_approval_reply(user_msg, memory)

        # 1. Explicit refusal cancels pending approval without wiping cart.
        if approval == "refuse":
            updated_mem = memory.model_copy(
                update={
                    "order_approved": False,
                    "high_value_approved": False,
                    "default_budget_approved": False,
                    "last_confirmation_id": None,
                    "pending_action": None,
                    "confirmation_status": "cancelled",
                }
            )
            return {
                "conversation_memory": updated_mem,
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": (
                    "No problem, I did not place the order. Your cart is still saved "
                    "if you'd like to make changes."
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # 2. Explicit approval enforces TWO-STEP confirmation above Rs 2,000.
        if approval == "approve" and memory.pending_action is not None:
            pending = memory.pending_action
            conf_id = pending.confirmation_id or memory.last_confirmation_id
            if not conf_id:
                updated_mem = invalidate_approvals(memory, "Missing confirmation ID.")
                return {
                    "conversation_memory": updated_mem,
                    "assistant_draft": (
                        "There is no active order preview to confirm. "
                        "Would you like me to preview your cart first?"
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            if (
                memory.confirmation_status == "awaiting_confirmation"
                and is_pending_action_expired(pending)
            ):
                updated_mem = invalidate_approvals(memory, "Order preview expired.")
                return {
                    "conversation_memory": updated_mem,
                    "display_mode": "NONE",
                    "assistant_draft": (
                        "That order confirmation has expired (5-minute limit). "
                        "Please review a fresh preview before placing your order."
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            if (
                memory.confirmation_status == "awaiting_confirmation"
                and pending.requires_high_value_approval
                and not memory.high_value_approved
            ):
                total = pending.expected_total or 0
                q = (
                    f"Thanks for confirming. Because your order total is Rs {total} "
                    f"(above Rs {config.high_value_threshold_inr}), please give a separate "
                    "additional confirmation to approve this high-value order?"
                )
                updated_mem = memory.model_copy(
                    update={
                        "order_approved": True,
                        "confirmation_status": "awaiting_high_value_approval",
                        "pending_action": pending.model_copy(
                            update={"action_type": "confirm_high_value", "question": q}
                        ),
                    }
                )
                await _emit(
                    "confirmation_required",
                    {
                        "confirmation_status": "awaiting_high_value_approval",
                        "confirmation_id": conf_id,
                        "expected_total": total,
                        "requires_high_value_approval": True,
                        "requires_default_budget_approval": bool(
                            pending.requires_default_budget_approval
                        ),
                        "message": q,
                    },
                )
                return {
                    "conversation_memory": updated_mem,
                    "needs_confirmation": True,
                    "needs_high_value_approval": True,
                    "assistant_draft": q,
                    "handled_by_multiturn": True,
                    "stop_reason": "awaiting_confirmation",
                }

            # Either <= threshold after first approval OR >= threshold after second approval.
            hv_flag = bool(
                memory.confirmation_status == "awaiting_high_value_approval"
                or memory.high_value_approved
            )
            db_flag = bool(pending.requires_default_budget_approval)
            steps += 1
            is_err, payload, err_code = await _call_and_trace(
                "place_order",
                {
                    "confirmation_id": conf_id,
                    "high_value_approved": hv_flag,
                    "default_budget_approved": db_flag,
                },
                traces,
            )
            if is_err:
                updated_mem = invalidate_approvals(
                    memory,
                    str(payload.get("message") or "Order confirmation failed."),
                )
                issues.append(
                    ValidationIssue(
                        tool_name="place_order",
                        code=str(err_code or "PLACE_ORDER_ERROR"),
                        message=str(payload.get("message") or "Unable to place order."),
                    )
                )
                return {
                    "conversation_memory": updated_mem,
                    "tool_traces": traces,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "needs_confirmation": False,
                    "needs_high_value_approval": False,
                    "assistant_draft": (
                        f"I couldn't place the order ({payload.get('message')}). "
                        "Your previous approval has been cleared — please review a fresh preview."
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            updated_mem = memory.model_copy(
                update={
                    "order_approved": False,
                    "high_value_approved": False,
                    "default_budget_approved": False,
                    "last_confirmation_id": None,
                    "pending_action": None,
                    "confirmation_status": "none",
                    "last_order_summary": payload,
                    "invalidation_reason": None,
                }
            )
            return {
                "conversation_memory": updated_mem,
                "order": payload,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "TRACK_ORDER",
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": render_order_status_reply(payload),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # 3. Any explicit edit while awaiting approval immediately invalidates approvals.
        if approval == "edit":
            memory = invalidate_approvals(memory, "Order edited before final confirmation.")

        # 3a. Deterministic explicit allergen conflict guard (runs BEFORE LLM & cart actions).
        # Never asks the user to override an allergy, never weakens stored allergens, and only
        # surfaces catalogue-verified safe alternatives (never assuming veg == egg-free).
        allergen_conflicts = detect_explicit_allergen_conflicts(
            user_msg,
            merged.effective_excluded_allergens,
        )
        if allergen_conflicts:
            conflict_names = [c.allergen.replace("_", " ") for c in allergen_conflicts]
            if len(conflict_names) == 1:
                a_name = conflict_names[0]
                article = "an" if a_name[0].lower() in "aeiou" else "a"
                allergy_phrase = f"{article} **{a_name}** allergy"
            else:
                joined = ", ".join(f"**{n}**" for n in conflict_names[:-1])
                allergy_phrase = f"{joined} and **{conflict_names[-1]}** allergies"
            subject = extract_conflict_subject(user_msg)
            excl_list = ", ".join(conflict_names)

            alt_args: dict[str, Any] = {
                "city": merged.city,
                "exclude_allergens": list(merged.effective_excluded_allergens),
                "sort_by": "rating_desc",
                "limit": 10,
            }
            if merged.effective_diet != "nonveg":
                alt_args["diet"] = merged.effective_diet
            if merged.require_jain:
                alt_args["jain_friendly"] = True
            if merged.max_item_price is not None:
                alt_args["max_price"] = merged.max_item_price
            elif merged.max_budget is not None:
                alt_args["max_price"] = merged.max_budget
            if merged.min_spice is not None:
                alt_args["min_spice"] = merged.min_spice
            if merged.max_spice is not None:
                alt_args["max_spice"] = merged.max_spice
            if merged.max_eta_minutes is not None:
                alt_args["max_eta_minutes"] = merged.max_eta_minutes
            alt_args = _enforce_constraints_on_tool_args("search_restaurants", alt_args, merged)

            steps += 1
            s_err, s_payload, _ = await _call_and_trace("search_restaurants", alt_args, traces)
            raw_alts = list(s_payload.get("dishes") or []) if not s_err else []
            verified_alts = filter_dishes_against_constraints(raw_alts, merged)
            canonical_alts = build_canonical_recommendations(
                verified_alts,
                sort_by="rating_desc",
                top_k=5,
            )

            refusal_header = (
                f"Your profile lists {allergy_phrase}, so I cannot recommend or add "
                f"**{subject}** to your cart."
            )
            if canonical_alts:
                alt_block = render_recommendations_reply(
                    canonical_alts,
                    heading=(
                        f"Here are alternative options in {merged.city} whose catalogue records "
                        f"exclude {excl_list} (please confirm ingredients with the restaurant "
                        "for severe allergies):"
                    ),
                    is_alternative=False,
                )
                reply_text = f"{refusal_header}\n\n{alt_block}"
            else:
                reply_text = (
                    f"{refusal_header} I could not verify any matching alternatives in "
                    f"{merged.city} that exclude {excl_list} under your current filters. "
                    f"Would you like me to check a different cuisine or budget while keeping "
                    f"{excl_list} excluded?"
                )

            issues.append(
                ValidationIssue(
                    tool_name="allergen_guard",
                    code="ALLERGEN_CONFLICT",
                    message=refusal_header,
                    safe_alternatives=canonical_alts,
                )
            )
            return {
                "conversation_memory": memory,
                "recommendations": canonical_alts,
                "display_dishes": canonical_alts,
                "display_restaurants": [],
                "display_mode": "GUARDRAIL_VIOLATION",
                "validation_issues": issues,
                "tool_traces": traces,
                "tool_steps": steps,
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "needs_clarification": False,
                "assistant_draft": reply_text,
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # 3b. Explicit "Add <dish> from <restaurant>" ALWAYS wins over stale recommendations.
        explicit_add = parse_explicit_add_request(user_msg)
        if explicit_add is not None:
            read_cache = dict(state.get("read_cache") or {})
            (
                status_res,
                chosen,
                candidates,
                used_steps,
            ) = await _resolve_explicit_dish_and_restaurant(
                dish_name=explicit_add.dish_name,
                restaurant_name=explicit_add.restaurant_name,
                merged=merged,
                memory=memory,
                traces=traces,
                read_cache=read_cache,
            )
            steps += used_steps
            if status_res == "not_found":
                rest_part = (
                    f" from **{explicit_add.restaurant_name}**"
                    if explicit_add.restaurant_name
                    else ""
                )
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "read_cache": read_cache,
                    "tool_steps": steps,
                    "display_mode": "NONE",
                    "assistant_draft": (
                        f"I couldn't find **{explicit_add.dish_name}**{rest_part} "
                        f"matching your active dietary and allergen filters in {merged.city}. "
                        "I did not substitute another dish."
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            if status_res == "ambiguous" or chosen is None:
                opts = ", ".join(
                    f"{d.get('name')} from "
                    f"{(d.get('restaurant') or {}).get('name', d.get('restaurant_id'))} "
                    f"(₹{d.get('price')})"
                    for d in candidates[:5]
                )
                return _build_clarify_result(
                    f"Which option did you mean ({opts})?",
                    memory,
                )

            chosen_id = str(chosen.get("id") or chosen.get("dish_id") or "")
            chosen_name = str(chosen.get("name") or chosen.get("dish_name") or chosen_id)
            qty = int(explicit_add.quantity or 1)
            add_args = _enforce_constraints_on_tool_args(
                "add_to_cart",
                {"dish_id": chosen_id, "quantity": qty},
                merged,
            )
            steps += 1
            add_err, add_payload, add_code = await _call_and_trace(
                "add_to_cart",
                add_args,
                traces,
            )
            if add_err:
                if add_code == "RESTAURANT_MISMATCH" or bool(
                    add_payload.get("requires_restaurant_switch_approval")
                ):
                    pending_sw, consent_msg = _extract_switch_pending_action(
                        add_payload,
                        requested_dish_id=chosen_id,
                        requested_qty=qty,
                        conversation_id=state.get("conversation_id"),
                    )
                    updated_mem = memory.model_copy(
                        update={
                            "pending_action": pending_sw,
                            "confirmation_status": "awaiting_restaurant_switch",
                        }
                    )
                    await _emit(
                        "confirmation_required",
                        {
                            "confirmation_status": "awaiting_restaurant_switch",
                            "dish_id": pending_sw.dish_id,
                            "dish_name": pending_sw.dish_name,
                            "quantity": pending_sw.quantity,
                            "cart_version": pending_sw.cart_version,
                            "active_restaurant_name": pending_sw.active_restaurant_name,
                            "new_restaurant_name": pending_sw.new_restaurant_name,
                            "old_cart_summary": pending_sw.old_cart_summary,
                            "expires_at": pending_sw.expires_at,
                            "requires_high_value_approval": False,
                            "requires_default_budget_approval": False,
                            "message": consent_msg,
                        },
                    )
                    return {
                        "conversation_memory": updated_mem,
                        "tool_traces": traces,
                        "read_cache": read_cache,
                        "tool_steps": steps,
                        "display_mode": "VIEW_CART",
                        "needs_confirmation": True,
                        "assistant_draft": consent_msg,
                        "handled_by_multiturn": True,
                        "stop_reason": "awaiting_confirmation",
                    }
                decision = add_payload.get("decision") if isinstance(add_payload, dict) else None
                alts = (
                    list(decision.get("safe_alternatives") or [])
                    if isinstance(decision, dict)
                    else []
                )
                issues.append(
                    ValidationIssue(
                        tool_name="add_to_cart",
                        code=str(add_code or "ADD_BLOCKED"),
                        message=str(add_payload.get("message", "Could not add dish.")),
                        safe_alternatives=alts,
                    )
                )
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "read_cache": read_cache,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "display_mode": "GUARDRAIL_VIOLATION",
                    "assistant_draft": str(add_payload.get("message", "Could not add dish.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = invalidate_approvals(memory, f"Added {chosen_id} to cart.")
            memory = _memory_from_cart(memory, add_payload)
            if explicit_add.action == "order":
                steps += 1
                prev_err, preview, _ = await _call_and_trace("preview_order", {}, traces)
                if not prev_err:
                    memory = _memory_from_preview(memory, preview)
                    return {
                        "conversation_memory": memory,
                        "cart": add_payload,
                        "order_preview": preview,
                        "tool_traces": traces,
                        "read_cache": read_cache,
                        "tool_steps": steps,
                        "display_mode": "PREVIEW_ORDER",
                        "needs_confirmation": True,
                        "needs_high_value_approval": bool(
                            preview.get("requires_high_value_approval")
                        ),
                        "assistant_draft": render_preview_reply(
                            preview,
                            high_value_threshold=config.high_value_threshold_inr,
                            prefix=f"Added **{chosen_name}** (`{chosen_id}`).",
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "awaiting_confirmation",
                    }
            return {
                "conversation_memory": memory,
                "cart": add_payload,
                "tool_traces": traces,
                "read_cache": read_cache,
                "tool_steps": steps,
                "display_mode": "ADD_TO_CART",
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": render_cart_reply(
                    add_payload,
                    prefix=f"Added **{chosen_name}** (`{chosen_id}`) to your cart.",
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # 4. Deterministic follow-up commands.
        followup = parse_followup_command(user_msg)
        if followup is None:
            return {"conversation_memory": memory, "handled_by_multiturn": False}

        # --- "view cart" ---
        if followup.kind == "view_cart":
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            if is_err:
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "NONE",
                    "assistant_draft": str(cart_data.get("message", "Could not load cart.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            memory = _memory_from_cart(memory, cart_data)
            return {
                "conversation_memory": memory,
                "cart": cart_data,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "VIEW_CART",
                "assistant_draft": render_cart_reply(cart_data),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "clear cart" ---
        if followup.kind == "clear_cart":
            memory = invalidate_approvals(memory, "Cart cleared.")
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("clear_cart", {}, traces)
            if not is_err:
                memory = _memory_from_cart(memory, cart_data)
            return {
                "conversation_memory": memory,
                "cart": cart_data if not is_err else None,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "VIEW_CART",
                "assistant_draft": (
                    "Cleared your cart and invalidated any previous order preview."
                    if not is_err
                    else str(cart_data.get("message", "Could not clear cart."))
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "Change my Dabeli quantity to 25." (Issue 4) ---
        if (
            followup.kind == "update_item_qty"
            and followup.old_term
            and followup.quantity is not None
        ):
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_items = list(cart_data.get("items") or []) if not is_err else []
            target = _find_cart_target_item(cart_items, memory, term=followup.old_term)
            label = followup.old_term.title()
            if target is None:
                if not cart_items:
                    return {
                        "conversation_memory": memory,
                        "cart": cart_data if not is_err else None,
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "display_mode": "NONE",
                        "assistant_draft": (
                            f"Your cart is currently empty, so I could not update **{label}**."
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                summary = render_cart_items_summary(cart_data)
                return {
                    "conversation_memory": _memory_from_cart(memory, cart_data),
                    "cart": cart_data,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "VIEW_CART",
                    "assistant_draft": (
                        f"{label} is not currently in your cart. Your cart contains {summary}. "
                        "Would you like to modify its quantity?"
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            dish_id = str(target["dish_id"])
            dish_name = str(target.get("dish_name", dish_id))
            memory = invalidate_approvals(memory, f"Updated quantity for {dish_id}.")
            steps += 1
            err_mut, new_cart, mut_code = await _call_and_trace(
                "update_cart_item",
                {
                    "dish_id": dish_id,
                    "quantity": followup.quantity,
                    "expected_version": cart_data.get("version"),
                },
                traces,
            )
            if err_mut:
                decision = new_cart.get("decision") if isinstance(new_cart, dict) else None
                issues.append(
                    ValidationIssue(
                        tool_name="update_cart_item",
                        code=str(mut_code or "CART_ERROR"),
                        message=str(new_cart.get("message", "Could not update quantity.")),
                        safe_alternatives=list(decision.get("safe_alternatives") or [])
                        if isinstance(decision, dict)
                        else [],
                    )
                )
                return {
                    "conversation_memory": memory,
                    "cart": cart_data if not is_err else None,
                    "tool_traces": traces,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "display_mode": "GUARDRAIL_VIOLATION",
                    "assistant_draft": str(
                        new_cart.get("message", "Could not update quantity.")
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = _memory_from_cart(memory, new_cart)
            return {
                "conversation_memory": memory,
                "cart": new_cart,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "UPDATE_QUANTITY",
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": render_cart_reply(
                    new_cart,
                    prefix=(
                        f"Updated **{dish_name}** quantity to **{followup.quantity}** "
                        "and cleared any previous approval."
                    ),
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "remove Dabeli from cart" ---
        if followup.kind == "remove_item" and followup.old_term:
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_items = list(cart_data.get("items") or []) if not is_err else []
            target = _find_cart_target_item(cart_items, memory, term=followup.old_term)
            label = followup.old_term.title()
            if target is None:
                if not cart_items:
                    return {
                        "conversation_memory": memory,
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "display_mode": "NONE",
                        "assistant_draft": f"Your cart is empty — **{label}** is not in it.",
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                summary = render_cart_items_summary(cart_data)
                return {
                    "conversation_memory": _memory_from_cart(memory, cart_data),
                    "cart": cart_data,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "VIEW_CART",
                    "assistant_draft": (
                        f"{label} is not currently in your cart. Your cart contains {summary}. "
                        "Would you like to remove one of those instead?"
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            dish_id = str(target["dish_id"])
            dish_name = str(target.get("dish_name", dish_id))
            memory = invalidate_approvals(memory, f"Removed {dish_id}.")
            steps += 1
            _err_rm, new_cart, _ = await _call_and_trace(
                "remove_from_cart",
                {"dish_id": dish_id},
                traces,
            )
            memory = _memory_from_cart(memory, new_cart)
            return {
                "conversation_memory": memory,
                "cart": new_cart,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "VIEW_CART",
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": render_cart_reply(
                    new_cart,
                    prefix=f"Removed **{dish_name}** from your cart and cleared previous approval.",
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "Add the cheapest one" / "Add the first one" / "Order highest-rated" (Issue 2) ---
        if followup.kind == "select_recommendation" and followup.selector:
            chosen = resolve_recommendation_reference(
                memory.last_recommended_dishes,
                followup.selector,
            )
            if chosen is None:
                if not memory.last_recommended_dishes:
                    return _build_clarify_result(
                        "Which dish or restaurant would you like me to choose from?",
                        memory,
                    )
                names = ", ".join(
                    f"{d.get('display_order', i + 1)}. {d.get('dish_name') or d.get('name')}"
                    for i, d in enumerate(memory.last_recommended_dishes[:5])
                )
                return _build_clarify_result(
                    f"Which option should I add ({names})?",
                    memory,
                )

            dish_id = str(chosen.get("dish_id") or chosen.get("id") or "")
            dish_name = str(chosen.get("dish_name") or chosen.get("name") or dish_id)
            qty = int(followup.quantity or 1)
            add_args = _enforce_constraints_on_tool_args(
                "add_to_cart",
                {"dish_id": dish_id, "quantity": qty},
                merged,
            )
            steps += 1
            add_err, add_payload, add_code = await _call_and_trace(
                "add_to_cart",
                add_args,
                traces,
            )
            if add_err:
                if add_code == "RESTAURANT_MISMATCH" or bool(
                    add_payload.get("requires_restaurant_switch_approval")
                ):
                    pending_sw, consent_msg = _extract_switch_pending_action(
                        add_payload,
                        requested_dish_id=dish_id,
                        requested_qty=qty,
                        conversation_id=state.get("conversation_id"),
                    )
                    updated_mem = memory.model_copy(
                        update={
                            "pending_action": pending_sw,
                            "confirmation_status": "awaiting_restaurant_switch",
                        }
                    )
                    await _emit(
                        "confirmation_required",
                        {
                            "confirmation_status": "awaiting_restaurant_switch",
                            "dish_id": pending_sw.dish_id,
                            "dish_name": pending_sw.dish_name,
                            "quantity": pending_sw.quantity,
                            "cart_version": pending_sw.cart_version,
                            "active_restaurant_name": pending_sw.active_restaurant_name,
                            "new_restaurant_name": pending_sw.new_restaurant_name,
                            "old_cart_summary": pending_sw.old_cart_summary,
                            "expires_at": pending_sw.expires_at,
                            "requires_high_value_approval": False,
                            "requires_default_budget_approval": False,
                            "message": consent_msg,
                        },
                    )
                    return {
                        "conversation_memory": updated_mem,
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "display_mode": "VIEW_CART",
                        "needs_confirmation": True,
                        "assistant_draft": consent_msg,
                        "handled_by_multiturn": True,
                        "stop_reason": "awaiting_confirmation",
                    }
                decision = add_payload.get("decision") if isinstance(add_payload, dict) else None
                alts = (
                    list(decision.get("safe_alternatives") or [])
                    if isinstance(decision, dict)
                    else []
                )
                issues.append(
                    ValidationIssue(
                        tool_name="add_to_cart",
                        code=str(add_code or "ADD_BLOCKED"),
                        message=str(add_payload.get("message", "Could not add dish.")),
                        safe_alternatives=alts,
                    )
                )
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "display_mode": "GUARDRAIL_VIOLATION",
                    "assistant_draft": str(add_payload.get("message", "Could not add dish.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = invalidate_approvals(memory, f"Added {dish_id} to cart.")
            memory = _memory_from_cart(memory, add_payload)
            if followup.action == "order":
                steps += 1
                prev_err, preview, _ = await _call_and_trace("preview_order", {}, traces)
                if not prev_err:
                    memory = _memory_from_preview(memory, preview)
                    return {
                        "conversation_memory": memory,
                        "cart": add_payload,
                        "order_preview": preview,
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "display_mode": "PREVIEW_ORDER",
                        "needs_confirmation": True,
                        "needs_high_value_approval": bool(
                            preview.get("requires_high_value_approval")
                        ),
                        "assistant_draft": render_preview_reply(
                            preview,
                            high_value_threshold=config.high_value_threshold_inr,
                            prefix=f"Added **{dish_name}** (`{dish_id}`).",
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "awaiting_confirmation",
                    }
            return {
                "conversation_memory": memory,
                "cart": add_payload,
                "tool_traces": traces,
                "tool_steps": steps,
                "display_mode": "ADD_TO_CART",
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": render_cart_reply(
                    add_payload,
                    prefix=f"Added **{dish_name}** (`{dish_id}`) to your cart.",
                ),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "show similar options" / "show cheaper ones" (Issue 2) ---
        if followup.kind in {"show_similar", "show_cheaper"}:
            saved_filters = dict(memory.last_search_constraints or {})
            search_args: dict[str, Any] = {
                "city": saved_filters.get("city") or merged.city,
                "limit": int(saved_filters.get("limit") or 5),
                "sort_by": "price_asc" if followup.kind == "show_cheaper" else "rating_desc",
            }
            for key in (
                "cuisine",
                "dish_name",
                "diet",
                "jain_friendly",
                "exclude_allergens",
                "min_spice",
                "max_spice",
                "max_eta_minutes",
                "max_price",
            ):
                if saved_filters.get(key) is not None and key not in search_args:
                    search_args[key] = saved_filters[key]
            if followup.kind == "show_cheaper" and memory.last_recommended_dishes:
                ref_prices = [
                    int(d.get("price") or 0)
                    for d in memory.last_recommended_dishes
                    if int(d.get("price") or 0) > 0
                ]
                if ref_prices:
                    cheaper_cap = (
                        max(1, min(ref_prices) - 1)
                        if len(ref_prices) == 1
                        else max(ref_prices) - 1
                    )
                    existing_cap = search_args.get("max_price")
                    search_args["max_price"] = (
                        min(int(existing_cap), cheaper_cap)
                        if existing_cap is not None
                        else cheaper_cap
                    )
            search_args = _enforce_constraints_on_tool_args(
                "search_restaurants",
                search_args,
                merged,
            )
            steps += 1
            s_err, s_payload, _ = await _call_and_trace("search_restaurants", search_args, traces)
            if s_err:
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "NONE",
                    "assistant_draft": str(s_payload.get("message", "Search failed.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            safe_dishes = filter_dishes_against_constraints(
                list(s_payload.get("dishes") or []),
                merged,
            )
            canonical = build_canonical_recommendations(
                safe_dishes,
                sort_by=str(search_args.get("sort_by") or "recommended"),
                top_k=int(search_args.get("limit") or 5),
            )
            if not canonical:
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "display_mode": "NONE",
                    "assistant_draft": render_zero_results_reply(
                        merged,
                        requested_hint=(
                            "cheaper options"
                            if followup.kind == "show_cheaper"
                            else "similar options"
                        ),
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            updated_mem = memory.model_copy(
                update={
                    "last_recommended_dishes": canonical,
                    "last_search_constraints": search_args,
                }
            )
            heading = (
                "Here are cheaper safe matching options:"
                if followup.kind == "show_cheaper"
                else "Here are similar safe matching options:"
            )
            return {
                "conversation_memory": updated_mem,
                "recommendations": canonical,
                "display_dishes": canonical,
                "display_restaurants": [],
                "display_mode": "RECOMMENDATION",
                "tool_traces": traces,
                "tool_steps": steps,
                "assistant_draft": render_recommendations_reply(canonical, heading=heading),
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "make it two" ---
        if followup.kind == "make_it_qty" and followup.quantity is not None:
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_items = list(cart_data.get("items") or []) if not is_err else []
            target = _find_cart_target_item(cart_items, memory)

            if target is not None:
                dish_id = str(target["dish_id"])
                tool_name = "update_cart_item"
            elif memory.last_selected_dish_id:
                dish_id = memory.last_selected_dish_id
                tool_name = "add_to_cart"
            else:
                return _build_clarify_result(
                    f"Which dish would you like to order {followup.quantity} of?",
                    memory,
                )

            memory = invalidate_approvals(memory, "Quantity updated.")
            steps += 1
            err_mut, new_cart, mut_code = await _call_and_trace(
                tool_name,
                {"dish_id": dish_id, "quantity": followup.quantity},
                traces,
            )
            if err_mut:
                decision = new_cart.get("decision") if isinstance(new_cart, dict) else None
                issues.append(
                    ValidationIssue(
                        tool_name=tool_name,
                        code=str(mut_code or "CART_ERROR"),
                        message=str(new_cart.get("message", "Could not update quantity.")),
                        safe_alternatives=list(decision.get("safe_alternatives") or [])
                        if isinstance(decision, dict)
                        else [],
                    )
                )
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "assistant_draft": str(new_cart.get("message", "Could not update quantity.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = _memory_from_cart(memory, new_cart)
            steps += 1
            err_prev, preview, _ = await _call_and_trace("preview_order", {}, traces)
            if err_prev:
                return {
                    "conversation_memory": memory,
                    "cart": new_cart,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "assistant_draft": str(preview.get("message", "Updated your cart.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = _memory_from_preview(memory, preview)
            return {
                "conversation_memory": memory,
                "cart": new_cart,
                "order_preview": preview,
                "tool_traces": traces,
                "tool_steps": steps,
                "needs_confirmation": True,
                "needs_high_value_approval": bool(preview.get("requires_high_value_approval")),
                "assistant_draft": (
                    "Updated quantity and cleared any previous approval. "
                    + _format_preview_message(
                        preview,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
                ),
                "handled_by_multiturn": True,
                "stop_reason": "awaiting_confirmation",
            }

        # --- "remove that" ---
        if followup.kind == "remove_that":
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_items = list(cart_data.get("items") or []) if not is_err else []
            target = _find_cart_target_item(cart_items, memory)
            if target is None:
                if not cart_items:
                    return {
                        "conversation_memory": invalidate_approvals(memory, "Cart is empty."),
                        "tool_traces": traces,
                        "tool_steps": steps,
                        "assistant_draft": "Your cart is already empty — nothing to remove.",
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                names = ", ".join(str(it.get("dish_name")) for it in cart_items[:3])
                return _build_clarify_result(
                    f"Which item should I remove from your cart ({names})?",
                    memory,
                )

            dish_id = str(target["dish_id"])
            dish_name = str(target.get("dish_name", dish_id))
            memory = invalidate_approvals(memory, f"Removed {dish_id}.")
            steps += 1
            _err_rm, new_cart, _ = await _call_and_trace(
                "remove_from_cart",
                {"dish_id": dish_id},
                traces,
            )
            memory = _memory_from_cart(memory, new_cart)
            if new_cart.get("items"):
                reply = (
                    f"Removed {dish_name} from your cart and cleared previous approval. "
                    f"Updated cart total: Rs {new_cart.get('total_amount', 0)}."
                )
            else:
                reply = f"Removed {dish_name}. Your cart is now empty."
            return {
                "conversation_memory": memory,
                "cart": new_cart,
                "tool_traces": traces,
                "tool_steps": steps,
                "needs_confirmation": False,
                "needs_high_value_approval": False,
                "assistant_draft": reply,
                "handled_by_multiturn": True,
                "stop_reason": "final_text",
            }

        # --- "swap paneer for something less spicy" ---
        if followup.kind == "swap_item":
            steps += 1
            is_err, cart_data, _ = await _call_and_trace("view_cart", {}, traces)
            cart_items = list(cart_data.get("items") or []) if not is_err else []
            target = _find_cart_target_item(cart_items, memory, term=followup.old_term)
            if target is None:
                if not cart_items:
                    return _build_clarify_result(
                        "Your cart is empty right now — which dish would you like to add?",
                        memory,
                    )
                names = ", ".join(str(it.get("dish_name")) for it in cart_items[:3])
                return _build_clarify_result(
                    f"Which item in your cart ({names}) would you like me to swap?",
                    memory,
                )

            rest_id = str(target["restaurant_id"])
            old_dish_id = str(target["dish_id"])
            old_name = str(target.get("dish_name", old_dish_id))
            old_qty = int(target.get("quantity", 1))

            steps += 1
            menu_err, menu_data, _ = await _call_and_trace(
                "get_menu",
                {"restaurant_id": rest_id},
                traces,
            )
            menu_dishes = list(menu_data.get("dishes") or []) if not menu_err else []
            replacement = pick_swap_replacement(
                menu_dishes,
                old_item=target,
                constraints=merged,
                target_term=followup.target_term,
                prefer_less_spicy=followup.prefer_less_spicy,
                prefer_more_spicy=followup.prefer_more_spicy,
            )
            if replacement is None:
                return _build_clarify_result(
                    f"I couldn't find a safe matching substitute for {old_name} at this "
                    "restaurant — would you like to switch to another restaurant?",
                    memory,
                )

            new_dish_id = str(replacement["id"])
            new_name = str(replacement["name"])
            memory = invalidate_approvals(memory, f"Swapped {old_dish_id} for {new_dish_id}.")
            steps += 1
            rep_err, new_cart, rep_code = await _call_and_trace(
                "replace_cart_item",
                {"old_dish_id": old_dish_id, "new_dish_id": new_dish_id, "quantity": old_qty},
                traces,
            )
            if rep_err:
                issues.append(
                    ValidationIssue(
                        tool_name="replace_cart_item",
                        code=str(rep_code or "SWAP_ERROR"),
                        message=str(new_cart.get("message", "Could not swap item.")),
                    )
                )
                return {
                    "conversation_memory": memory,
                    "tool_traces": traces,
                    "validation_issues": issues,
                    "tool_steps": steps,
                    "assistant_draft": str(new_cart.get("message", "Could not swap item.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = _memory_from_cart(memory, new_cart)
            steps += 1
            prev_err, preview, _ = await _call_and_trace("preview_order", {}, traces)
            if prev_err:
                return {
                    "conversation_memory": memory,
                    "cart": new_cart,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "assistant_draft": (
                        f"Swapped {old_name} for {new_name} (spice {replacement['spice_level']})."
                    ),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }

            memory = _memory_from_preview(memory, preview)
            return {
                "conversation_memory": memory,
                "cart": new_cart,
                "order_preview": preview,
                "tool_traces": traces,
                "tool_steps": steps,
                "needs_confirmation": True,
                "needs_high_value_approval": bool(preview.get("requires_high_value_approval")),
                "assistant_draft": (
                    f"Swapped {old_name} for {new_name} (spice {replacement['spice_level']}/5) "
                    "and cleared previous approval. "
                    + _format_preview_message(
                        preview,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
                ),
                "handled_by_multiturn": True,
                "stop_reason": "awaiting_confirmation",
            }

        # --- "same as last time" ---
        if followup.kind == "same_as_last_time":
            last_order = await remote_client.get_last_order() or memory.last_order_summary
            if not last_order or not (last_order.get("items") or []):
                return _build_clarify_result(
                    "I don't see a previous order yet — what dish would you like to order?",
                    memory,
                )

            memory = invalidate_approvals(memory, "Reordering previous order.")
            steps += 1
            await _call_and_trace("clear_cart", {}, traces)
            latest_cart: dict[str, Any] | None = None
            for prev_item in last_order.get("items") or []:
                steps += 1
                add_err, add_payload, add_code = await _call_and_trace(
                    "add_to_cart",
                    {
                        "dish_id": str(prev_item["dish_id"]),
                        "quantity": int(prev_item.get("quantity", 1)),
                    },
                    traces,
                )
                if add_err:
                    decision = (
                        add_payload.get("decision") if isinstance(add_payload, dict) else None
                    )
                    issues.append(
                        ValidationIssue(
                            tool_name="add_to_cart",
                            code=str(add_code or "REORDER_BLOCKED"),
                            message=str(add_payload.get("message", "Item unavailable.")),
                            safe_alternatives=list(decision.get("safe_alternatives") or [])
                            if isinstance(decision, dict)
                            else [],
                        )
                    )
                    return {
                        "conversation_memory": memory,
                        "tool_traces": traces,
                        "validation_issues": issues,
                        "tool_steps": steps,
                        "assistant_draft": (
                            f"I couldn't repeat your last order: {add_payload.get('message')}"
                        ),
                        "handled_by_multiturn": True,
                        "stop_reason": "final_text",
                    }
                latest_cart = add_payload
                memory = _memory_from_cart(memory, add_payload)

            steps += 1
            prev_err, preview, _ = await _call_and_trace("preview_order", {}, traces)
            if prev_err:
                return {
                    "conversation_memory": memory,
                    "cart": latest_cart,
                    "tool_traces": traces,
                    "tool_steps": steps,
                    "assistant_draft": str(preview.get("message", "Unable to preview reorder.")),
                    "handled_by_multiturn": True,
                    "stop_reason": "final_text",
                }
            memory = _memory_from_preview(memory, preview)
            return {
                "conversation_memory": memory,
                "cart": latest_cart,
                "order_preview": preview,
                "tool_traces": traces,
                "tool_steps": steps,
                "needs_confirmation": True,
                "needs_high_value_approval": bool(preview.get("requires_high_value_approval")),
                "assistant_draft": (
                    "Added your previous order back to the cart. "
                    + _format_preview_message(
                        preview,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
                ),
                "handled_by_multiturn": True,
                "stop_reason": "awaiting_confirmation",
            }

        return {"conversation_memory": memory, "handled_by_multiturn": False}

    async def select_tools_node(state: GenieAgentState) -> dict[str, Any]:
        if state.get("stop_reason") == "clarify":
            return {"pending_tool_calls": []}

        if int(state.get("tool_steps") or 0) >= config.max_tool_steps:
            return {
                "pending_tool_calls": [],
                "loop_limit_reached": True,
                "stop_reason": "max_tool_steps",
            }

        usage = state.get("token_usage") or TokenUsage()
        resp = await llm_client.complete(
            state["llm_messages"],
            tools=state["mcp_tools"],
            response_json=False,
        )
        usage = usage.add(resp.usage)

        if not resp.tool_calls:
            out: dict[str, Any] = {
                "pending_tool_calls": [],
                "assistant_draft": resp.text,
                "token_usage": usage,
                "stop_reason": "final_text",
            }
            if resp.provider in {"gemini", "groq"}:
                out["provider"] = resp.provider
                out["model"] = resp.model
            return out

        updated_messages = [
            *state["llm_messages"],
            LLMMessage(role="assistant", content=resp.text, tool_calls=resp.tool_calls),
        ]
        out_tc: dict[str, Any] = {
            "llm_messages": updated_messages,
            "pending_tool_calls": resp.tool_calls,
            "token_usage": usage,
            "assistant_draft": resp.text,
        }
        if resp.provider in {"gemini", "groq"}:
            out_tc["provider"] = resp.provider
            out_tc["model"] = resp.model
        return out_tc

    async def execute_tools_node(state: GenieAgentState) -> dict[str, Any]:
        available_names = {t.name for t in state["mcp_tools"]}
        traces = list(state.get("tool_traces") or [])
        llm_messages = list(state["llm_messages"])
        read_cache = dict(state.get("read_cache") or {})
        duplicate_read_hits = int(state.get("duplicate_read_hits") or 0)
        latest_results: list[dict[str, Any]] = []
        steps = int(state.get("tool_steps") or 0)
        stop_reason: str | None = state.get("stop_reason")
        loop_limit_reached = bool(state.get("loop_limit_reached", False))
        memory = state["conversation_memory"]
        calls = list(state.get("pending_tool_calls") or [])
        cache_hits_this_batch = 0

        for call in calls:
            if steps >= config.max_tool_steps:
                loop_limit_reached = True
                stop_reason = "max_tool_steps"
                break

            clean_args = _enforce_constraints_on_tool_args(
                call.name,
                call.arguments,
                state.get("merged_constraints"),
            )

            # Hard agent-side gate: never allow LLM to auto-replace cart across restaurants.
            if call.name in {"add_to_cart", "replace_cart_item"} and bool(
                clean_args.get("confirm_switch_restaurant")
            ):
                target_dish_id = str(
                    clean_args.get("dish_id") or clean_args.get("new_dish_id") or ""
                )
                pending_sw = memory.pending_action
                approved_switch = (
                    memory.confirmation_status == "awaiting_restaurant_switch"
                    and pending_sw is not None
                    and pending_sw.action_type == "confirm_switch_restaurant"
                    and not pending_sw.used
                    and not is_pending_action_expired(pending_sw)
                    and pending_sw.dish_id == target_dish_id
                )
                if not approved_switch:
                    clean_args["confirm_switch_restaurant"] = False

            # Defense-in-depth: validate add_to_cart / replace_cart_item dish_id against
            # explicit dish/restaurant names from the latest user turn (blocks stale IDs).
            if call.name in {"add_to_cart", "replace_cart_item"}:
                id_key = "dish_id" if call.name == "add_to_cart" else "new_dish_id"
                proposed_id = str(clean_args.get(id_key) or "")
                intent_obj = state.get("intent")
                explicit_req = parse_explicit_add_request(state.get("user_message") or "")
                want_dish = (
                    explicit_req.dish_name
                    if explicit_req is not None
                    else (
                        intent_obj.dish_name
                        if intent_obj is not None
                        and intent_obj.action_intent == "ADD_TO_CART"
                        and not intent_obj.dish_id
                        else None
                    )
                )
                want_rest = (
                    explicit_req.restaurant_name
                    if explicit_req is not None
                    else (
                        intent_obj.restaurant_name
                        if intent_obj is not None
                        and intent_obj.action_intent == "ADD_TO_CART"
                        and not intent_obj.dish_id
                        else None
                    )
                )
                if want_dish or want_rest:
                    known_by_id: dict[str, dict[str, Any]] = {}
                    for rec in memory.last_recommended_dishes:
                        rid = str(rec.get("dish_id") or rec.get("id") or "")
                        if rid:
                            known_by_id[rid] = rec
                    for cached_val in read_cache.values():
                        for d_obj in cached_val.get("dishes") or []:
                            if isinstance(d_obj, dict):
                                did = str(d_obj.get("id") or d_obj.get("dish_id") or "")
                                if did:
                                    merged_d = dict(d_obj)
                                    if (
                                        "restaurant" not in merged_d
                                        and isinstance(cached_val.get("restaurant"), dict)
                                    ):
                                        merged_d["restaurant"] = cached_val["restaurant"]
                                    known_by_id[did] = merged_d

                    known = known_by_id.get(proposed_id)
                    conflict = known is None or not dish_matches_explicit_request(
                        known,
                        dish_name=want_dish,
                        restaurant_name=want_rest,
                    )
                    if conflict and want_dish:
                        res_stat, res_dish, res_cands, used_s = (
                            await _resolve_explicit_dish_and_restaurant(
                                dish_name=want_dish,
                                restaurant_name=want_rest,
                                merged=state["merged_constraints"],
                                memory=memory,
                                traces=traces,
                                read_cache=read_cache,
                            )
                        )
                        steps += used_s
                        resolved_id = (
                            str(res_dish.get("id") or res_dish.get("dish_id") or "")
                            if res_dish is not None
                            else ""
                        )
                        if res_stat == "resolved" and resolved_id and resolved_id != proposed_id:
                            traces.append(
                                ToolCallTrace(
                                    tool_name=call.name,
                                    arguments=dict(clean_args),
                                    status="blocked",
                                    error_code="EXPLICIT_REQUEST_MISMATCH",
                                    summary=(
                                        f"Rejected conflicting dish_id {proposed_id}; "
                                        f"resolved {want_dish}"
                                        f"{f' from {want_rest}' if want_rest else ''} "
                                        f"to {resolved_id}."
                                    ),
                                )
                            )
                            clean_args[id_key] = resolved_id
                        elif res_stat != "resolved":
                            err_msg = (
                                f"Could not uniquely match {want_dish}"
                                f"{f' from {want_rest}' if want_rest else ''}. "
                                + (
                                    "Options: "
                                    + ", ".join(
                                        f"{c.get('name')} "
                                        f"({(c.get('restaurant') or {}).get('name', '')}, "
                                        f"₹{c.get('price')})"
                                        for c in res_cands[:4]
                                    )
                                    if res_cands
                                    else "No matching item found."
                                )
                            )
                            err_payload = {
                                "ok": False,
                                "code": "EXPLICIT_REQUEST_MISMATCH",
                                "message": err_msg,
                            }
                            traces.append(
                                ToolCallTrace(
                                    tool_name=call.name,
                                    arguments=dict(clean_args),
                                    status="blocked",
                                    error_code="EXPLICIT_REQUEST_MISMATCH",
                                    summary=err_msg,
                                )
                            )
                            llm_messages.append(
                                LLMMessage(
                                    role="tool",
                                    tool_call_id=call.id,
                                    tool_name=call.name,
                                    content=json.dumps(err_payload),
                                )
                            )
                            latest_results.append(
                                {
                                    "tool_name": call.name,
                                    "arguments": clean_args,
                                    "is_error": True,
                                    "error_code": "EXPLICIT_REQUEST_MISMATCH",
                                    "payload": err_payload,
                                    "blocked": True,
                                }
                            )
                            if res_stat == "ambiguous":
                                stop_reason = "clarify"
                            continue

            # Issue 6: Deduplicate identical read-only tool calls within the same turn.
            if call.name in _READ_ONLY_TOOLS:
                cache_key = _normalize_read_cache_key(call.name, clean_args)
                if cache_key in read_cache:
                    cache_hits_this_batch += 1
                    cached_payload = read_cache[cache_key]
                    cached_summary = (
                        "[cached] " + _summarize_tool_payload(call.name, False, cached_payload)
                    )
                    traces.append(
                        ToolCallTrace(
                            tool_name=call.name,
                            arguments=clean_args,
                            status="ok",
                            latency_ms=0,
                            summary=cached_summary,
                        )
                    )
                    llm_messages.append(
                        LLMMessage(
                            role="tool",
                            tool_call_id=call.id,
                            tool_name=call.name,
                            content=json.dumps(cached_payload),
                        )
                    )
                    latest_results.append(
                        {
                            "tool_name": call.name,
                            "arguments": clean_args,
                            "is_error": False,
                            "error_code": None,
                            "payload": cached_payload,
                            "blocked": False,
                            "cached": True,
                        }
                    )
                    continue

            steps += 1

            # Hard agent-side gate: never call place_order without explicit approval
            # (and separate high-value approval when required).
            if call.name == "place_order":
                explicit_ok = bool(state.get("explicit_order_confirmation", False))
                needs_hv = bool(
                    memory.pending_action and memory.pending_action.requires_high_value_approval
                )
                if not explicit_ok:
                    err_payload = {
                        "ok": False,
                        "code": "CONFIRMATION_REQUIRED_FROM_USER",
                        "message": (
                            "Cannot call place_order without explicit user confirmation "
                            "after showing preview_order."
                        ),
                    }
                    traces.append(
                        ToolCallTrace(
                            tool_name=call.name,
                            arguments=clean_args,
                            status="blocked",
                            error_code="CONFIRMATION_REQUIRED_FROM_USER",
                            summary=err_payload["message"],
                        )
                    )
                    llm_messages.append(
                        LLMMessage(
                            role="tool",
                            tool_call_id=call.id,
                            tool_name=call.name,
                            content=json.dumps(err_payload),
                        )
                    )
                    latest_results.append(
                        {
                            "tool_name": call.name,
                            "arguments": clean_args,
                            "is_error": True,
                            "error_code": "CONFIRMATION_REQUIRED_FROM_USER",
                            "payload": err_payload,
                            "blocked": True,
                        }
                    )
                    stop_reason = "awaiting_confirmation"
                    continue
                if needs_hv and not memory.high_value_approved:
                    err_payload = {
                        "ok": False,
                        "code": "HIGH_VALUE_APPROVAL_REQUIRED",
                        "message": (
                            "Separate additional approval is required for orders above "
                            f"Rs {config.high_value_threshold_inr}."
                        ),
                    }
                    traces.append(
                        ToolCallTrace(
                            tool_name=call.name,
                            arguments=clean_args,
                            status="blocked",
                            error_code="HIGH_VALUE_APPROVAL_REQUIRED",
                            summary=err_payload["message"],
                        )
                    )
                    latest_results.append(
                        {
                            "tool_name": call.name,
                            "arguments": clean_args,
                            "is_error": True,
                            "error_code": "HIGH_VALUE_APPROVAL_REQUIRED",
                            "payload": err_payload,
                            "blocked": True,
                        }
                    )
                    stop_reason = "awaiting_confirmation"
                    continue

            if call.name not in available_names:
                err_payload = {
                    "ok": False,
                    "code": "UNKNOWN_TOOL",
                    "message": f"Tool {call.name!r} is not exposed by the MCP server.",
                }
                traces.append(
                    ToolCallTrace(
                        tool_name=call.name,
                        arguments=clean_args,
                        status="blocked",
                        error_code="UNKNOWN_TOOL",
                        summary=err_payload["message"],
                    )
                )
                latest_results.append(
                    {
                        "tool_name": call.name,
                        "arguments": clean_args,
                        "is_error": True,
                        "error_code": "UNKNOWN_TOOL",
                        "payload": err_payload,
                        "blocked": True,
                    }
                )
                continue

            await _emit(
                "tool_start",
                {
                    "tool_name": call.name,
                    "arguments": clean_args,
                    "summary": _tool_start_summary(call.name, clean_args),
                },
            )
            result = await remote_client.call_tool(call.name, clean_args)
            safe_payload = strip_untrusted_fields(result.payload)
            if not result.is_error:
                if call.name in _READ_ONLY_TOOLS:
                    read_cache[_normalize_read_cache_key(call.name, clean_args)] = safe_payload
                elif call.name in _CART_MUTATING_TOOLS or call.name == "place_order":
                    for rk in list(read_cache):
                        if rk.startswith("view_cart:"):
                            read_cache.pop(rk, None)
            summary = _summarize_tool_payload(call.name, result.is_error, safe_payload)
            traces.append(
                ToolCallTrace(
                    tool_name=call.name,
                    arguments=clean_args,
                    status="rejected" if result.is_error else "ok",
                    error_code=result.error_code,
                    latency_ms=result.latency_ms,
                    summary=summary,
                )
            )
            await _emit(
                "tool_result",
                {
                    "tool_name": call.name,
                    "status": "rejected" if result.is_error else "ok",
                    "error_code": result.error_code,
                    "latency_ms": result.latency_ms,
                    "summary": summary,
                },
            )
            await _emit_domain_events(call.name, result.is_error, safe_payload)
            llm_messages.append(
                LLMMessage(
                    role="tool",
                    tool_call_id=call.id,
                    tool_name=call.name,
                    content=json.dumps(safe_payload),
                )
            )
            latest_results.append(
                {
                    "tool_name": call.name,
                    "arguments": clean_args,
                    "is_error": result.is_error,
                    "error_code": result.error_code,
                    "payload": safe_payload,
                    "blocked": False,
                }
            )

        if calls and cache_hits_this_batch == len(calls):
            duplicate_read_hits += 1
            if duplicate_read_hits >= 1 and state.get("recommendations"):
                stop_reason = stop_reason or "final_text"

        return {
            "llm_messages": llm_messages,
            "pending_tool_calls": [],
            "latest_tool_results": latest_results,
            "tool_traces": traces,
            "read_cache": read_cache,
            "duplicate_read_hits": duplicate_read_hits,
            "tool_steps": steps,
            "loop_limit_reached": loop_limit_reached,
            "stop_reason": stop_reason,
        }

    async def validate_results_node(state: GenieAgentState) -> dict[str, Any]:
        constraints = state["merged_constraints"]
        memory = state["conversation_memory"]
        issues = list(state.get("validation_issues") or [])
        failed_sigs = set(state.get("failed_signatures") or [])
        recommendations = list(state.get("recommendations") or [])
        display_restaurants = list(state.get("display_restaurants") or [])
        last_sort_by = state.get("last_search_sort_by")
        last_top_k = state.get("last_search_top_k")
        last_search_zero = bool(state.get("last_search_zero_results", False))
        last_cart_mut = state.get("last_cart_mutation_tool")
        view_cart_called = bool(state.get("view_cart_called", False))
        cart = state.get("cart")
        order_preview = state.get("order_preview")
        order = state.get("order")
        needs_confirmation = bool(state.get("needs_confirmation", False))
        needs_hv = bool(state.get("needs_high_value_approval", False))
        stop_reason = state.get("stop_reason")
        assistant_draft = state.get("assistant_draft") or ""
        display_mode: DisplayMode = state.get("display_mode") or "NONE"

        for item in state.get("latest_tool_results") or []:
            tname = item["tool_name"]
            payload = item["payload"]
            args = item["arguments"]
            sig = _canonical_call_signature(tname, args)

            if item["is_error"]:
                err_code = str(item.get("error_code") or "TOOL_ERROR")
                if tname in {"add_to_cart", "replace_cart_item"} and (
                    err_code == "RESTAURANT_MISMATCH"
                    or bool(payload.get("requires_restaurant_switch_approval"))
                ):
                    req_dish_id = str(args.get("dish_id") or args.get("new_dish_id") or "")
                    req_qty = int(args.get("quantity") or 1)
                    pending_sw, consent_msg = _extract_switch_pending_action(
                        payload,
                        requested_dish_id=req_dish_id,
                        requested_qty=req_qty,
                        conversation_id=state.get("conversation_id"),
                    )
                    memory = memory.model_copy(
                        update={
                            "pending_action": pending_sw,
                            "confirmation_status": "awaiting_restaurant_switch",
                        }
                    )
                    await _emit(
                        "confirmation_required",
                        {
                            "confirmation_status": "awaiting_restaurant_switch",
                            "dish_id": pending_sw.dish_id,
                            "dish_name": pending_sw.dish_name,
                            "quantity": pending_sw.quantity,
                            "cart_version": pending_sw.cart_version,
                            "active_restaurant_name": pending_sw.active_restaurant_name,
                            "new_restaurant_name": pending_sw.new_restaurant_name,
                            "old_cart_summary": pending_sw.old_cart_summary,
                            "expires_at": pending_sw.expires_at,
                            "requires_high_value_approval": False,
                            "requires_default_budget_approval": False,
                            "message": consent_msg,
                        },
                    )
                    needs_confirmation = True
                    assistant_draft = consent_msg
                    display_mode = "VIEW_CART"
                    stop_reason = "awaiting_confirmation"
                    continue

                decision = payload.get("decision") if isinstance(payload, dict) else None
                alts = (
                    list(decision.get("safe_alternatives") or [])
                    if isinstance(decision, dict)
                    else []
                )
                issues.append(
                    ValidationIssue(
                        tool_name=tname,
                        code=err_code,
                        message=str(payload.get("message", "Tool rejected request.")),
                        safe_alternatives=alts,
                    )
                )
                if err_code in {
                    "HIGH_VALUE_APPROVAL_REQUIRED",
                    "CONFIRMATION_REQUIRED_FROM_USER",
                }:
                    needs_confirmation = True
                    if err_code == "HIGH_VALUE_APPROVAL_REQUIRED":
                        needs_hv = True
                if sig in failed_sigs:
                    stop_reason = "repeated_failure"
                failed_sigs.add(sig)
                continue

            if tname in {"search_restaurants", "get_menu"}:
                raw_dishes = list(payload.get("dishes") or [])
                safe_dishes = filter_dishes_against_constraints(raw_dishes, constraints)
                eff_sort = str(args.get("sort_by") or last_sort_by or "recommended")
                last_sort_by = eff_sort if eff_sort != "recommended" else last_sort_by
                if safe_dishes:
                    canonical = build_canonical_recommendations(
                        safe_dishes,
                        sort_by=last_sort_by,
                        top_k=last_top_k,
                        default_restaurant=payload.get("restaurant"),
                    )
                    recommendations = canonical
                    display_restaurants = list(payload.get("restaurants") or [])
                    last_search_zero = False
                    mem_updates: dict[str, Any] = {
                        "last_recommended_dishes": canonical[: max(5, last_top_k or 5)],
                    }
                    if tname == "search_restaurants":
                        mem_updates["last_search_constraints"] = {
                            k: v
                            for k, v in args.items()
                            if k
                            in {
                                "city",
                                "cuisine",
                                "dish_name",
                                "diet",
                                "jain_friendly",
                                "exclude_allergens",
                                "min_spice",
                                "max_spice",
                                "max_price",
                                "max_eta_minutes",
                                "sort_by",
                                "limit",
                            }
                            and v is not None
                        }
                    memory = memory.model_copy(update=mem_updates)
                else:
                    last_search_zero = True
            elif tname in _CART_MUTATING_TOOLS:
                cart = payload
                last_cart_mut = tname
                memory = invalidate_approvals(memory, f"Cart changed by {tname}.")
                memory = _memory_from_cart(memory, payload)
                needs_confirmation = False
                needs_hv = False
            elif tname == "view_cart":
                cart = payload
                view_cart_called = True
                memory = _memory_from_cart(memory, payload)
            elif tname == "preview_order":
                order_preview = payload
                memory = _memory_from_preview(memory, payload)
                needs_confirmation = True
                needs_hv = bool(payload.get("requires_high_value_approval", False))
            elif tname == "place_order":
                order = payload
                memory = memory.model_copy(
                    update={
                        "order_approved": False,
                        "high_value_approved": False,
                        "default_budget_approved": False,
                        "last_confirmation_id": None,
                        "pending_action": None,
                        "confirmation_status": "none",
                        "last_order_summary": payload,
                    }
                )
                needs_confirmation = False
                needs_hv = False
            elif tname in {"track_order", "cancel_order"}:
                order = payload

        if int(state.get("tool_steps") or 0) >= config.max_tool_steps:
            stop_reason = stop_reason or "max_tool_steps"

        return {
            "conversation_memory": memory,
            "validation_issues": issues,
            "failed_signatures": sorted(failed_sigs),
            "recommendations": recommendations,
            "display_restaurants": display_restaurants,
            "display_mode": display_mode,
            "last_search_sort_by": last_sort_by,
            "last_search_zero_results": last_search_zero,
            "last_cart_mutation_tool": last_cart_mut,
            "view_cart_called": view_cart_called,
            "cart": cart,
            "order_preview": order_preview,
            "order": order,
            "assistant_draft": assistant_draft,
            "needs_confirmation": needs_confirmation,
            "needs_high_value_approval": needs_hv,
            "loop_limit_reached": bool(
                state.get("loop_limit_reached", False) or stop_reason == "max_tool_steps"
            ),
            "stop_reason": stop_reason,
            "latest_tool_results": [],
        }

    async def generate_response_node(state: GenieAgentState) -> dict[str, Any]:
        draft = (state.get("assistant_draft") or "").strip()
        recs = list(state.get("recommendations") or [])
        cart = state.get("cart")
        preview = state.get("order_preview")
        order = state.get("order")
        issues = list(state.get("validation_issues") or [])
        intent = state.get("intent")
        merged = state.get("merged_constraints")
        profile = state.get("profile")
        last_cart_mut = state.get("last_cart_mutation_tool")
        last_sort_by = state.get("last_search_sort_by")
        last_top_k = state.get("last_search_top_k")

        # Determine intent-aware display_mode (Issue 7).
        display_mode: DisplayMode = state.get("display_mode") or "NONE"
        if display_mode == "NONE" and not state.get("handled_by_multiturn"):
            if order is not None:
                display_mode = "TRACK_ORDER"
            elif preview is not None:
                display_mode = "PREVIEW_ORDER"
            elif issues and last_cart_mut is None and not recs:
                display_mode = "GUARDRAIL_VIOLATION"
            elif issues and last_cart_mut is None and any(
                i.code not in {"UNKNOWN_TOOL"} for i in issues
            ) and not (intent and intent.primary_intent == "recommend"):
                display_mode = "GUARDRAIL_VIOLATION"
            elif last_cart_mut == "update_cart_item":
                display_mode = "UPDATE_QUANTITY"
            elif last_cart_mut in {"add_to_cart", "replace_cart_item"}:
                display_mode = "ADD_TO_CART"
            elif last_cart_mut in {"remove_from_cart", "clear_cart"}:
                display_mode = "VIEW_CART"
            elif state.get("view_cart_called") and not recs:
                display_mode = "VIEW_CART"
            elif recs:
                display_mode = (
                    "RECOMMENDATION"
                    if (
                        (intent and intent.primary_intent == "recommend")
                        or last_top_k is not None
                        or (last_sort_by and last_sort_by != "recommended")
                    )
                    else "SEARCH"
                )

        # Build canonical display_dishes/restaurants matching exact order (Issue 8).
        display_dishes: list[dict[str, Any]] = []
        display_restaurants: list[dict[str, Any]] = []
        if display_mode == "RECOMMENDATION" and recs:
            display_dishes = build_canonical_recommendations(
                recs,
                sort_by=last_sort_by,
                top_k=last_top_k,
            )
            # Never regroup ranked recommendations by restaurant (preserves #1..#K order).
            display_restaurants = []
        elif display_mode == "SEARCH" and recs:
            display_dishes = build_canonical_recommendations(
                recs,
                sort_by=last_sort_by,
                top_k=last_top_k,
            )
            if not last_sort_by or last_sort_by == "recommended":
                display_restaurants = list(state.get("display_restaurants") or [])
        elif display_mode == "GUARDRAIL_VIOLATION":
            alts = [alt for iss in issues for alt in iss.safe_alternatives]
            if alts:
                display_dishes = build_canonical_recommendations(alts, top_k=5)

        # Ground final response against authoritative MCP tool results (Issue 3).
        if state.get("handled_by_multiturn") and draft:
            reply = draft
        elif state.get("stop_reason") == "clarify":
            raw_q = (
                draft
                if draft
                else (
                    intent.clarifying_question
                    if intent and intent.clarifying_question
                    else _synthesize_fallback_reply(
                        state,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
                )
            )
            reply = enforce_single_question(raw_q)
        elif state.get("stop_reason") == "awaiting_confirmation" and (
            state["conversation_memory"].confirmation_status == "awaiting_restaurant_switch"
        ):
            reply = draft
        elif draft:
            grounded, _bad_amounts = validate_response_grounding(
                draft,
                recommendations=display_dishes or recs,
                cart=cart,
                order_preview=preview,
                order=order,
                validation_issues=issues,
                merged_constraints=merged,
                profile=profile,
                high_value_threshold=config.high_value_threshold_inr,
            )
            if not grounded:
                if display_mode == "PREVIEW_ORDER" and preview is not None:
                    reply = render_preview_reply(
                        preview,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
                elif display_mode == "TRACK_ORDER" and order is not None:
                    reply = render_order_status_reply(order)
                elif (
                    display_mode in {"ADD_TO_CART", "UPDATE_QUANTITY", "VIEW_CART"}
                    and cart is not None
                ):
                    reply = render_cart_reply(cart)
                elif display_dishes:
                    reply = render_recommendations_reply(
                        display_dishes,
                        is_alternative=(display_mode == "GUARDRAIL_VIOLATION"),
                    )
                elif state.get("last_search_zero_results"):
                    hint = (intent.dish_name or intent.cuisine or "") if intent else ""
                    reply = render_zero_results_reply(merged, requested_hint=hint)
                else:
                    reply = _synthesize_fallback_reply(
                        state,
                        high_value_threshold=config.high_value_threshold_inr,
                    )
            else:
                reply = draft
        else:
            if display_mode == "PREVIEW_ORDER" and preview is not None:
                reply = render_preview_reply(
                    preview,
                    high_value_threshold=config.high_value_threshold_inr,
                )
            elif display_mode == "TRACK_ORDER" and order is not None:
                reply = render_order_status_reply(order)
            elif (
                display_mode in {"ADD_TO_CART", "UPDATE_QUANTITY", "VIEW_CART"}
                and cart is not None
            ):
                reply = render_cart_reply(cart)
            elif display_dishes and display_mode in {"RECOMMENDATION", "SEARCH"}:
                reply = render_recommendations_reply(display_dishes)
            elif state.get("last_search_zero_results") and not recs and not cart and not preview:
                hint = (intent.dish_name or intent.cuisine or "") if intent else ""
                reply = render_zero_results_reply(merged, requested_hint=hint)
            else:
                reply = _synthesize_fallback_reply(
                    state,
                    high_value_threshold=config.high_value_threshold_inr,
                )

        # Defense-in-depth: never emit user-facing suggestions to relax diet or allergies.
        if merged is not None:
            relax_issues = detect_unsafe_relaxation_suggestion(
                reply,
                diet=merged.effective_diet,
                excluded_allergens=merged.effective_excluded_allergens,
            )
            if relax_issues:
                if display_dishes:
                    reply = render_recommendations_reply(
                        display_dishes,
                        heading=(
                            "Here are permitted alternatives matching your dietary and "
                            "allergen restrictions:"
                        ),
                    )
                else:
                    hint = (intent.dish_name or intent.cuisine or "") if intent else ""
                    reply = render_safe_no_match_reply(merged, requested_hint=hint)
                    display_mode = "GUARDRAIL_VIOLATION"

        # Emit single intent-aware recommendations event strictly for relevant modes (Issue 7).
        if display_mode in {"SEARCH", "RECOMMENDATION", "GUARDRAIL_VIOLATION"} and (
            display_dishes or display_restaurants
        ):
            await _emit(
                "recommendations",
                {
                    "display_mode": display_mode,
                    "dishes": display_dishes[:12],
                    "restaurants": display_restaurants[:10],
                },
            )

        conv_id = state.get("conversation_id")
        memory = state["conversation_memory"]
        if conv_id:
            await remote_client.append_message(conv_id, "user", state["user_message"])
            await remote_client.append_message(
                conv_id,
                "assistant",
                reply,
                tool_calls_json=[t.model_dump(mode="json") for t in state.get("tool_traces") or []],
            )
            await remote_client.save_conversation_state(
                conv_id,
                memory.model_dump(mode="json"),
            )

        return {
            "final_reply": reply,
            "display_mode": display_mode,
            "display_dishes": display_dishes,
            "display_restaurants": display_restaurants,
        }

    def route_after_merge(
        state: GenieAgentState,
    ) -> Literal["resolve_multiturn", "generate_response"]:
        merged = state.get("merged_constraints")
        if merged and detect_explicit_allergen_conflicts(
            state.get("user_message") or "",
            merged.effective_excluded_allergens,
        ):
            return "resolve_multiturn"
        if state.get("stop_reason") == "clarify":
            return "generate_response"
        return "resolve_multiturn"

    def route_after_multiturn(
        state: GenieAgentState,
    ) -> Literal["select_tools", "generate_response"]:
        if state.get("handled_by_multiturn"):
            return "generate_response"
        return "select_tools"

    def route_after_select(
        state: GenieAgentState,
    ) -> Literal["execute_tools", "generate_response"]:
        if state.get("pending_tool_calls"):
            return "execute_tools"
        return "generate_response"

    def route_after_validate(
        state: GenieAgentState,
    ) -> Literal["select_tools", "generate_response"]:
        if state.get("stop_reason") in {
            "max_tool_steps",
            "repeated_failure",
            "awaiting_confirmation",
            "clarify",
            "final_text",
        }:
            return "generate_response"
        return "select_tools"

    graph = StateGraph(GenieAgentState)
    graph.add_node("load_profile", load_profile_node)
    graph.add_node("extract_intent", extract_intent_node)
    graph.add_node("merge_constraints", merge_constraints_node)
    graph.add_node("resolve_multiturn", resolve_multiturn_node)
    graph.add_node("select_tools", select_tools_node)
    graph.add_node("execute_tools", execute_tools_node)
    graph.add_node("validate_results", validate_results_node)
    graph.add_node("generate_response", generate_response_node)

    graph.add_edge(START, "load_profile")
    graph.add_edge("load_profile", "extract_intent")
    graph.add_edge("extract_intent", "merge_constraints")
    graph.add_conditional_edges("merge_constraints", route_after_merge)
    graph.add_conditional_edges("resolve_multiturn", route_after_multiturn)
    graph.add_conditional_edges("select_tools", route_after_select)
    graph.add_edge("execute_tools", "validate_results")
    graph.add_conditional_edges("validate_results", route_after_validate)
    graph.add_edge("generate_response", END)

    return graph.compile()
