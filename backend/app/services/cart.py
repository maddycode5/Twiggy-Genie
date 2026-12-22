"""Transactional, versioned, guardrail-validated cart service (reused by REST and MCP)."""

from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.cities import CITY_ALIASES, CITY_CENTROIDS
from app.models.catalog import Dish, Restaurant
from app.models.commerce import Cart, CartItem, OrderConfirmation
from app.models.user import Profile, User
from app.schemas.cart import CartItemResponse, CartResponse
from app.schemas.guardrails import (
    GuardrailDecision,
    GuardrailViolation,
    TemporaryConstraints,
)
from app.services.eta import estimate_delivery_eta
from app.services.guardrails import (
    DEFAULT_HIGH_VALUE_THRESHOLD_INR,
    evaluate_dish_addition,
    sanitize_restaurant_for_llm,
)


class CartNotFoundError(LookupError):
    """Raised when a requested dish, cart, profile, or cart line item does not exist."""


class CartConflictError(Exception):
    """Raised on optimistic concurrency version mismatch."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CartGuardrailError(Exception):
    """Raised when the central guardrail engine blocks a cart mutation."""

    def __init__(
        self,
        decision: GuardrailDecision,
        *,
        status_code: int = 422,
        requires_restaurant_switch_approval: bool = False,
    ) -> None:
        first_msg = decision.violations[0].message if decision.violations else "Cart edit blocked."
        super().__init__(first_msg)
        self.decision = decision
        self.code = decision.violations[0].code if decision.violations else "GUARDRAIL_BLOCKED"
        self.message = first_msg
        self.status_code = status_code
        self.requires_restaurant_switch_approval = requires_restaurant_switch_approval


def _load_profile(db: Session, user_id: UUID) -> Profile:
    profile = db.scalars(select(Profile).where(Profile.user_id == user_id)).first()
    if profile is None:
        raise CartNotFoundError("User profile is required before using the cart.")
    return profile


def _load_dish_and_restaurant(db: Session, dish_id: str) -> tuple[Dish, Restaurant]:
    row = db.execute(
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .where(Dish.id == dish_id)
    ).first()
    if row is None:
        raise CartNotFoundError(f"Dish {dish_id!r} not found.")
    return row[0], row[1]


def _format_cart_items_summary(rows: list[tuple[CartItem, Dish]]) -> str:
    parts = [f"{it.quantity} {d.name}" for it, d in rows]
    if not parts:
        return "no items"
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} and {parts[1]}"
    return ", ".join(parts[:-1]) + f", and {parts[-1]}"


def _enrich_restaurant_mismatch_decision(
    db: Session,
    decision: GuardrailDecision,
    *,
    cart: Cart,
    rows: list[tuple[CartItem, Dish]],
    proposed_dish: Dish,
    proposed_restaurant: Restaurant,
    proposed_quantity: int,
) -> GuardrailDecision:
    """Attach authoritative active/proposed cart metadata to RESTAURANT_MISMATCH."""
    active_rest = db.get(Restaurant, cart.restaurant_id) if cart.restaurant_id else None
    active_rest_name = active_rest.name if active_rest is not None else str(cart.restaurant_id)
    current_total = sum(d.price * it.quantity for it, d in rows)
    current_item_count = sum(it.quantity for it, _ in rows)
    items_summary = _format_cart_items_summary(rows)
    consent_msg = (
        f"Your cart contains {items_summary} from {active_rest_name} worth ₹{current_total}. "
        f"Adding {proposed_dish.name} from {proposed_restaurant.name} requires replacing "
        "your existing cart. Would you like to proceed?"
    )
    mismatch_details = {
        "active_restaurant_id": cart.restaurant_id,
        "active_restaurant_name": active_rest_name,
        "requested_restaurant_id": proposed_restaurant.id,
        "requested_restaurant_name": proposed_restaurant.name,
        "proposed_dish_id": proposed_dish.id,
        "proposed_dish_name": proposed_dish.name,
        "proposed_dish_price": proposed_dish.price,
        "proposed_quantity": proposed_quantity,
        "cart_version": cart.version,
        "current_cart_total": current_total,
        "current_item_count": current_item_count,
        "current_cart_items": [
            {
                "dish_id": d.id,
                "dish_name": d.name,
                "quantity": it.quantity,
                "unit_price": d.price,
                "line_total": d.price * it.quantity,
            }
            for it, d in rows
        ],
    }
    updated_violations = [
        v.model_copy(update={"message": consent_msg, "details": mismatch_details})
        if v.code == "RESTAURANT_MISMATCH"
        else v
        for v in decision.violations
    ]
    return decision.model_copy(update={"violations": updated_violations})


def _get_or_create_cart(db: Session, user_id: UUID, *, for_update: bool = False) -> Cart:
    stmt = select(Cart).where(Cart.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update()
    cart = db.scalars(stmt).first()
    if cart is not None:
        return cart

    cart = Cart(user_id=user_id, restaurant_id=None, version=1)
    db.add(cart)
    try:
        db.flush()
        return cart
    except IntegrityError:
        db.rollback()
        existing = db.scalars(stmt).first()
        if existing is None:
            raise CartConflictError("CART_CREATE_CONFLICT", "Unable to initialise cart.") from None
        return existing


def _check_expected_version(cart: Cart, expected_version: int | None) -> None:
    if expected_version is not None and cart.version != expected_version:
        raise CartConflictError(
            "CART_VERSION_CONFLICT",
            f"Cart version mismatch: expected {expected_version}, current {cart.version}.",
        )


def _bump_cart_version(
    db: Session,
    *,
    cart_id: UUID,
    expected_version: int,
    new_restaurant_id: str | None,
) -> None:
    """Atomically increment cart.version iff it still equals expected_version."""
    result = db.execute(
        update(Cart)
        .where(Cart.id == cart_id, Cart.version == expected_version)
        .values(
            version=expected_version + 1,
            restaurant_id=new_restaurant_id,
        )
    )
    if result.rowcount != 1:
        db.rollback()
        raise CartConflictError(
            "CART_VERSION_CONFLICT",
            "Your cart was modified concurrently. Please refresh and retry.",
        )


def _invalidate_pending_confirmations(
    db: Session,
    *,
    user_id: UUID,
    cart_id: UUID,
    reason: str,
) -> int:
    result = db.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.user_id == user_id,
            OrderConfirmation.cart_id == cart_id,
            OrderConfirmation.status == "PENDING",
        )
        .values(status="INVALIDATED", invalidated_reason=reason)
    )
    return int(result.rowcount or 0)


def _resolve_user_coords(
    profile: Profile,
    restaurant: Restaurant | None,
) -> tuple[float, float] | None:
    if profile.lat is not None and profile.lng is not None:
        return profile.lat, profile.lng
    fallback_city = restaurant.city if restaurant is not None else profile.city
    if fallback_city:
        key = CITY_ALIASES.get(fallback_city.strip().lower(), fallback_city.strip().lower())
        centroid = CITY_CENTROIDS.get(key)
        if centroid is not None:
            return centroid.lat, centroid.lng
    return None


def _load_cart_items_with_dishes(db: Session, cart_id: UUID) -> list[tuple[CartItem, Dish]]:
    return list(
        db.execute(
            select(CartItem, Dish)
            .join(Dish, CartItem.dish_id == Dish.id)
            .where(CartItem.cart_id == cart_id)
            .order_by(CartItem.dish_id.asc())
        ).all()
    )


def _build_cart_response(
    db: Session,
    *,
    cart: Cart,
    profile: Profile,
    delivery_speed_kmh: float,
    high_value_threshold: int,
    invalidated_confirmations_count: int = 0,
) -> CartResponse:
    rows = _load_cart_items_with_dishes(db, cart.id)
    restaurant = db.get(Restaurant, cart.restaurant_id) if cart.restaurant_id is not None else None
    coords = _resolve_user_coords(profile, restaurant)

    rest_summary = (
        sanitize_restaurant_for_llm(
            restaurant,
            user_lat=coords[0] if coords else None,
            user_lng=coords[1] if coords else None,
        )
        if restaurant is not None
        else None
    )

    items_out: list[CartItemResponse] = []
    subtotal = 0
    item_count = 0
    max_eta: int | None = None

    for item, dish in rows:
        eta_minutes: int | None = None
        if restaurant is not None and coords is not None:
            eta_minutes = estimate_delivery_eta(
                dish.prep_minutes,
                restaurant.lat,
                restaurant.lng,
                coords[0],
                coords[1],
                delivery_speed_kmh,
            ).eta_minutes
            max_eta = eta_minutes if max_eta is None else max(max_eta, eta_minutes)

        line_total = dish.price * item.quantity
        subtotal += line_total
        item_count += item.quantity
        items_out.append(
            CartItemResponse(
                id=item.id,
                dish_id=dish.id,
                restaurant_id=dish.restaurant_id,
                dish_name=dish.name,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                spice_level=dish.spice_level,
                allergens=list(dish.allergens),
                unit_price=dish.price,
                quantity=item.quantity,
                line_total=line_total,
                prep_minutes=dish.prep_minutes,
                eta_minutes=eta_minutes,
                is_available=dish.is_available,
            )
        )

    delivery_fee = 0
    total_amount = subtotal + delivery_fee
    warnings: list[GuardrailViolation] = []
    requires_default_budget = (
        profile.default_budget is not None and total_amount > profile.default_budget
    )
    requires_high_value = total_amount > high_value_threshold

    if requires_default_budget:
        warnings.append(
            GuardrailViolation(
                code="DEFAULT_BUDGET_EXCEEDED",
                severity="require_confirmation",
                message=(
                    f"Cart total ₹{total_amount} exceeds your default profile budget "
                    f"of ₹{profile.default_budget}."
                ),
                details={
                    "computed_total": total_amount,
                    "default_budget": profile.default_budget,
                    "over_by": total_amount - (profile.default_budget or 0),
                },
            )
        )
    if requires_high_value:
        warnings.append(
            GuardrailViolation(
                code="HIGH_VALUE_ORDER_CONFIRMATION_REQUIRED",
                severity="require_confirmation",
                message=(
                    f"Cart total ₹{total_amount} is above ₹{high_value_threshold}. "
                    "An additional confirmation is required before placing the order."
                ),
                details={
                    "computed_total": total_amount,
                    "threshold": high_value_threshold,
                },
            )
        )

    return CartResponse(
        id=cart.id,
        user_id=cart.user_id,
        version=cart.version,
        restaurant=rest_summary,
        items=items_out,
        item_count=item_count,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total_amount=total_amount,
        estimated_eta_minutes=max_eta,
        requires_high_value_approval=requires_high_value,
        requires_default_budget_approval=requires_default_budget,
        invalidated_confirmations_count=invalidated_confirmations_count,
        warnings=warnings,
    )


def view_cart(
    db: Session,
    user: User,
    *,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Return the authenticated user's persistent cart priced fresh from database rows."""
    profile = _load_profile(db, user.id)
    cart = _get_or_create_cart(db, user.id)
    db.commit()
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
    )


