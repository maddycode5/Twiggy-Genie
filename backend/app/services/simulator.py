"""Persistent timestamp-driven order lifecycle simulator (reused by REST, SSE, and MCP).

Exact active lifecycle:
    PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED

Cancellation policy:
    Orders may be cancelled only while in PLACED or ACCEPTED status.
    Once PREPARING, OUT_FOR_DELIVERY, or DELIVERED, cancellation is refused.
    Cancelled orders are terminal and never advance.
"""

import math
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth.security import ensure_utc
from app.models.commerce import Order, OrderEvent
from app.models.user import User
from app.schemas.orders import OrderHistoryResponse, OrderTrackingResponse
from app.services.orders import OrderConflictError, OrderNotFoundError, build_order_response

ACTIVE_LIFECYCLE: tuple[str, ...] = (
    "PLACED",
    "ACCEPTED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
)

TERMINAL_STATUSES: frozenset[str] = frozenset({"DELIVERED", "CANCELLED"})
CANCELLABLE_ORDER_STATUSES: frozenset[str] = frozenset({"PLACED", "ACCEPTED"})

CANCELLATION_POLICY_TEXT = (
    "Orders can be cancelled while in PLACED or ACCEPTED status. "
    "Cancellation is not allowed once preparation begins "
    "(PREPARING, OUT_FOR_DELIVERY, or DELIVERED)."
)

_STAGE_TIMESTAMP_FIELD: dict[str, str] = {
    "ACCEPTED": "accepted_at",
    "PREPARING": "preparing_at",
    "OUT_FOR_DELIVERY": "out_for_delivery_at",
    "DELIVERED": "delivered_at",
}

_STAGE_MESSAGES: dict[str, str] = {
    "ACCEPTED": "Restaurant accepted your order.",
    "PREPARING": "Your order is being prepared.",
    "OUT_FOR_DELIVERY": "Your order is out for delivery.",
    "DELIVERED": "Your order has been delivered.",
}


def resolve_user_order(db: Session, order_ref: str, user_id: UUID) -> Order:
    """Resolve an order by UUID or order_number and enforce strict user ownership."""
    ref = order_ref.strip()
    if not ref:
        raise OrderNotFoundError("Order identifier is required.")

    order: Order | None = None
    try:
        parsed_uuid = UUID(ref)
    except ValueError:
        order = db.scalars(select(Order).where(Order.order_number == ref.upper())).first()
    else:
        order = db.get(Order, parsed_uuid)

    if order is None:
        raise OrderNotFoundError(f"Order {ref!r} not found.")
    if order.user_id != user_id:
        raise OrderConflictError(
            "ORDER_FORBIDDEN",
            "You do not have permission to access this order.",
            status_code=403,
        )
    return order


def sync_order_status(
    db: Session,
    order: Order,
    *,
    step_seconds: int = 15,
    now: datetime | None = None,
) -> Order:
    """Advance an active order deterministically from persisted placed_at timestamps.

    Safe across restarts and concurrent readers: terminal orders (CANCELLED / DELIVERED)
    never advance, and conditional UPDATE prevents racing with cancel_order.
    """
    if step_seconds < 1:
        raise ValueError("order_simulator_step_seconds must be at least 1.")

    if order.status in TERMINAL_STATUSES:
        return order

    current_time = ensure_utc(now or datetime.now(UTC))
    placed_at = ensure_utc(order.placed_at)
    elapsed_seconds = max(0.0, (current_time - placed_at).total_seconds())
    max_idx = len(ACTIVE_LIFECYCLE) - 1
    target_idx = min(max_idx, int(elapsed_seconds // step_seconds))
    current_idx = ACTIVE_LIFECYCLE.index(order.status)

    if target_idx <= current_idx:
        return order

    current_status = order.status
    target_status = ACTIVE_LIFECYCLE[target_idx]
    update_values: dict[str, object] = {"status": target_status}
    for idx in range(current_idx + 1, target_idx + 1):
        stage = ACTIVE_LIFECYCLE[idx]
        stage_ts = placed_at + timedelta(seconds=idx * step_seconds)
        update_values[_STAGE_TIMESTAMP_FIELD[stage]] = stage_ts

    # Atomic guard ensures a concurrent cancel_order is never overwritten.
    res = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.status == current_status)
        .values(**update_values)
    )
    if res.rowcount != 1:
        db.rollback()
        refreshed = db.get(Order, order.id)
        return refreshed if refreshed is not None else order

    for idx in range(current_idx + 1, target_idx + 1):
        prev_stage = ACTIVE_LIFECYCLE[idx - 1]
        stage = ACTIVE_LIFECYCLE[idx]
        stage_ts = placed_at + timedelta(seconds=idx * step_seconds)
        db.add(
            OrderEvent(
                order_id=order.id,
                from_status=prev_stage,
                to_status=stage,
                message=_STAGE_MESSAGES[stage],
                metadata_json={"simulated": True, "step_seconds": step_seconds},
                occurred_at=stage_ts,
            )
        )

    db.commit()
    db.refresh(order)
    return order


