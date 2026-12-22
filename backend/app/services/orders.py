"""Secure order preview and atomic order placement service (reused by REST and MCP)."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.security import ensure_utc
from app.core.cities import CITY_ALIASES, CITY_CENTROIDS
from app.models.catalog import Dish, Restaurant
from app.models.commerce import Cart, CartItem, Order, OrderConfirmation, OrderEvent, OrderItem
from app.models.user import Profile, User
from app.schemas.guardrails import GuardrailDecision, TemporaryConstraints
from app.schemas.orders import (
    OrderEventResponse,
    OrderItemSnapshotResponse,
    OrderPreviewItem,
    OrderPreviewResponse,
    OrderResponse,
)
from app.services.catalog import normalise_allergen_list
from app.services.eta import estimate_delivery_eta
from app.services.guardrails import (
    DEFAULT_HIGH_VALUE_THRESHOLD_INR,
    evaluate_cart_or_order,
    sanitize_restaurant_for_llm,
)
from app.services.preferences import record_preferences_from_order

DEFAULT_CONFIRMATION_EXPIRY_MINUTES = 5


class OrderNotFoundError(LookupError):
    """Raised when a required confirmation, profile, or order does not exist."""


class OrderConflictError(Exception):
    """Raised when a confirmation is missing, expired, reused, stale, or lacks approval."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 409,
        requires_high_value_approval: bool = False,
        requires_default_budget_approval: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.requires_high_value_approval = requires_high_value_approval
        self.requires_default_budget_approval = requires_default_budget_approval


class OrderGuardrailError(Exception):
    """Raised when cart/order revalidation fails central guardrails."""

    def __init__(self, decision: GuardrailDecision, *, status_code: int = 422) -> None:
        msg = decision.violations[0].message if decision.violations else "Order blocked."
        super().__init__(msg)
        self.decision = decision
        self.code = decision.violations[0].code if decision.violations else "GUARDRAIL_BLOCKED"
        self.message = msg
        self.status_code = status_code


def _generate_confirmation_code() -> str:
    return f"conf_{secrets.token_urlsafe(18)}"


def _generate_order_number() -> str:
    return f"TWG-{uuid4().hex[:8].upper()}"


def _resolve_user_coords(profile: Profile, restaurant: Restaurant) -> tuple[float, float] | None:
    if profile.lat is not None and profile.lng is not None:
        return profile.lat, profile.lng
    for city in (profile.city, restaurant.city):
        if not city:
            continue
        key = CITY_ALIASES.get(city.strip().lower(), city.strip().lower())
        centroid = CITY_CENTROIDS.get(key)
        if centroid is not None:
            return centroid.lat, centroid.lng
    return None


def _load_profile(db: Session, user_id: UUID) -> Profile:
    profile = db.scalars(select(Profile).where(Profile.user_id == user_id)).first()
    if profile is None:
        raise OrderNotFoundError("User profile is required before ordering.")
    return profile


def _load_cart_items_with_dishes(db: Session, cart_id: UUID) -> list[tuple[CartItem, Dish]]:
    return list(
        db.execute(
            select(CartItem, Dish)
            .join(Dish, CartItem.dish_id == Dish.id)
            .where(CartItem.cart_id == cart_id)
            .order_by(CartItem.dish_id.asc())
        ).all()
    )


def _profile_binding_dict(profile: Profile) -> dict[str, Any]:
    return {
        "diet": profile.diet,
        "allergens": sorted(normalise_allergen_list(profile.allergens)),
        "default_budget": profile.default_budget,
        "city": profile.city,
        "lat": profile.lat,
        "lng": profile.lng,
    }


def _snapshot_items_for_comparison(items_with_dishes: list[tuple[CartItem, Dish]]) -> list[dict]:
    return [
        {
            "dish_id": dish.id,
            "quantity": item.quantity,
            "unit_price": dish.price,
            "line_total": dish.price * item.quantity,
        }
        for item, dish in items_with_dishes
    ]