def view_cart_snapshot(
    db: Session,
    *,
    cart: Cart,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Build a fresh CartResponse for an already-loaded, ownership-verified Cart."""
    profile = _load_profile(db, cart.user_id)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
    )


def add_item_to_cart(
    db: Session,
    user: User,
    *,
    dish_id: str,
    quantity: int = 1,
    confirm_switch_restaurant: bool = False,
    expected_version: int | None = None,
    constraints: TemporaryConstraints | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Add a dish (or merge quantity) after passing all guardrails transactionally."""
    profile = _load_profile(db, user.id)
    dish, restaurant = _load_dish_and_restaurant(db, dish_id)
    cart = _get_or_create_cart(db, user.id, for_update=True)
    _check_expected_version(cart, expected_version)
    starting_version = cart.version

    rows = _load_cart_items_with_dishes(db, cart.id)
    switching_restaurant = (
        cart.restaurant_id is not None and cart.restaurant_id != dish.restaurant_id
    )

    if switching_restaurant and not confirm_switch_restaurant:
        current_total = sum(d.price * it.quantity for it, d in rows)
        decision = evaluate_dish_addition(
            db,
            profile=profile,
            dish=dish,
            restaurant=restaurant,
            quantity=quantity,
            current_cart_total=current_total,
            active_restaurant_id=cart.restaurant_id,
            constraints=constraints,
            high_value_threshold=high_value_threshold,
            delivery_speed_kmh=delivery_speed_kmh,
        )
        decision = _enrich_restaurant_mismatch_decision(
            db,
            decision,
            cart=cart,
            rows=rows,
            proposed_dish=dish,
            proposed_restaurant=restaurant,
            proposed_quantity=quantity,
        )
        raise CartGuardrailError(
            decision,
            status_code=409,
            requires_restaurant_switch_approval=True,
        )

    existing_item: CartItem | None = None
    if switching_restaurant:
        # Validate the replacement restaurant's dish on a clean cart BEFORE wiping old items.
        new_qty = quantity
        base_total = 0
        active_rest_for_check: str | None = None
    else:
        existing_item = next((it for it, _d in rows if it.dish_id == dish.id), None)
        if existing_item is not None and not isinstance(quantity, bool) and quantity >= 1:
            new_qty = existing_item.quantity + quantity
            base_total = sum(d.price * it.quantity for it, d in rows if it.dish_id != dish.id)
        else:
            new_qty = quantity
            base_total = sum(d.price * it.quantity for it, d in rows)
        active_rest_for_check = cart.restaurant_id

    decision = evaluate_dish_addition(
        db,
        profile=profile,
        dish=dish,
        restaurant=restaurant,
        quantity=new_qty,
        current_cart_total=base_total,
        active_restaurant_id=active_rest_for_check,
        constraints=constraints,
        high_value_threshold=high_value_threshold,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    if not decision.allowed:
        raise CartGuardrailError(decision, status_code=422)

    _bump_cart_version(
        db,
        cart_id=cart.id,
        expected_version=starting_version,
        new_restaurant_id=dish.restaurant_id,
    )

    if switching_restaurant:
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
        db.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=new_qty))
        reason = f"Switched restaurant to {restaurant.id} and replaced cart contents."
    elif existing_item is not None:
        existing_item.quantity = new_qty
        reason = f"Updated quantity for {dish.id} in cart."
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=new_qty))
        reason = f"Added {dish.id} to cart."

    invalidated = _invalidate_pending_confirmations(
        db,
        user_id=user.id,
        cart_id=cart.id,
        reason=reason,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise CartConflictError(
            "CART_VERSION_CONFLICT",
            "Your cart was modified concurrently. Please refresh and retry.",
        ) from None

    db.refresh(cart)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
        invalidated_confirmations_count=invalidated,
    )