def build_tracking_response(
    db: Session,
    order: Order,
    *,
    step_seconds: int = 15,
    now: datetime | None = None,
) -> OrderTrackingResponse:
    """Build an OrderTrackingResponse from an already-synced Order."""
    base = build_order_response(db, order)
    current_time = ensure_utc(now or datetime.now(UTC))
    placed_at = ensure_utc(order.placed_at)
    is_terminal = order.status in TERMINAL_STATUSES

    if is_terminal:
        remaining_eta = 0
        next_status: str | None = None
        next_status_at: datetime | None = None
    else:
        idx = ACTIVE_LIFECYCLE.index(order.status)
        total_sim_seconds = (len(ACTIVE_LIFECYCLE) - 1) * step_seconds
        elapsed_seconds = max(0.0, (current_time - placed_at).total_seconds())
        remaining_ratio = max(0.0, (total_sim_seconds - elapsed_seconds) / total_sim_seconds)
        remaining_eta = max(1, math.ceil(order.estimated_eta_minutes * remaining_ratio))
        next_status = ACTIVE_LIFECYCLE[idx + 1]
        next_status_at = placed_at + timedelta(seconds=(idx + 1) * step_seconds)

    return OrderTrackingResponse(
        **base.model_dump(),
        remaining_eta_minutes=remaining_eta,
        cancellable=order.status in CANCELLABLE_ORDER_STATUSES,
        is_terminal=is_terminal,
        next_status=next_status,
        next_status_at=next_status_at,
        step_seconds=step_seconds,
        cancellation_policy=CANCELLATION_POLICY_TEXT,
    )


def track_order(
    db: Session,
    user: User,
    *,
    order_id: str,
    step_seconds: int = 15,
    now: datetime | None = None,
) -> OrderTrackingResponse:
    """Sync persisted simulator state and return live tracking for an owned order."""
    order = resolve_user_order(db, order_id, user.id)
    order = sync_order_status(db, order, step_seconds=step_seconds, now=now)
    return build_tracking_response(db, order, step_seconds=step_seconds, now=now)


def cancel_order(
    db: Session,
    user: User,
    *,
    order_id: str,
    reason: str | None = None,
    step_seconds: int = 15,
    now: datetime | None = None,
) -> OrderTrackingResponse:
    """Cancel an eligible order (PLACED or ACCEPTED only) after syncing current state."""
    current_time = ensure_utc(now or datetime.now(UTC))
    order = resolve_user_order(db, order_id, user.id)
    # Sync first so elapsed orders that already reached PREPARING cannot be cancelled.
    order = sync_order_status(db, order, step_seconds=step_seconds, now=current_time)

    if order.status == "CANCELLED":
        raise OrderConflictError(
            "ORDER_ALREADY_CANCELLED",
            "Order is already cancelled.",
            status_code=409,
        )
    if order.status not in CANCELLABLE_ORDER_STATUSES:
        raise OrderConflictError(
            "ORDER_NOT_CANCELLABLE",
            (
                f"Order cannot be cancelled while in {order.status} status. "
                f"{CANCELLATION_POLICY_TEXT}"
            ),
            status_code=409,
        )

    previous_status = order.status
    clean_reason = reason.strip() if reason and reason.strip() else "Cancelled by user."

    res = db.execute(
        update(Order)
        .where(
            Order.id == order.id,
            Order.user_id == user.id,
            Order.status == previous_status,
        )
        .values(
            status="CANCELLED",
            cancelled_at=current_time,
            cancellation_reason=clean_reason,
        )
    )
    if res.rowcount != 1:
        db.rollback()
        refreshed = resolve_user_order(db, str(order.id), user.id)
        if refreshed.status == "CANCELLED":
            raise OrderConflictError(
                "ORDER_ALREADY_CANCELLED",
                "Order is already cancelled.",
                status_code=409,
            )
        raise OrderConflictError(
            "ORDER_NOT_CANCELLABLE",
            f"Order status changed to {refreshed.status} and can no longer be cancelled.",
            status_code=409,
        )

    db.add(
        OrderEvent(
            order_id=order.id,
            from_status=previous_status,
            to_status="CANCELLED",
            message=f"Order cancelled: {clean_reason}",
            metadata_json={"cancelled_by": "user"},
            occurred_at=current_time,
        )
    )
    db.commit()
    db.refresh(order)
    return build_tracking_response(db, order, step_seconds=step_seconds, now=current_time)


def list_user_orders(
    db: Session,
    user: User,
    *,
    status_filter: str | None = None,
    limit: int = 20,
    offset: int = 0,
    step_seconds: int = 15,
    now: datetime | None = None,
) -> OrderHistoryResponse:
    """List authenticated user's orders newest-first, syncing any active orders first."""
    base_stmt = select(Order).where(Order.user_id == user.id)
    all_orders = db.scalars(
        base_stmt.order_by(Order.placed_at.desc(), Order.id.desc())
    ).all()

    synced: list[Order] = [
        sync_order_status(db, ord_row, step_seconds=step_seconds, now=now)
        for ord_row in all_orders
    ]
    if status_filter is not None and status_filter.strip():
        target = status_filter.strip().upper()
        synced = [o for o in synced if o.status == target]

    total = len(synced)
    page = synced[offset : offset + limit]
    return OrderHistoryResponse(
        total=total,
        limit=limit,
        offset=offset,
        orders=[
            build_tracking_response(db, ord_row, step_seconds=step_seconds, now=now)
            for ord_row in page
        ],
    )


def count_user_orders(db: Session, user_id: UUID) -> int:
    """Return total order count for a user."""
    return int(
        db.scalar(select(func.count()).select_from(Order).where(Order.user_id == user_id)) or 0
    )
