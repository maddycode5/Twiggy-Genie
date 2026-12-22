"""Authenticated REST and SSE routes for orders, tracking, cancellation, and history."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import get_current_user
from app.core.config import Settings, get_settings
from app.db.session import get_db, get_db_session_factory
from app.models.user import User
from app.schemas.orders import (
    CancelOrderRequest,
    OrderErrorPayload,
    OrderHistoryResponse,
    OrderPreviewResponse,
    OrderTrackingResponse,
    PlaceOrderRequest,
    PreviewOrderRequest,
)
from app.services.orders import (
    OrderConflictError,
    OrderGuardrailError,
    OrderNotFoundError,
    place_order,
    preview_order,
)
from app.services.simulator import (
    TERMINAL_STATUSES,
    cancel_order,
    list_user_orders,
    resolve_user_order,
    track_order,
)

router = APIRouter(prefix="/api/orders", tags=["orders"])


def _conflict_response(exc: OrderConflictError) -> JSONResponse:
    payload = OrderErrorPayload(
        detail=exc.message,
        code=exc.code,
        requires_high_value_approval=exc.requires_high_value_approval,
        requires_default_budget_approval=exc.requires_default_budget_approval,
    )
    return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))


def _guardrail_response(exc: OrderGuardrailError) -> JSONResponse:
    payload = OrderErrorPayload(
        detail=exc.message,
        code=exc.code,
        decision=exc.decision,
    )
    return JSONResponse(status_code=exc.status_code, content=payload.model_dump(mode="json"))


def _format_sse_event(event_name: str, data_json: str) -> str:
    return f"event: {event_name}\ndata: {data_json}\n\n"


@router.get("", response_model=OrderHistoryResponse)
def get_order_history(
    status_filter: Annotated[str | None, Query(alias="status", max_length=24)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrderHistoryResponse:
    """List the authenticated user's order history with live simulated status sync."""
    return list_user_orders(
        db,
        current_user,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
        step_seconds=settings.order_simulator_step_seconds,
    )


@router.post("/preview", response_model=OrderPreviewResponse)
def preview_order_route(
    payload: PreviewOrderRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrderPreviewResponse | JSONResponse:
    """Revalidate cart and return itemised preview, total, ETA, confirmation_id, and expiry."""
    constraints = payload.constraints if payload is not None else None
    try:
        return preview_order(
            db,
            current_user,
            constraints=constraints,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
            confirmation_expiry_minutes=settings.confirmation_expiry_minutes,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderConflictError as exc:
        return _conflict_response(exc)
    except OrderGuardrailError as exc:
        return _guardrail_response(exc)


@router.post("", response_model=OrderTrackingResponse, status_code=status.HTTP_201_CREATED)
def place_order_route(
    payload: PlaceOrderRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrderTrackingResponse | JSONResponse:
    """Atomically place an order using a valid confirmation_id from preview_order."""
    try:
        placed = place_order(
            db,
            current_user,
            confirmation_id=payload.confirmation_id,
            high_value_approved=payload.high_value_approved,
            default_budget_approved=payload.default_budget_approved,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            high_value_threshold=settings.high_value_order_threshold_inr,
        )
        return track_order(
            db,
            current_user,
            order_id=str(placed.id),
            step_seconds=settings.order_simulator_step_seconds,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderConflictError as exc:
        return _conflict_response(exc)
    except OrderGuardrailError as exc:
        return _guardrail_response(exc)


@router.get("/{order_ref}", response_model=OrderTrackingResponse)
@router.get("/{order_ref}/track", response_model=OrderTrackingResponse)
def track_order_route(
    order_ref: str,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrderTrackingResponse | JSONResponse:
    """Track an owned order by UUID or order_number, advancing persisted simulator status."""
    try:
        return track_order(
            db,
            current_user,
            order_id=order_ref,
            step_seconds=settings.order_simulator_step_seconds,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderConflictError as exc:
        return _conflict_response(exc)


@router.post("/{order_ref}/cancel", response_model=OrderTrackingResponse)
def cancel_order_route(
    order_ref: str,
    payload: CancelOrderRequest | None = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> OrderTrackingResponse | JSONResponse:
    """Cancel an owned order if it is still in PLACED or ACCEPTED status."""
    reason = payload.reason if payload is not None else None
    try:
        return cancel_order(
            db,
            current_user,
            order_id=order_ref,
            reason=reason,
            step_seconds=settings.order_simulator_step_seconds,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderConflictError as exc:
        return _conflict_response(exc)


@router.get("/{order_ref}/events", response_model=None)
async def stream_order_events(
    order_ref: str,
    request: Request,
    poll_interval_seconds: Annotated[float | None, Query(gt=0.02, le=10.0)] = None,
    max_events: Annotated[int | None, Query(ge=1, le=50)] = None,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    session_factory: sessionmaker[Session] = Depends(get_db_session_factory),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> StreamingResponse | JSONResponse:
    """Stream authenticated SSE order status updates until DELIVERED or CANCELLED."""
    # Validate existence and ownership before opening the SSE stream.
    try:
        order = resolve_user_order(db, order_ref, current_user.id)
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OrderConflictError as exc:
        return _conflict_response(exc)

    resolved_order_id = str(order.id)
    step_seconds = settings.order_simulator_step_seconds
    interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else min(1.0, max(0.2, step_seconds / 10.0))
    )

    async def _event_generator() -> AsyncIterator[str]:
        last_status: str | None = None
        emitted = 0
        while True:
            if await request.is_disconnected():
                break

            with session_factory() as stream_db:
                owner = stream_db.get(User, current_user.id)
                if owner is None:
                    break
                snapshot = track_order(
                    stream_db,
                    owner,
                    order_id=resolved_order_id,
                    step_seconds=step_seconds,
                )

            if snapshot.status != last_status:
                last_status = snapshot.status
                emitted += 1
                yield _format_sse_event("order_status", snapshot.model_dump_json())

            if snapshot.status in TERMINAL_STATUSES:
                break
            if max_events is not None and emitted >= max_events:
                break

            await asyncio.sleep(interval)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