def update_cart_item_quantity(
    db: Session,
    user: User,
    *,
    dish_id: str,
    quantity: int,
    expected_version: int | None = None,
    constraints: TemporaryConstraints | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Set exact quantity for an item already in the cart after guardrail validation."""
    profile = _load_profile(db, user.id)
    cart = _get_or_create_cart(db, user.id, for_update=True)
    _check_expected_version(cart, expected_version)
    starting_version = cart.version

    rows = _load_cart_items_with_dishes(db, cart.id)
    target = next(((it, d) for it, d in rows if it.dish_id == dish_id), None)
    if target is None:
        raise CartNotFoundError(f"Dish {dish_id!r} is not in your cart.")
    item, dish = target
    restaurant = db.get(Restaurant, dish.restaurant_id)
    assert restaurant is not None

    other_total = sum(d.price * it.quantity for it, d in rows if it.dish_id != dish.id)
    decision = evaluate_dish_addition(
        db,
        profile=profile,
        dish=dish,
        restaurant=restaurant,
        quantity=quantity,
        current_cart_total=other_total,
        active_restaurant_id=cart.restaurant_id,
        constraints=constraints,
        high_value_threshold=high_value_threshold,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    if not decision.allowed:
        raise CartGuardrailError(decision, status_code=422)

    _bump_cart_version(
        db,
        cart_id=cart.id,
        expected_version=starting_version,
        new_restaurant_id=cart.restaurant_id,
    )
    item.quantity = quantity
    invalidated = _invalidate_pending_confirmations(
        db,
        user_id=user.id,
        cart_id=cart.id,
        reason=f"Quantity updated for {dish.id}.",
    )
    db.commit()
    db.refresh(cart)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
        invalidated_confirmations_count=invalidated,
    )


def remove_cart_item(
    db: Session,
    user: User,
    *,
    dish_id: str,
    expected_version: int | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Remove a dish from the cart, clearing restaurant_id when the cart becomes empty."""
    profile = _load_profile(db, user.id)
    cart = _get_or_create_cart(db, user.id, for_update=True)
    _check_expected_version(cart, expected_version)
    starting_version = cart.version

    rows = _load_cart_items_with_dishes(db, cart.id)
    target = next((it for it, _d in rows if it.dish_id == dish_id), None)
    if target is None:
        raise CartNotFoundError(f"Dish {dish_id!r} is not in your cart.")

    new_restaurant_id = None if len(rows) == 1 else cart.restaurant_id
    _bump_cart_version(
        db,
        cart_id=cart.id,
        expected_version=starting_version,
        new_restaurant_id=new_restaurant_id,
    )
    db.delete(target)
    invalidated = _invalidate_pending_confirmations(
        db,
        user_id=user.id,
        cart_id=cart.id,
        reason=f"Removed {dish_id} from cart.",
    )
    db.commit()
    db.refresh(cart)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
        invalidated_confirmations_count=invalidated,
    )


