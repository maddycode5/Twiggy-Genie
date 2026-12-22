"""Authenticated REST endpoint exposing the central guardrail engine for pre-checks."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.catalog import Dish, Restaurant
from app.models.commerce import Cart, CartItem
from app.models.user import Profile, User
from app.schemas.guardrails import GuardrailCheckRequest, GuardrailDecision
from app.services.guardrails import evaluate_dish_addition

router = APIRouter(prefix="/api/guardrails", tags=["guardrails"])


@router.post("/check", response_model=GuardrailDecision)
def check_dish_guardrails(
    payload: GuardrailCheckRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> GuardrailDecision:
    """Validate adding a dish using trusted DB profile, cart, dish, and restaurant records."""
    profile = db.scalars(select(Profile).where(Profile.user_id == current_user.id)).first()
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User profile is required before running guardrail checks.",
        )

    row = db.execute(
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .where(Dish.id == payload.dish_id)
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dish {payload.dish_id!r} not found.",
        )
    dish, restaurant = row

    cart = db.scalars(select(Cart).where(Cart.user_id == current_user.id)).first()
    current_cart_total = 0
    active_restaurant_id: str | None = None
    if cart is not None and cart.restaurant_id is not None:
        active_restaurant_id = cart.restaurant_id
        cart_rows = db.execute(
            select(CartItem, Dish)
            .join(Dish, CartItem.dish_id == Dish.id)
            .where(CartItem.cart_id == cart.id)
        ).all()
        current_cart_total = sum(cart_dish.price * item.quantity for item, cart_dish in cart_rows)

    return evaluate_dish_addition(
        db,
        profile=profile,
        dish=dish,
        restaurant=restaurant,
        quantity=payload.quantity,
        current_cart_total=current_cart_total,
        active_restaurant_id=active_restaurant_id,
        constraints=payload.constraints,
        high_value_threshold=settings.high_value_order_threshold_inr,
        delivery_speed_kmh=settings.delivery_speed_kmh,
    )