def build_order_response(db: Session, order: Order) -> OrderResponse:
    """Project an Order ORM instance into its API/MCP response with immutable snapshots."""
    restaurant = db.get(Restaurant, order.restaurant_id)
    assert restaurant is not None
    rest_summary = sanitize_restaurant_for_llm(
        restaurant,
        user_lat=order.delivery_lat,
        user_lng=order.delivery_lng,
    )
    items = db.scalars(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.dish_id.asc())
    ).all()
    events = db.scalars(
        select(OrderEvent)
        .where(OrderEvent.order_id == order.id)
        .order_by(OrderEvent.occurred_at.asc(), OrderEvent.created_at.asc())
    ).all()

    return OrderResponse(
        id=order.id,
        order_number=order.order_number,
        user_id=order.user_id,
        restaurant=rest_summary,
        status=order.status,
        subtotal=order.subtotal,
        delivery_fee=order.delivery_fee,
        total_amount=order.total_amount,
        estimated_eta_minutes=order.estimated_eta_minutes,
        delivery_address=order.delivery_address,
        delivery_city=order.delivery_city,
        placed_at=ensure_utc(order.placed_at),
        accepted_at=ensure_utc(order.accepted_at) if order.accepted_at is not None else None,
        preparing_at=ensure_utc(order.preparing_at) if order.preparing_at is not None else None,
        out_for_delivery_at=(
            ensure_utc(order.out_for_delivery_at)
            if order.out_for_delivery_at is not None
            else None
        ),
        delivered_at=ensure_utc(order.delivered_at) if order.delivered_at is not None else None,
        cancelled_at=ensure_utc(order.cancelled_at) if order.cancelled_at is not None else None,
        cancellation_reason=order.cancellation_reason,
        items=[
            OrderItemSnapshotResponse(
                dish_id=it.dish_id,
                dish_name=it.dish_name,
                veg_type=it.veg_type,  # type: ignore[arg-type]
                jain_friendly=it.jain_friendly,
                allergens_snapshot=list(it.allergens_snapshot),
                unit_price=it.unit_price,
                quantity=it.quantity,
                line_total=it.line_total,
            )
            for it in items
        ],
        events=[
            OrderEventResponse(
                from_status=ev.from_status,
                to_status=ev.to_status,
                message=ev.message,
                occurred_at=ensure_utc(ev.occurred_at),
            )
            for ev in events
        ],
    )


