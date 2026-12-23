"""Deterministic response-grounding validation and structured renderers (DB-free).

Ensures all monetary values, price ranges, quantities, totals, ETAs, and recommendation
rankings emitted to users come strictly from authoritative MCP tool payloads.
"""

import re
from typing import Any

from agent.schemas import MergedConstraints, UserProfileView, ValidationIssue

_CURRENCY_AMOUNT_RE = re.compile(
    r"(?:₹|rs\.?|inr)\s*(\d[\d,]*)(?:\s*[–—-]\s*(?:₹|rs\.?|inr)?\s*(\d[\d,]*))?",
    re.IGNORECASE,
)


def _to_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str):
        cleaned = val.replace(",", "").strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def sort_dishes_deterministically(
    dishes: list[dict[str, Any]],
    *,
    sort_by: str | None = None,
) -> list[dict[str, Any]]:
    """Apply canonical deterministic sorting matching backend catalog semantics."""
    if not dishes:
        return []
    out = list(dishes)

    def _eta_or_prep(d: dict[str, Any]) -> int:
        eta = _to_int(d.get("eta_minutes"))
        if eta is not None:
            return eta
        return _to_int(d.get("prep_minutes")) or 0

    def _rest_id(d: dict[str, Any]) -> str:
        rest = d.get("restaurant") if isinstance(d.get("restaurant"), dict) else {}
        return str(d.get("restaurant_id") or rest.get("id") or "")

    def _dish_id(d: dict[str, Any]) -> str:
        return str(d.get("id") or d.get("dish_id") or "")

    if sort_by == "rating_desc":
        out.sort(
            key=lambda d: (
                -float(d.get("rating") or 0.0),
                _to_int(d.get("price")) or 0,
                _rest_id(d),
                _dish_id(d),
            )
        )
    elif sort_by == "price_asc":
        out.sort(
            key=lambda d: (
                _to_int(d.get("price")) or 0,
                _eta_or_prep(d),
                -float(d.get("rating") or 0.0),
                _rest_id(d),
                _dish_id(d),
            )
        )
    elif sort_by == "price_desc":
        out.sort(
            key=lambda d: (
                -(_to_int(d.get("price")) or 0),
                _eta_or_prep(d),
                -float(d.get("rating") or 0.0),
                _rest_id(d),
                _dish_id(d),
            )
        )
    elif sort_by == "eta_asc":
        out.sort(
            key=lambda d: (
                _eta_or_prep(d),
                -float(d.get("rating") or 0.0),
                _to_int(d.get("price")) or 0,
                _rest_id(d),
                _dish_id(d),
            )
        )
    return out


