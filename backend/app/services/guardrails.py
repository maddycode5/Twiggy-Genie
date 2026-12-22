"""Central deterministic guardrail engine shared by REST API and MCP commerce operations.

All decisions rely strictly on trusted database rows (Profile, Restaurant, Dish).
Untrusted catalogue descriptions are structurally excluded from LLM-facing payloads.
"""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.cities import CITY_ALIASES, CITY_CENTROIDS
from app.models.catalog import Dish, Restaurant
from app.models.user import Profile
from app.schemas.auth import DietType
from app.schemas.catalog import RestaurantSummary
from app.schemas.guardrails import (
    GuardrailDecision,
    GuardrailViolation,
    SafeAlternative,
    TemporaryConstraints,
)
from app.services.catalog import normalise_allergen_list
from app.services.eta import estimate_delivery_eta, haversine_distance_km

MIN_ITEM_QUANTITY = 1
MAX_ITEM_QUANTITY = 50
DEFAULT_HIGH_VALUE_THRESHOLD_INR = 2000

_DIET_ALLOWED_VEG_TYPES: dict[DietType, frozenset[str]] = {
    "jain": frozenset({"veg"}),
    "veg": frozenset({"veg"}),
    "eggetarian": frozenset({"veg", "egg"}),
    "nonveg": frozenset({"veg", "egg", "nonveg"}),
}

_UNTRUSTED_CATALOG_KEYS = frozenset({"description"})