def preview_order(
    db: Session,
    user: User,
    *,
    constraints: TemporaryConstraints | None = None,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
    confirmation_expiry_minutes: int = DEFAULT_CONFIRMATION_EXPIRY_MINUTES,
) -> OrderPreviewResponse:
    """Revalidate the caller's cart and issue an expiring bound OrderConfirmation."""
    profile = _load_profile(db, user.id)
    cart = db.scalars(select(Cart).where(Cart.user_id == user.id).with_for_update()).first()
    if cart is None or cart.restaurant_id is None:
        raise OrderConflictError(
            "EMPTY_CART",
            "Cart is empty. Add at least one dish before previewing an order.",
            status_code=422,
        )

    rows = _load_cart_items_with_dishes(db, cart.id)
    if not rows:
        raise OrderConflictError(
            "EMPTY_CART",
            "Cart is empty. Add at least one dish before previewing an order.",
            status_code=422,
        )

    restaurant = db.get(Restaurant, cart.restaurant_id)
    if restaurant is None:
        raise OrderNotFoundError(f"Restaurant {cart.restaurant_id!r} not found.")

    items_for_guardrail = [(dish, item.quantity) for item, dish in rows]
    decision = evaluate_cart_or_order(
        db,
        profile=profile,
        restaurant=restaurant,
        items=items_for_guardrail,
        constraints=constraints,
        high_value_threshold=high_value_threshold,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    if not decision.allowed:
        raise OrderGuardrailError(decision, status_code=422)

    coords = _resolve_user_coords(profile, restaurant)
    preview_items: list[OrderPreviewItem] = []
    items_snapshot: list[dict[str, Any]] = []
    subtotal = 0
    item_count = 0
    max_eta = 0

    for item, dish in rows:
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
            max_eta = max(max_eta, eta_minutes)
        else:
            max_eta = max(max_eta, dish.prep_minutes)

        line_total = dish.price * item.quantity
        subtotal += line_total
        item_count += item.quantity
        preview_items.append(
            OrderPreviewItem(
                dish_id=dish.id,
                dish_name=dish.name,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                allergens=list(dish.allergens),
                unit_price=dish.price,
                quantity=item.quantity,
                line_total=line_total,
                prep_minutes=dish.prep_minutes,
                eta_minutes=eta_minutes,
            )
        )
        items_snapshot.append(
            {
                "dish_id": dish.id,
                "dish_name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "allergens": list(dish.allergens),
                "unit_price": dish.price,
                "quantity": item.quantity,
                "line_total": line_total,
            }
        )

    delivery_fee = 0
    total_amount = subtotal + delivery_fee
    estimated_eta = max(1, max_eta)
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=confirmation_expiry_minutes)
    confirmation_code = _generate_confirmation_code()

    # Supersede any prior PENDING confirmations for this cart.
    db.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.user_id == user.id,
            OrderConfirmation.cart_id == cart.id,
            OrderConfirmation.status == "PENDING",
        )
        .values(status="INVALIDATED", invalidated_reason="Superseded by a newer order preview.")
    )

    confirmation = OrderConfirmation(
        confirmation_code=confirmation_code,
        user_id=user.id,
        cart_id=cart.id,
        restaurant_id=restaurant.id,
        cart_version=cart.version,
        expected_total=total_amount,
        estimated_eta_minutes=estimated_eta,
        requires_high_value_approval=decision.requires_high_value_approval,
        high_value_approved=False,
        profile_snapshot={
            **_profile_binding_dict(profile),
            "effective_diet": decision.effective_diet,
            "effective_allergens": list(decision.effective_excluded_allergens),
            "constraints": constraints.model_dump(mode="json") if constraints else None,
        },
        items_snapshot=items_snapshot,
        status="PENDING",
        expires_at=expires_at,
    )
    db.add(confirmation)
    db.commit()

    rest_summary = sanitize_restaurant_for_llm(
        restaurant,
        user_lat=coords[0] if coords else None,
        user_lng=coords[1] if coords else None,
    )

    return OrderPreviewResponse(
        confirmation_id=confirmation_code,
        restaurant=rest_summary,
        items=preview_items,
        item_count=item_count,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total_amount=total_amount,
        estimated_eta_minutes=estimated_eta,
        cart_version=cart.version,
        expires_at=expires_at,
        requires_high_value_approval=decision.requires_high_value_approval,
        requires_default_budget_approval=decision.requires_default_budget_approval,
        requires_additional_confirmation=decision.requires_additional_confirmation,
        confirmations_required=decision.confirmations_required,
    )