def replace_cart_item(
    db: Session,
    user: User,
    *,
    old_dish_id: str,
    new_dish_id: str,
    quantity: int = 1,
    confirm_switch_restaurant: bool = False,
    expected_version: int | None = None,
    constraints: TemporaryConstraints | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Substitute one dish in the cart with another after guardrail validation."""
    profile = _load_profile(db, user.id)
    new_dish, new_restaurant = _load_dish_and_restaurant(db, new_dish_id)
    cart = _get_or_create_cart(db, user.id, for_update=True)
    _check_expected_version(cart, expected_version)
    starting_version = cart.version

    rows = _load_cart_items_with_dishes(db, cart.id)
    old_item = next((it for it, _d in rows if it.dish_id == old_dish_id), None)
    if old_item is None:
        raise CartNotFoundError(f"Dish {old_dish_id!r} is not in your cart.")

    switching_restaurant = (
        cart.restaurant_id is not None and cart.restaurant_id != new_dish.restaurant_id
    )
    if switching_restaurant and not confirm_switch_restaurant:
        other_total = sum(d.price * it.quantity for it, d in rows if it.dish_id != old_dish_id)
        decision = evaluate_dish_addition(
            db,
            profile=profile,
            dish=new_dish,
            restaurant=new_restaurant,
            quantity=quantity,
            current_cart_total=other_total,
            active_restaurant_id=cart.restaurant_id,
            constraints=constraints,
            high_value_threshold=high_value_threshold,
            delivery_speed_kmh=delivery_speed_kmh,
        )
        decision = _enrich_restaurant_mismatch_decision(
            db,
            decision,
            cart=cart,
            rows=rows,
            proposed_dish=new_dish,
            proposed_restaurant=new_restaurant,
            proposed_quantity=quantity,
        )
        raise CartGuardrailError(
            decision,
            status_code=409,
            requires_restaurant_switch_approval=True,
        )

    existing_new_item: CartItem | None = None
    if switching_restaurant:
        new_qty = quantity
        base_total = 0
        active_rest_for_check: str | None = None
    else:
        existing_new_item = (
            next((it for it, _d in rows if it.dish_id == new_dish.id), None)
            if new_dish.id != old_dish_id
            else None
        )
        if existing_new_item is not None and not isinstance(quantity, bool) and quantity >= 1:
            new_qty = existing_new_item.quantity + quantity
            base_total = sum(
                d.price * it.quantity
                for it, d in rows
                if it.dish_id not in {old_dish_id, new_dish.id}
            )
        else:
            new_qty = quantity
            base_total = sum(d.price * it.quantity for it, d in rows if it.dish_id != old_dish_id)
        active_rest_for_check = cart.restaurant_id

    decision = evaluate_dish_addition(
        db,
        profile=profile,
        dish=new_dish,
        restaurant=new_restaurant,
        quantity=new_qty,
        current_cart_total=base_total,
        active_restaurant_id=active_rest_for_check,
        constraints=constraints,
        high_value_threshold=high_value_threshold,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    if not decision.allowed:
        raise CartGuardrailError(decision, status_code=422)

    _bump_cart_version(
        db,
        cart_id=cart.id,
        expected_version=starting_version,
        new_restaurant_id=new_dish.restaurant_id,
    )

    if switching_restaurant:
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
        db.add(CartItem(cart_id=cart.id, dish_id=new_dish.id, quantity=new_qty))
        reason = f"Replaced {old_dish_id} with {new_dish.id} and switched restaurant."
    elif new_dish.id == old_dish_id:
        old_item.quantity = new_qty
        reason = f"Updated quantity for {old_dish_id} in cart."
    elif existing_new_item is not None:
        db.delete(old_item)
        existing_new_item.quantity = new_qty
        reason = f"Substituted {old_dish_id} into {new_dish.id}."
    else:
        db.delete(old_item)
        db.add(CartItem(cart_id=cart.id, dish_id=new_dish.id, quantity=new_qty))
        reason = f"Replaced {old_dish_id} with {new_dish.id}."

    invalidated = _invalidate_pending_confirmations(
        db,
        user_id=user.id,
        cart_id=cart.id,
        reason=reason,
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise CartConflictError(
            "CART_VERSION_CONFLICT",
            "Your cart was modified concurrently. Please refresh and retry.",
        ) from None

    db.refresh(cart)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
        invalidated_confirmations_count=invalidated,
    )


def clear_cart(
    db: Session,
    user: User,
    *,
    expected_version: int | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> CartResponse:
    """Clear all items from the user's cart and invalidate pending order confirmations."""
    profile = _load_profile(db, user.id)
    cart = _get_or_create_cart(db, user.id, for_update=True)
    _check_expected_version(cart, expected_version)
    starting_version = cart.version

    rows = _load_cart_items_with_dishes(db, cart.id)
    if not rows and cart.restaurant_id is None:
        invalidated = _invalidate_pending_confirmations(
            db,
            user_id=user.id,
            cart_id=cart.id,
            reason="Cart cleared.",
        )
        db.commit()
        return _build_cart_response(
            db,
            cart=cart,
            profile=profile,
            delivery_speed_kmh=delivery_speed_kmh,
            high_value_threshold=high_value_threshold,
            invalidated_confirmations_count=invalidated,
        )

    _bump_cart_version(
        db,
        cart_id=cart.id,
        expected_version=starting_version,
        new_restaurant_id=None,
    )
    db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
    invalidated = _invalidate_pending_confirmations(
        db,
        user_id=user.id,
        cart_id=cart.id,
        reason="Cart cleared.",
    )
    db.commit()
    db.refresh(cart)
    return _build_cart_response(
        db,
        cart=cart,
        profile=profile,
        delivery_speed_kmh=delivery_speed_kmh,
        high_value_threshold=high_value_threshold,
        invalidated_confirmations_count=invalidated,
    )
