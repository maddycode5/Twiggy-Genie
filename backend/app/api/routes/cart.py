"""Authenticated REST API routes for persistent user-specific carts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.ownership import get_owned_or_403
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.commerce import Cart
from app.models.user import User
from app.schemas.cart import (
    CartAddRequest,
    CartErrorPayload,
    CartReplaceRequest,
    CartResponse,
    CartUpdateRequest,
)
from app.services.cart import (
    CartConflictError,
    CartGuardrailError,
    CartNotFoundError,
    add_item_to_cart,
    clear_cart,
    remove_cart_item,
    replace_cart_item,
    update_cart_item_quantity,
    view_cart,
    view_cart_snapshot,
)

router = APIRouter(prefix="/api", tags=["cart"])


def _guardrail_error_response(exc: CartGuardrailError) -> JSONResponse:
    payload = CartErrorPayload(
        detail=exc.message,
        code=exc.code,
        requires_restaurant_switch_approval=exc.requires_restaurant_switch_approval,
        decision=exc.decision,
    )
    return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))


def _conflict_error_response(exc: CartConflictError) -> JSONResponse:
    payload = CartErrorPayload(detail=exc.message, code=exc.code)
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content=payload.model_dump(mode="json"),
    )


@router.get("/cart", response_model=CartResponse)
def get_my_cart(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse:
    """View the authenticated user's cart with live database-derived prices and totals."""
    try:
        return view_cart(
            db,
            current_user,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/carts/{cart_id}", response_model=CartResponse)
def get_cart_by_id(
    cart_id: UUID,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse:
    """Fetch a cart by ID enforcing strict ownership (403 on cross-user access)."""
    cart = get_owned_or_403(db, Cart, cart_id, current_user.id, resource_name="cart")
    try:
        return view_cart_snapshot(
            db,
            cart=cart,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/cart/items", response_model=CartResponse)
def add_cart_item_route(
    payload: CartAddRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse | JSONResponse:
    """Add a dish (or merge quantity) after validating all guardrails."""
    try:
        return add_item_to_cart(
            db,
            current_user,
            dish_id=payload.dish_id,
            quantity=payload.quantity,
            confirm_switch_restaurant=payload.confirm_switch_restaurant,
            expected_version=payload.expected_version,
            constraints=payload.constraints,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CartConflictError as exc:
        return _conflict_error_response(exc)
    except CartGuardrailError as exc:
        return _guardrail_error_response(exc)


@router.patch("/cart/items/{dish_id}", response_model=CartResponse)
@router.put("/cart/items/{dish_id}", response_model=CartResponse)
def update_cart_item_route(
    dish_id: str,
    payload: CartUpdateRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse | JSONResponse:
    """Update the quantity of an existing dish in the caller's cart."""
    try:
        return update_cart_item_quantity(
            db,
            current_user,
            dish_id=dish_id,
            quantity=payload.quantity,
            expected_version=payload.expected_version,
            constraints=payload.constraints,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CartConflictError as exc:
        return _conflict_error_response(exc)
    except CartGuardrailError as exc:
        return _guardrail_error_response(exc)


@router.delete("/cart/items/{dish_id}", response_model=CartResponse)
def remove_cart_item_route(
    dish_id: str,
    expected_version: Annotated[int | None, Query(ge=1)] = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse | JSONResponse:
    """Remove an item from the caller's cart."""
    try:
        return remove_cart_item(
            db,
            current_user,
            dish_id=dish_id,
            expected_version=expected_version,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CartConflictError as exc:
        return _conflict_error_response(exc)


@router.post("/cart/replace", response_model=CartResponse)
def replace_cart_item_route(
    payload: CartReplaceRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse | JSONResponse:
    """Substitute one dish in the caller's cart with another validated dish."""
    try:
        return replace_cart_item(
            db,
            current_user,
            old_dish_id=payload.old_dish_id,
            new_dish_id=payload.new_dish_id,
            quantity=payload.quantity,
            confirm_switch_restaurant=payload.confirm_switch_restaurant,
            expected_version=payload.expected_version,
            constraints=payload.constraints,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CartConflictError as exc:
        return _conflict_error_response(exc)
    except CartGuardrailError as exc:
        return _guardrail_error_response(exc)


@router.delete("/cart", response_model=CartResponse)
def clear_cart_route(
    expected_version: Annotated[int | None, Query(ge=1)] = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> CartResponse | JSONResponse:
    """Clear all items from the caller's cart."""
    try:
        return clear_cart(
            db,
            current_user,
            expected_version=expected_version,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
    except CartNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CartConflictError as exc:
        return _conflict_error_response(exc)