def place_order(
    db: Session,
    user: User,
    *,
    confirmation_id: str,
    high_value_approved: bool = False,
    default_budget_approved: bool = False,
    delivery_speed_kmh: float = 25.0,
    high_value_threshold: int = DEFAULT_HIGH_VALUE_THRESHOLD_INR,
) -> OrderResponse:
    """Atomically verify a bound confirmation, create order snapshots, and clear the cart."""
    code = confirmation_id.strip()
    if not code:
        raise OrderConflictError(
            "CONFIRMATION_MISSING",
            "A valid confirmation_id from preview_order is required.",
            status_code=422,
        )

    confirmation = db.scalars(
        select(OrderConfirmation)
        .where(OrderConfirmation.confirmation_code == code)
        .with_for_update()
    ).first()
    if confirmation is None:
        raise OrderConflictError(
            "CONFIRMATION_NOT_FOUND",
            "Order confirmation was not found.",
            status_code=404,
        )

    # Reject foreign confirmations without altering the owner's record.
    if confirmation.user_id != user.id:
        raise OrderConflictError(
            "CONFIRMATION_FORBIDDEN",
            "You do not have permission to use this order confirmation.",
            status_code=403,
        )

    if confirmation.status == "CONSUMED":
        raise OrderConflictError(
            "CONFIRMATION_ALREADY_USED",
            "This order confirmation has already been used.",
            status_code=409,
        )
    if confirmation.status == "INVALIDATED":
        reason = confirmation.invalidated_reason or "Cart or preview changed."
        raise OrderConflictError(
            "CONFIRMATION_INVALIDATED",
            f"This order confirmation is no longer valid: {reason}",
            status_code=409,
        )
    if confirmation.status == "EXPIRED":
        raise OrderConflictError(
            "CONFIRMATION_EXPIRED",
            "This order confirmation has expired. Please run preview_order again.",
            status_code=409,
        )

    now = datetime.now(UTC)
    if ensure_utc(confirmation.expires_at) <= now:
        db.execute(
            update(OrderConfirmation)
            .where(OrderConfirmation.id == confirmation.id, OrderConfirmation.status == "PENDING")
            .values(status="EXPIRED", invalidated_reason="Confirmation expired before placement.")
        )
        db.commit()
        raise OrderConflictError(
            "CONFIRMATION_EXPIRED",
            "This order confirmation has expired. Please run preview_order again.",
            status_code=409,
        )

    profile = _load_profile(db, user.id)
    snap = confirmation.profile_snapshot or {}
    current_binding = _profile_binding_dict(profile)
    for field in ("diet", "allergens", "default_budget", "city", "lat", "lng"):
        if field in snap and snap[field] != current_binding[field]:
            raise OrderConflictError(
                "PROFILE_CHANGED",
                "Your profile constraints changed after preview_order. Please preview again.",
                status_code=409,
            )

    if confirmation.cart_id is None:
        raise OrderConflictError(
            "CONFIRMATION_STALE",
            "Associated cart is no longer available. Please preview again.",
            status_code=409,
        )

    cart = db.scalars(
        select(Cart)
        .where(Cart.id == confirmation.cart_id, Cart.user_id == user.id)
        .with_for_update()
    ).first()
    if (
        cart is None
        or cart.version != confirmation.cart_version
        or cart.restaurant_id != confirmation.restaurant_id
    ):
        raise OrderConflictError(
            "CONFIRMATION_STALE",
            "Your cart changed after preview_order. Please preview again.",
            status_code=409,
        )

    rows = _load_cart_items_with_dishes(db, cart.id)
    if not rows:
        raise OrderConflictError(
            "EMPTY_CART",
            "Cart is empty. Please add dishes and preview again.",
            status_code=409,
        )

    expected_items = [
        {
            "dish_id": item["dish_id"],
            "quantity": item["quantity"],
            "unit_price": item["unit_price"],
            "line_total": item["line_total"],
        }
        for item in confirmation.items_snapshot
    ]
    actual_items = _snapshot_items_for_comparison(rows)
    if actual_items != expected_items:
        raise OrderConflictError(
            "AMOUNT_CHANGED",
            "Cart items or menu prices changed after preview_order. Please preview again.",
            status_code=409,
        )

    restaurant = db.get(Restaurant, confirmation.restaurant_id)
    if restaurant is None:
        raise OrderNotFoundError(f"Restaurant {confirmation.restaurant_id!r} not found.")

    raw_constraints = snap.get("constraints")
    constraints = (
        TemporaryConstraints.model_validate(raw_constraints)
        if raw_constraints is not None
        else None
    )

    decision = evaluate_cart_or_order(
        db,
        profile=profile,
        restaurant=restaurant,
        items=[(dish, item.quantity) for item, dish in rows],
        constraints=constraints,
        high_value_threshold=high_value_threshold,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    if not decision.allowed:
        raise OrderGuardrailError(decision, status_code=422)

    computed_total = decision.computed_total or 0
    if computed_total != confirmation.expected_total:
        raise OrderConflictError(
            "AMOUNT_CHANGED",
            "Order total changed after preview_order. Please preview again.",
            status_code=409,
        )

    needs_high_value = (
        confirmation.requires_high_value_approval or decision.requires_high_value_approval
    )
    needs_default_budget = decision.requires_default_budget_approval

    if needs_high_value and not high_value_approved:
        raise OrderConflictError(
            "HIGH_VALUE_APPROVAL_REQUIRED",
            (
                f"Order total ₹{computed_total} is above ₹{high_value_threshold}. "
                "Resubmit place_order with high_value_approved=true after explicit confirmation."
            ),
            status_code=409,
            requires_high_value_approval=True,
            requires_default_budget_approval=needs_default_budget,
        )

    if needs_default_budget and not default_budget_approved:
        raise OrderConflictError(
            "DEFAULT_BUDGET_APPROVAL_REQUIRED",
            (
                f"Order total ₹{computed_total} exceeds your default budget of "
                f"₹{profile.default_budget}. Resubmit with default_budget_approved=true."
            ),
            status_code=409,
            requires_high_value_approval=needs_high_value,
            requires_default_budget_approval=True,
        )

    # Atomic CAS confirmation consumption.
    consumed = db.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.id == confirmation.id,
            OrderConfirmation.user_id == user.id,
            OrderConfirmation.status == "PENDING",
            OrderConfirmation.cart_version == confirmation.cart_version,
        )
        .values(
            status="CONSUMED",
            consumed_at=now,
            high_value_approved=bool(high_value_approved and needs_high_value),
        )
    )
    if consumed.rowcount != 1:
        db.rollback()
        raise OrderConflictError(
            "CONFIRMATION_ALREADY_USED",
            "This order confirmation was already used, expired, or invalidated.",
            status_code=409,
        )

    # Atomic CAS cart clearing and version bump.
    cleared = db.execute(
        update(Cart)
        .where(Cart.id == cart.id, Cart.version == confirmation.cart_version)
        .values(version=confirmation.cart_version + 1, restaurant_id=None)
    )
    if cleared.rowcount != 1:
        db.rollback()
        raise OrderConflictError(
            "CONFIRMATION_STALE",
            "Your cart was modified concurrently while placing the order.",
            status_code=409,
        )
    db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))

    order = Order(
        order_number=_generate_order_number(),
        user_id=user.id,
        restaurant_id=restaurant.id,
        confirmation_id=confirmation.id,
        status="PLACED",
        subtotal=computed_total,
        delivery_fee=0,
        total_amount=computed_total,
        estimated_eta_minutes=confirmation.estimated_eta_minutes,
        delivery_address=profile.address_line,
        delivery_city=profile.city,
        delivery_lat=profile.lat,
        delivery_lng=profile.lng,
        placed_at=now,
    )
    db.add(order)

    try:
        db.flush()
        for item, dish in rows:
            db.add(
                OrderItem(
                    order_id=order.id,
                    dish_id=dish.id,
                    dish_name=dish.name,
                    veg_type=dish.veg_type,
                    jain_friendly=dish.jain_friendly,
                    allergens_snapshot=list(dish.allergens),
                    unit_price=dish.price,
                    quantity=item.quantity,
                    line_total=dish.price * item.quantity,
                )
            )
        db.add(
            OrderEvent(
                order_id=order.id,
                from_status=None,
                to_status="PLACED",
                message="Order placed successfully.",
                metadata_json={"confirmation_code": confirmation.confirmation_code},
                occurred_at=now,
            )
        )
        db.flush()
        record_preferences_from_order(db, order)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise OrderConflictError(
            "CONFIRMATION_ALREADY_USED",
            "This order confirmation has already been used.",
            status_code=409,
        ) from None

    db.refresh(order)
    return build_order_response(db, order)