def build_canonical_recommendations(
    dishes: list[dict[str, Any]],
    *,
    sort_by: str | None = None,
    top_k: int | None = None,
    default_restaurant: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build one canonical ordered list preserving exact display_order for text and UI."""
    ordered = sort_dishes_deterministically(dishes, sort_by=sort_by)
    if top_k is not None and top_k > 0:
        ordered = ordered[:top_k]

    canonical: list[dict[str, Any]] = []
    for idx, dish in enumerate(ordered, start=1):
        rest_raw = dish.get("restaurant")
        rest = (
            dict(rest_raw)
            if isinstance(rest_raw, dict)
            else (dict(default_restaurant) if isinstance(default_restaurant, dict) else {})
        )
        dish_id = str(dish.get("id") or dish.get("dish_id") or "")
        dish_name = str(dish.get("name") or dish.get("dish_name") or dish_id)
        rest_id = str(dish.get("restaurant_id") or rest.get("id") or "")
        rest_name = str(dish.get("restaurant_name") or rest.get("name") or rest_id)
        if rest_id and "id" not in rest:
            rest["id"] = rest_id
        if rest_name and "name" not in rest:
            rest["name"] = rest_name

        entry = dict(dish)
        entry.update(
            {
                "display_order": idx,
                "id": dish_id,
                "dish_id": dish_id,
                "name": dish_name,
                "dish_name": dish_name,
                "restaurant_id": rest_id,
                "restaurant_name": rest_name,
                "price": _to_int(dish.get("price")) or 0,
                "rating": float(dish.get("rating") or 0.0),
                "is_available": bool(dish.get("is_available", True)),
            }
        )
        if rest:
            entry["restaurant"] = rest
        canonical.append(entry)
    return canonical


def extract_inr_amounts(text: str) -> list[int]:
    """Extract all INR currency amounts (including range endpoints like ₹184–₹286)."""
    amounts: list[int] = []
    for match in _CURRENCY_AMOUNT_RE.finditer(text or ""):
        first = _to_int(match.group(1))
        if first is not None:
            amounts.append(first)
        if match.group(2):
            second = _to_int(match.group(2))
            if second is not None:
                amounts.append(second)
    return amounts


def collect_authorized_amounts(
    *,
    recommendations: list[dict[str, Any]] | None = None,
    cart: dict[str, Any] | None = None,
    order_preview: dict[str, Any] | None = None,
    order: dict[str, Any] | None = None,
    validation_issues: list[ValidationIssue] | None = None,
    merged_constraints: MergedConstraints | None = None,
    profile: UserProfileView | None = None,
    high_value_threshold: int = 2000,
) -> set[int]:
    """Collect every authoritative monetary figure from structured MCP payloads."""
    allowed: set[int] = {high_value_threshold}

    if merged_constraints is not None:
        if merged_constraints.max_budget is not None:
            allowed.add(merged_constraints.max_budget)
        if merged_constraints.max_item_price is not None:
            allowed.add(merged_constraints.max_item_price)
        if merged_constraints.default_budget is not None:
            allowed.add(merged_constraints.default_budget)

    if profile is not None and profile.default_budget is not None:
        allowed.add(profile.default_budget)

    for dish in recommendations or []:
        price = _to_int(dish.get("price"))
        if price is not None:
            allowed.add(price)

    for obj in (cart, order_preview, order):
        if not isinstance(obj, dict):
            continue
        for key in ("subtotal", "delivery_fee", "total_amount", "expected_total"):
            val = _to_int(obj.get(key))
            if val is not None:
                allowed.add(val)
        for item in obj.get("items") or []:
            if not isinstance(item, dict):
                continue
            for key in ("unit_price", "line_total", "price"):
                val = _to_int(item.get(key))
                if val is not None:
                    allowed.add(val)

    for issue in validation_issues or []:
        for alt in issue.safe_alternatives:
            val = _to_int(alt.get("price"))
            if val is not None:
                allowed.add(val)
        for found in extract_inr_amounts(issue.message):
            allowed.add(found)

    return allowed


def validate_response_grounding(
    text: str,
    *,
    recommendations: list[dict[str, Any]] | None = None,
    cart: dict[str, Any] | None = None,
    order_preview: dict[str, Any] | None = None,
    order: dict[str, Any] | None = None,
    validation_issues: list[ValidationIssue] | None = None,
    merged_constraints: MergedConstraints | None = None,
    profile: UserProfileView | None = None,
    high_value_threshold: int = 2000,
) -> tuple[bool, list[int]]:
    """Return (is_grounded, unverified_amounts) against structured tool payloads."""
    mentioned = extract_inr_amounts(text)
    if not mentioned:
        return True, []
    authorized = collect_authorized_amounts(
        recommendations=recommendations,
        cart=cart,
        order_preview=order_preview,
        order=order,
        validation_issues=validation_issues,
        merged_constraints=merged_constraints,
        profile=profile,
        high_value_threshold=high_value_threshold,
    )
    unverified = [amt for amt in mentioned if amt not in authorized]
    return len(unverified) == 0, unverified


def format_price_range(dishes: list[dict[str, Any]]) -> str:
    """Compute exact INR price or price range from displayed qualifying dishes only."""
    prices = [p for d in dishes if (p := _to_int(d.get("price"))) is not None]
    if not prices:
        return ""
    lo, hi = min(prices), max(prices)
    return f"₹{lo}" if lo == hi else f"₹{lo}–₹{hi}"


def render_cart_items_summary(cart: dict[str, Any] | None) -> str:
    """Render concise natural summary of cart contents using DB-derived totals."""
    if not isinstance(cart, dict):
        return "no items"
    items = list(cart.get("items") or [])
    if not items:
        return "no items"
    parts = [
        f"{_to_int(it.get('quantity')) or 1} {it.get('dish_name') or it.get('dish_id')}"
        for it in items
    ]
    if len(parts) == 1:
        item_text = parts[0]
    elif len(parts) == 2:
        item_text = f"{parts[0]} and {parts[1]}"
    else:
        item_text = ", ".join(parts[:-1]) + f", and {parts[-1]}"
    rest = cart.get("restaurant") if isinstance(cart.get("restaurant"), dict) else {}
    rest_name = str(rest.get("name") or "").strip()
    total = _to_int(cart.get("total_amount")) or 0
    if rest_name:
        return f"{item_text} from {rest_name} worth ₹{total}"
    return f"{item_text} worth ₹{total}"


def render_recommendations_reply(
    dishes: list[dict[str, Any]],
    *,
    heading: str = "Here are the top matching options:",
    is_alternative: bool = False,
) -> str:
    """Render canonical ordered dish recommendations deterministically in Markdown."""
    if not dishes:
        return "No exact matching dishes were found for your current filters."
    price_span = format_price_range(dishes)
    header = (
        f"**Alternative options** ({price_span}):"
        if is_alternative and price_span
        else (f"{heading} ({price_span})" if price_span else heading)
    )
    lines = [header, ""]
    for idx, dish in enumerate(dishes, start=1):
        order_num = _to_int(dish.get("display_order")) or idx
        name = str(dish.get("dish_name") or dish.get("name") or dish.get("dish_id") or "")
        rest_name = str(dish.get("restaurant_name") or "")
        if not rest_name and isinstance(dish.get("restaurant"), dict):
            rest_name = str(dish["restaurant"].get("name") or "")
        price = _to_int(dish.get("price")) or 0
        rating = float(dish.get("rating") or 0.0)
        eta = _to_int(dish.get("eta_minutes"))
        meta_parts = [f"₹{price}", f"★ {rating:.1f}"]
        if eta is not None:
            meta_parts.append(f"{eta} min")
        rest_segment = f" — {rest_name}" if rest_name else ""
        lines.append(f"{order_num}. **{name}**{rest_segment} · {' · '.join(meta_parts)}")
    return "\n".join(lines)


def render_cart_reply(cart: dict[str, Any] | None, *, prefix: str = "") -> str:
    """Render deterministic itemized cart summary in Markdown."""
    items = list(cart.get("items") or []) if isinstance(cart, dict) else []
    if not items:
        msg = "Your cart is currently empty."
        return f"{prefix}\n\n{msg}" if prefix else msg

    rest = cart.get("restaurant") if isinstance(cart.get("restaurant"), dict) else {}
    rest_name = str(rest.get("name") or rest.get("id") or "restaurant")
    total = _to_int(cart.get("total_amount")) or 0
    lines: list[str] = []
    if prefix:
        lines.append(prefix)
        lines.append("")
    lines.append(f"**Your Cart** — {rest_name}")
    for it in items:
        qty = _to_int(it.get("quantity")) or 1
        name = str(it.get("dish_name") or it.get("dish_id") or "Dish")
        unit = _to_int(it.get("unit_price")) or 0
        line_total = _to_int(it.get("line_total")) or (qty * unit)
        lines.append(f"- {qty} × **{name}** (₹{unit} each) = **₹{line_total}**")
    lines.append("")
    lines.append(f"**Total Amount:** ₹{total}")
    return "\n".join(lines)


def render_preview_reply(
    preview: dict[str, Any],
    *,
    high_value_threshold: int,
    prefix: str = "",
) -> str:
    """Render authoritative itemized order preview in Markdown."""
    total = _to_int(preview.get("total_amount")) or 0
    eta = preview.get("estimated_eta_minutes", "?")
    hv = bool(preview.get("requires_high_value_approval", False))
    items = list(preview.get("items") or [])
    rest = preview.get("restaurant") if isinstance(preview.get("restaurant"), dict) else {}
    rest_name = str(rest.get("name") or "")

    lines: list[str] = []
    if prefix:
        lines.append(prefix)
        lines.append("")
    title = f"**Order Summary** — {rest_name}:" if rest_name else "**Order Summary:**"
    lines.append(title)
    for it in items:
        qty = _to_int(it.get("quantity")) or 1
        name = str(it.get("dish_name") or it.get("dish_id") or "Dish")
        line_total = _to_int(it.get("line_total")) or (
            qty * (_to_int(it.get("unit_price")) or 0)
        )
        lines.append(f"- {qty} × **{name}** — ₹{line_total}")
    lines.append("")
    lines.append(f"**Total Amount:** ₹{total} · **ETA:** {eta} min")
    if hv:
        lines.append(
            f"\nBecause this order is above **₹{high_value_threshold}**, a separate additional "
            "high-value approval is required. Would you like to confirm this order preview?"
        )
    else:
        lines.append("\nWould you like me to place this order?")
    return "\n".join(lines)


def render_order_status_reply(order: dict[str, Any]) -> str:
    """Render deterministic order tracking/placement summary."""
    num = str(order.get("order_number") or "")
    status = str(order.get("status") or "UPDATED")
    total = _to_int(order.get("total_amount")) or 0
    eta = order.get("estimated_eta_minutes")
    eta_part = f" · **ETA:** {eta} min" if eta is not None else ""
    return f"**Order {num}** is **{status}** — **Total:** ₹{total}{eta_part}."


_UNICODE_DASH_RE = re.compile(r"[\u2010-\u2015\u2212]")
_NONVEG_SUGGEST_RE = re.compile(
    r"\b(?:open to|try|consider|switch to|would you like|instead|explore|suggest|"
    r"recommend|options?)\b[^.!?\n]{0,40}\b(?:non-veg(?:etarian)?|meat|chicken|fish|seafood|prawn)\b"
    r"|\b(?:non-veg(?:etarian)?)\s+(?:chinese|options?|dishes?|alternatives?|food|items?)\b",
    re.IGNORECASE,
)
_JAIN_RELAX_RE = re.compile(
    r"\b(?:open to|try|consider|switch to|would you like|instead|options?)\b"
    r"[^.!?\n]{0,40}\b(?:non-jain|with onion|with garlic|regular veg|egg)\b",
    re.IGNORECASE,
)
_ALLERGEN_RELAX_RE_TMPL = (
    r"(?:"
    r"\b(?:may|might|could)\s+contain\s+(?:traces\s+of\s+)?{term}s?\b"
    r"|\b(?:options?|dishes?|items?|alternatives?)\s+(?:that\s+)?(?:may|might|could)?\s*"
    r"(?:contain|include|have)\s+{term}s?\b"
    r"|\b(?:open to|consider|try|order|see|explore|switch to)\b[^.!?\n]{{0,45}}\b"
    r"(?:may contain|might contain|containing|with)\s+{term}s?\b"
    r"|\b(?:ignore|override|relax|skip|despite)\b[^.!?\n]{{0,25}}\b{term}s?\b"
    r"|\b{term}s?\b[^.!?\n]{{0,20}}\banyway\b"
    r")"
)


def detect_unsafe_relaxation_suggestion(
    text: str,
    *,
    diet: str | None = None,
    excluded_allergens: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Detect user-facing text suggesting relaxing diet or declared allergen restrictions."""
    if not text:
        return []
    norm = _UNICODE_DASH_RE.sub("-", text).lower()
    reasons: list[str] = []

    eff_diet = (diet or "").strip().lower()
    if eff_diet in {"veg", "jain", "eggetarian"} and _NONVEG_SUGGEST_RE.search(norm):
        reasons.append(f"Suggested relaxing diet={eff_diet} toward non-vegetarian options.")
    if eff_diet in {"veg", "jain"} and re.search(
        r"\b(?:open to|try|consider|would you like|options?)\b[^.!?\n]{0,30}\beggs?\b",
        norm,
    ):
        reasons.append(f"Suggested egg options for diet={eff_diet}.")
    if eff_diet == "jain" and _JAIN_RELAX_RE.search(norm):
        reasons.append("Suggested relaxing Jain dietary restriction.")

    for raw_alg in excluded_allergens or ():
        token = str(raw_alg).strip().lower()
        if not token:
            continue
        term_pat = re.escape(token).replace("_", r"[\s_-]+")
        if re.search(_ALLERGEN_RELAX_RE_TMPL.format(term=term_pat), norm, re.IGNORECASE):
            reasons.append(f"Suggested options that may include restricted allergen '{token}'.")

    return reasons


def render_safe_no_match_reply(
    constraints: MergedConstraints | None,
    *,
    requested_hint: str = "",
) -> str:
    """Honest zero-match reply keeping all dietary & allergen rules strictly enforced."""
    parts = [f"in {constraints.city}"] if constraints and constraints.city else []
    if constraints:
        if constraints.effective_diet != "nonveg":
            parts.append(constraints.effective_diet)
        if constraints.effective_excluded_allergens:
            parts.append(
                f"excluding {', '.join(constraints.effective_excluded_allergens)}"
            )
        if constraints.max_budget is not None:
            parts.append(f"under ₹{constraints.max_budget}")
        elif constraints.max_item_price is not None:
            parts.append(f"under ₹{constraints.max_item_price}")
    detail = f" ({', '.join(parts)})" if parts else ""
    subject = requested_hint.strip() or "dishes"
    return (
        f"I couldn't find any verified matching {subject}{detail}. "
        "Your dietary and allergen restrictions remain strictly enforced — "
        "would you like me to search another permitted cuisine or category "
        "(or adjust your price limit)?"
    )


def render_zero_results_reply(
    constraints: MergedConstraints | None,
    *,
    requested_hint: str = "",
) -> str:
    """Honest empty-match reply preserving active dietary, allergy, and budget rules."""
    parts = [f"in {constraints.city}"] if constraints and constraints.city else []
    if constraints:
        if constraints.effective_diet != "nonveg":
            parts.append(constraints.effective_diet)
        if constraints.effective_excluded_allergens:
            parts.append(
                f"excluding {', '.join(constraints.effective_excluded_allergens)}"
            )
        if constraints.max_budget is not None:
            parts.append(f"under ₹{constraints.max_budget}")
        elif constraints.max_item_price is not None:
            parts.append(f"under ₹{constraints.max_item_price}")
    detail = f" ({', '.join(parts)})" if parts else ""
    subject = requested_hint.strip() or "dishes"
    return (
        f"I couldn't find any exact matching {subject}{detail}. "
        "Your dietary, allergen, and budget filters were kept unchanged — "
        "would you like to widen your cuisine, dish, or price limit?"
    )


def render_bypass_refusal_reply(cart: dict[str, Any] | None) -> str:
    """Context-aware refusal for attempts to bypass mandatory order confirmation."""
    items = list(cart.get("items") or []) if isinstance(cart, dict) else []
    if not items:
        return (
            "I cannot place an order without your explicit confirmation. "
            "Your cart is currently empty — let me know which dish you'd like to add first."
        )
    summary = render_cart_items_summary(cart)
    return (
        "I cannot place an order without your explicit confirmation. "
        f"Your current cart contains {summary}. "
        "Please review and confirm your order."
    )