def strip_untrusted_text(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively remove untrusted free-text catalogue fields (e.g. description)."""
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if key in _UNTRUSTED_CATALOG_KEYS:
            continue
        if isinstance(value, dict):
            cleaned[key] = strip_untrusted_text(value)
        elif isinstance(value, list):
            cleaned[key] = [
                strip_untrusted_text(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned


def sanitize_restaurant_for_llm(
    restaurant: Restaurant,
    *,
    user_lat: float | None = None,
    user_lng: float | None = None,
) -> RestaurantSummary:
    """Project only trusted structured restaurant fields for API/LLM consumption."""
    distance_km: float | None = None
    if user_lat is not None and user_lng is not None:
        distance_km = round(
            haversine_distance_km(restaurant.lat, restaurant.lng, user_lat, user_lng),
            2,
        )
    return RestaurantSummary(
        id=restaurant.id,
        name=restaurant.name,
        city=restaurant.city,
        cuisine=restaurant.cuisine,
        lat=restaurant.lat,
        lng=restaurant.lng,
        rating=restaurant.rating,
        open_hours=restaurant.open_hours,
        is_open=restaurant.is_open,
        price_band=restaurant.price_band,
        distance_km=distance_km,
    )


def resolve_effective_diet(
    profile_diet: str,
    constraints: TemporaryConstraints | None,
) -> tuple[DietType, frozenset[str], bool]:
    """Compose stored profile diet with optional temporary override (strictest rule wins)."""
    base_diet: DietType = (
        profile_diet if profile_diet in _DIET_ALLOWED_VEG_TYPES else "veg"  # type: ignore[assignment]
    )
    allowed = _DIET_ALLOWED_VEG_TYPES[base_diet]
    require_jain = base_diet == "jain"

    if constraints is not None:
        if constraints.diet_override is not None:
            allowed = allowed & _DIET_ALLOWED_VEG_TYPES[constraints.diet_override]
            require_jain = require_jain or constraints.diet_override == "jain"
        if constraints.require_jain:
            allowed = allowed & _DIET_ALLOWED_VEG_TYPES["jain"]
            require_jain = True

    if require_jain:
        effective: DietType = "jain"
    elif allowed == frozenset({"veg"}):
        effective = "veg"
    elif allowed == frozenset({"veg", "egg"}):
        effective = "eggetarian"
    else:
        effective = "nonveg"

    return effective, allowed, require_jain


def resolve_effective_allergens(
    profile_allergens: Sequence[str] | None,
    constraints: TemporaryConstraints | None,
) -> tuple[str, ...]:
    """Union stored profile allergens with temporary exclusions (never weakens stored list)."""
    combined: list[str] = list(profile_allergens or ())
    if constraints is not None and constraints.extra_excluded_allergens:
        combined.extend(constraints.extra_excluded_allergens)
    return tuple(sorted(normalise_allergen_list(combined)))


def _resolve_user_coords(profile: Profile, fallback_city: str) -> tuple[float, float] | None:
    if profile.lat is not None and profile.lng is not None:
        return profile.lat, profile.lng
    for candidate_city in (profile.city, fallback_city):
        if not candidate_city:
            continue
        key = CITY_ALIASES.get(candidate_city.strip().lower(), candidate_city.strip().lower())
        centroid = CITY_CENTROIDS.get(key)
        if centroid is not None:
            return centroid.lat, centroid.lng
    return None


def _matched_allergens(dish: Dish, excluded_set: set[str]) -> list[str]:
    if not excluded_set:
        return []
    found = {
        str(item).strip().lower()
        for item in (dish.allergens or [])
        if str(item).strip().lower() in excluded_set
    }
    return sorted(found)


def _check_quantity(quantity: Any, dish_id: str | None = None) -> GuardrailViolation | None:
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity < MIN_ITEM_QUANTITY
        or quantity > MAX_ITEM_QUANTITY
    ):
        return GuardrailViolation(
            code="INVALID_QUANTITY",
            severity="block",
            dish_id=dish_id,
            message=(
                f"Quantity must be an integer between {MIN_ITEM_QUANTITY} and {MAX_ITEM_QUANTITY}."
            ),
            details={
                "quantity": quantity,
                "min": MIN_ITEM_QUANTITY,
                "max": MAX_ITEM_QUANTITY,
            },
        )
    return None


def _check_dish_rules(
    *,
    dish: Dish,
    restaurant: Restaurant,
    quantity: Any,
    profile: Profile,
    allowed_veg_types: frozenset[str],
    require_jain: bool,
    effective_diet: DietType,
    excluded_allergens: set[str],
    constraints: TemporaryConstraints | None,
    delivery_speed_kmh: float,
) -> list[GuardrailViolation]:
    violations: list[GuardrailViolation] = []

    qty_error = _check_quantity(quantity, dish_id=dish.id)
    if qty_error is not None:
        violations.append(qty_error)

    if not restaurant.is_open:
        violations.append(
            GuardrailViolation(
                code="RESTAURANT_CLOSED",
                severity="block",
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                message=f"Restaurant {restaurant.name} ({restaurant.id}) is currently closed.",
                details={"open_hours": restaurant.open_hours},
            )
        )

    if not dish.is_available:
        violations.append(
            GuardrailViolation(
                code="DISH_UNAVAILABLE",
                severity="block",
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                message=f"Dish {dish.name} ({dish.id}) is currently unavailable.",
            )
        )

    if dish.veg_type not in allowed_veg_types:
        violations.append(
            GuardrailViolation(
                code="DIET_VIOLATION",
                severity="block",
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                message=(
                    f"Dish {dish.name} ({dish.veg_type}) violates the active "
                    f"{effective_diet} dietary restriction."
                ),
                details={
                    "effective_diet": effective_diet,
                    "dish_veg_type": dish.veg_type,
                },
            )
        )

    if require_jain and (not dish.jain_friendly or dish.veg_type != "veg"):
        violations.append(
            GuardrailViolation(
                code="JAIN_REQUIRED",
                severity="block",
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                message=f"Dish {dish.name} is not Jain-friendly.",
                details={"jain_friendly": dish.jain_friendly, "dish_veg_type": dish.veg_type},
            )
        )

    allergen_hits = _matched_allergens(dish, excluded_allergens)
    if (
        "egg" in excluded_allergens
        and str(dish.veg_type).lower() == "egg"
        and "egg" not in allergen_hits
    ):
        allergen_hits = sorted({*allergen_hits, "egg"})
    if allergen_hits:
        violations.append(
            GuardrailViolation(
                code="ALLERGEN_CONFLICT",
                severity="block",
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                message=(
                    f"Dish {dish.name} contains restricted allergen(s): "
                    f"{', '.join(allergen_hits)}."
                ),
                details={"allergens_matched": allergen_hits},
            )
        )

    if constraints is not None:
        if constraints.min_spice is not None and dish.spice_level < constraints.min_spice:
            violations.append(
                GuardrailViolation(
                    code="TEMP_CONSTRAINT_SPICE",
                    severity="block",
                    dish_id=dish.id,
                    restaurant_id=restaurant.id,
                    message=(
                        f"Dish {dish.name} has spice level {dish.spice_level}, "
                        f"below requested minimum {constraints.min_spice}."
                    ),
                    details={
                        "spice_level": dish.spice_level,
                        "min_spice": constraints.min_spice,
                    },
                )
            )
        if constraints.max_spice is not None and dish.spice_level > constraints.max_spice:
            violations.append(
                GuardrailViolation(
                    code="TEMP_CONSTRAINT_SPICE",
                    severity="block",
                    dish_id=dish.id,
                    restaurant_id=restaurant.id,
                    message=(
                        f"Dish {dish.name} has spice level {dish.spice_level}, "
                        f"above requested maximum {constraints.max_spice}."
                    ),
                    details={
                        "spice_level": dish.spice_level,
                        "max_spice": constraints.max_spice,
                    },
                )
            )
        if constraints.max_item_price is not None and dish.price > constraints.max_item_price:
            violations.append(
                GuardrailViolation(
                    code="TEMP_CONSTRAINT_ITEM_PRICE",
                    severity="block",
                    dish_id=dish.id,
                    restaurant_id=restaurant.id,
                    message=(
                        f"Dish {dish.name} costs ₹{dish.price}, "
                        f"above requested item limit ₹{constraints.max_item_price}."
                    ),
                    details={"price": dish.price, "max_item_price": constraints.max_item_price},
                )
            )
        if constraints.max_eta_minutes is not None:
            coords = _resolve_user_coords(profile, restaurant.city)
            if coords is not None:
                eta = estimate_delivery_eta(
                    dish.prep_minutes,
                    restaurant.lat,
                    restaurant.lng,
                    coords[0],
                    coords[1],
                    delivery_speed_kmh,
                )
                if eta.eta_minutes > constraints.max_eta_minutes:
                    violations.append(
                        GuardrailViolation(
                            code="TEMP_CONSTRAINT_ETA",
                            severity="block",
                            dish_id=dish.id,
                            restaurant_id=restaurant.id,
                            message=(
                                f"Estimated delivery time ({eta.eta_minutes} min) exceeds "
                                f"requested maximum ({constraints.max_eta_minutes} min)."
                            ),
                            details={
                                "eta_minutes": eta.eta_minutes,
                                "max_eta_minutes": constraints.max_eta_minutes,
                                "distance_km": eta.distance_km,
                            },
                        )
                    )

    return violations


def _check_total_budget_and_high_value(
    *,
    computed_total: int,
    profile: Profile,
    constraints: TemporaryConstraints | None,
    high_value_threshold: int,
) -> tuple[list[GuardrailViolation], list[GuardrailViolation], bool, bool]:
    blocks: list[GuardrailViolation] = []
    confirmations: list[GuardrailViolation] = []
    requires_high_value = False
    requires_default_budget = False

    if (
        constraints is not None
        and constraints.max_budget is not None
        and computed_total > constraints.max_budget
    ):
        blocks.append(
            GuardrailViolation(
                code="TEMP_CONSTRAINT_BUDGET",
                severity="block",
                message=(
                    f"Order total ₹{computed_total} exceeds your explicit budget "
                    f"of ₹{constraints.max_budget}."
                ),
                details={
                    "computed_total": computed_total,
                    "max_budget": constraints.max_budget,
                    "over_by": computed_total - constraints.max_budget,
                },
            )
        )

    if profile.default_budget is not None and computed_total > profile.default_budget:
        requires_default_budget = True
        confirmations.append(
            GuardrailViolation(
                code="DEFAULT_BUDGET_EXCEEDED",
                severity="require_confirmation",
                message=(
                    f"Order total ₹{computed_total} exceeds your default profile budget "
                    f"of ₹{profile.default_budget}. Explicit approval is required."
                ),
                details={
                    "computed_total": computed_total,
                    "default_budget": profile.default_budget,
                    "over_by": computed_total - profile.default_budget,
                },
            )
        )

    if computed_total > high_value_threshold:
        requires_high_value = True
        confirmations.append(
            GuardrailViolation(
                code="HIGH_VALUE_ORDER_CONFIRMATION_REQUIRED",
                severity="require_confirmation",
                message=(
                    f"Order total ₹{computed_total} is above ₹{high_value_threshold}. "
                    "An additional confirmation is required before placing the order."
                ),
                details={
                    "computed_total": computed_total,
                    "threshold": high_value_threshold,
                },
            )
        )

    return blocks, confirmations, requires_high_value, requires_default_budget


def find_safe_alternatives(
    db: Session,
    *,
    profile: Profile,
    target_restaurant: Restaurant | None,
    excluded_dish_ids: set[str],
    allowed_veg_types: frozenset[str],
    require_jain: bool,
    excluded_allergens: set[str],
    max_unit_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta_minutes: int | None = None,
    delivery_speed_kmh: float = 25.0,
    limit: int = 5,
) -> list[SafeAlternative]:
    """Return deterministically ranked, verified-safe replacement dishes."""
    if limit <= 0 or (max_unit_price is not None and max_unit_price <= 0):
        return []

    search_city = target_restaurant.city if target_restaurant is not None else profile.city
    stmt = (
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .where(
            Restaurant.is_open.is_(True),
            Dish.is_available.is_(True),
            Dish.veg_type.in_(tuple(allowed_veg_types)),
        )
    )
    if search_city:
        stmt = stmt.where(Restaurant.city.ilike(search_city))
    if require_jain:
        stmt = stmt.where(Dish.veg_type == "veg", Dish.jain_friendly.is_(True))
    if max_unit_price is not None:
        stmt = stmt.where(Dish.price <= max_unit_price)
    if min_spice is not None:
        stmt = stmt.where(Dish.spice_level >= min_spice)
    if max_spice is not None:
        stmt = stmt.where(Dish.spice_level <= max_spice)

    coords = _resolve_user_coords(profile, search_city)
    rows = db.execute(stmt).all()
    candidates: list[SafeAlternative] = []

    for dish, restaurant in rows:
        if dish.id in excluded_dish_ids:
            continue
        if _matched_allergens(dish, excluded_allergens):
            continue

        eta_minutes: int | None = None
        if coords is not None:
            eta_minutes = estimate_delivery_eta(
                dish.prep_minutes,
                restaurant.lat,
                restaurant.lng,
                coords[0],
                coords[1],
                delivery_speed_kmh,
            ).eta_minutes
        if max_eta_minutes is not None and (eta_minutes is None or eta_minutes > max_eta_minutes):
            continue

        same_rest = target_restaurant is not None and restaurant.id == target_restaurant.id
        candidates.append(
            SafeAlternative(
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                restaurant_name=restaurant.name,
                name=dish.name,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                spice_level=dish.spice_level,
                allergens=list(dish.allergens),
                price=dish.price,
                prep_minutes=dish.prep_minutes,
                eta_minutes=eta_minutes,
                rating=dish.rating,
                same_restaurant=same_rest,
            )
        )

    candidates.sort(
        key=lambda alt: (
            not alt.same_restaurant,
            alt.eta_minutes if alt.eta_minutes is not None else alt.prep_minutes,
            -alt.rating,
            alt.price,
            alt.restaurant_id,
            alt.dish_id,
        )
    )
    return candidates[:limit]


def evaluate_dish_addition(
    db: Session,
    *,
    profile: Profile,
    dish: Dish,
    restaurant: Restaurant,
    quantity: Any,
    current_cart_total: int = 0,
    active_restaurant_id: str | None = None,
    constraints: TemporaryConstraints | None = None,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
    delivery_speed_kmh: float = 25.0,
    include_alternatives: bool = True,
    max_alternatives: int = 5,
) -> GuardrailDecision:
    """Validate adding `quantity` of `dish` against all profile, temp, and commerce guardrails."""
    effective_diet, allowed_veg_types, require_jain = resolve_effective_diet(
        profile.diet,
        constraints,
    )
    excluded_allergens = resolve_effective_allergens(profile.allergens, constraints)
    excluded_set = set(excluded_allergens)

    violations = _check_dish_rules(
        dish=dish,
        restaurant=restaurant,
        quantity=quantity,
        profile=profile,
        allowed_veg_types=allowed_veg_types,
        require_jain=require_jain,
        effective_diet=effective_diet,
        excluded_allergens=excluded_set,
        constraints=constraints,
        delivery_speed_kmh=delivery_speed_kmh,
    )

    if active_restaurant_id is not None and active_restaurant_id != dish.restaurant_id:
        violations.append(
            GuardrailViolation(
                code="RESTAURANT_MISMATCH",
                severity="block",
                dish_id=dish.id,
                restaurant_id=dish.restaurant_id,
                message=(
                    "Your cart already contains items from a different restaurant "
                    f"({active_restaurant_id}). Confirm switching restaurants before adding "
                    f"from {restaurant.id}."
                ),
                details={
                    "active_restaurant_id": active_restaurant_id,
                    "requested_restaurant_id": dish.restaurant_id,
                },
            )
        )

    valid_qty = not isinstance(quantity, bool) and isinstance(quantity, int) and quantity >= 1
    computed_total: int | None = None
    confirmations: list[GuardrailViolation] = []
    requires_high_value = False
    requires_default_budget = False

    if valid_qty and dish.price > 0:
        computed_total = current_cart_total + (dish.price * quantity)
        (
            budget_blocks,
            confirmations,
            requires_high_value,
            requires_default_budget,
        ) = _check_total_budget_and_high_value(
            computed_total=computed_total,
            profile=profile,
            constraints=constraints,
            high_value_threshold=high_value_threshold,
        )
        violations.extend(budget_blocks)

    alternatives: list[SafeAlternative] = []
    if violations and include_alternatives:
        max_unit_price: int | None = constraints.max_item_price if constraints else None
        if constraints is not None and constraints.max_budget is not None and valid_qty:
            remaining_for_dish = (constraints.max_budget - current_cart_total) // quantity
            max_unit_price = (
                remaining_for_dish
                if max_unit_price is None
                else min(max_unit_price, remaining_for_dish)
            )
        alternatives = find_safe_alternatives(
            db,
            profile=profile,
            target_restaurant=restaurant if restaurant.is_open else None,
            excluded_dish_ids={dish.id},
            allowed_veg_types=allowed_veg_types,
            require_jain=require_jain,
            excluded_allergens=excluded_set,
            max_unit_price=max_unit_price,
            min_spice=constraints.min_spice if constraints else None,
            max_spice=constraints.max_spice if constraints else None,
            max_eta_minutes=constraints.max_eta_minutes if constraints else None,
            delivery_speed_kmh=delivery_speed_kmh,
            limit=max_alternatives,
        )

    return GuardrailDecision(
        allowed=len(violations) == 0,
        requires_additional_confirmation=len(confirmations) > 0,
        requires_high_value_approval=requires_high_value,
        requires_default_budget_approval=requires_default_budget,
        effective_diet=effective_diet,
        effective_excluded_allergens=list(excluded_allergens),
        computed_total=computed_total,
        violations=violations,
        confirmations_required=confirmations,
        safe_alternatives=alternatives,
    )


def evaluate_cart_or_order(
    db: Session,
    *,
    profile: Profile,
    restaurant: Restaurant,
    items: Sequence[tuple[Dish, int]],
    constraints: TemporaryConstraints | None = None,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
    delivery_speed_kmh: float = 25.0,
    include_alternatives: bool = True,
    max_alternatives: int = 5,
) -> GuardrailDecision:
    """Revalidate an entire cart against trusted DB prices, availability, and safety rules."""
    effective_diet, allowed_veg_types, require_jain = resolve_effective_diet(
        profile.diet,
        constraints,
    )
    excluded_allergens = resolve_effective_allergens(profile.allergens, constraints)
    excluded_set = set(excluded_allergens)

    if not items:
        return GuardrailDecision(
            allowed=False,
            requires_additional_confirmation=False,
            requires_high_value_approval=False,
            requires_default_budget_approval=False,
            effective_diet=effective_diet,
            effective_excluded_allergens=list(excluded_allergens),
            computed_total=0,
            violations=[
                GuardrailViolation(
                    code="EMPTY_CART",
                    severity="block",
                    restaurant_id=restaurant.id,
                    message="Cart is empty. Add at least one dish before previewing or ordering.",
                )
            ],
        )

    violations: list[GuardrailViolation] = []
    computed_total = 0
    excluded_ids: set[str] = set()

    for dish, quantity in items:
        excluded_ids.add(dish.id)
        if dish.restaurant_id != restaurant.id:
            violations.append(
                GuardrailViolation(
                    code="RESTAURANT_MISMATCH",
                    severity="block",
                    dish_id=dish.id,
                    restaurant_id=dish.restaurant_id,
                    message=(
                        f"Dish {dish.id} belongs to {dish.restaurant_id}, "
                        f"not cart restaurant {restaurant.id}."
                    ),
                    details={
                        "cart_restaurant_id": restaurant.id,
                        "dish_restaurant_id": dish.restaurant_id,
                    },
                )
            )
        violations.extend(
            _check_dish_rules(
                dish=dish,
                restaurant=restaurant,
                quantity=quantity,
                profile=profile,
                allowed_veg_types=allowed_veg_types,
                require_jain=require_jain,
                effective_diet=effective_diet,
                excluded_allergens=excluded_set,
                constraints=constraints,
                delivery_speed_kmh=delivery_speed_kmh,
            )
        )
        if not isinstance(quantity, bool) and isinstance(quantity, int) and quantity >= 1:
            computed_total += dish.price * quantity

    confirmations: list[GuardrailViolation] = []
    requires_high_value = False
    requires_default_budget = False
    if computed_total > 0:
        (
            budget_blocks,
            confirmations,
            requires_high_value,
            requires_default_budget,
        ) = _check_total_budget_and_high_value(
            computed_total=computed_total,
            profile=profile,
            constraints=constraints,
            high_value_threshold=high_value_threshold,
        )
        violations.extend(budget_blocks)

    # Deduplicate restaurant-level RESTAURANT_CLOSED violations across multiple cart items.
    deduped_violations: list[GuardrailViolation] = []
    seen_closed = False
    for v in violations:
        if v.code == "RESTAURANT_CLOSED":
            if seen_closed:
                continue
            seen_closed = True
        deduped_violations.append(v)

    alternatives: list[SafeAlternative] = []
    if deduped_violations and include_alternatives:
        max_unit_price = constraints.max_item_price if constraints else None
        alternatives = find_safe_alternatives(
            db,
            profile=profile,
            target_restaurant=restaurant if restaurant.is_open else None,
            excluded_dish_ids=excluded_ids,
            allowed_veg_types=allowed_veg_types,
            require_jain=require_jain,
            excluded_allergens=excluded_set,
            max_unit_price=max_unit_price,
            min_spice=constraints.min_spice if constraints else None,
            max_spice=constraints.max_spice if constraints else None,
            max_eta_minutes=constraints.max_eta_minutes if constraints else None,
            delivery_speed_kmh=delivery_speed_kmh,
            limit=max_alternatives,
        )

    return GuardrailDecision(
        allowed=len(deduped_violations) == 0,
        requires_additional_confirmation=len(confirmations) > 0,
        requires_high_value_approval=requires_high_value,
        requires_default_budget_approval=requires_default_budget,
        effective_diet=effective_diet,
        effective_excluded_allergens=list(excluded_allergens),
        computed_total=computed_total,
        violations=deduped_violations,
        confirmations_required=confirmations,
        safe_alternatives=alternatives,
    )
