"""Persistent preference memory learned strictly from successful past orders."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.catalog import Dish, Restaurant
from app.models.commerce import Order, OrderItem
from app.models.user import Preference

_CUISINES_KEY = "favorite_cuisines"
_RESTAURANTS_KEY = "favorite_restaurants"
_DISHES_KEY = "favorite_dishes"
_SPICE_KEY = "spice_preference"
_SPEND_KEY = "spend_profile"
_STATS_KEY = "order_history_stats"


class FavoriteItemCount(BaseModel):
    id: str
    name: str
    count: int


class PreferenceSummaryResponse(BaseModel):
    """Typed summary of learned user ordering preferences (soft hints only)."""

    favorite_cuisines: list[str] = Field(default_factory=list)
    cuisine_counts: dict[str, int] = Field(default_factory=dict)
    favorite_restaurants: list[FavoriteItemCount] = Field(default_factory=list)
    favorite_dishes: list[FavoriteItemCount] = Field(default_factory=list)
    avg_spice: float | None = None
    avg_order_total: float | None = None
    total_orders: int = 0
    last_order_number: str | None = None


def _upsert_preference(
    db: Session,
    *,
    user_id: UUID,
    key: str,
    value: Any,
    confidence: float,
    source: str = "order_history",
) -> None:
    row = db.scalars(
        select(Preference).where(
            Preference.user_id == user_id,
            Preference.preference_key == key,
        )
    ).first()
    clamped = max(0.0, min(1.0, round(confidence, 3)))
    if row is None:
        db.add(
            Preference(
                user_id=user_id,
                preference_key=key,
                preference_value=value,
                source=source,
                confidence=clamped,
            )
        )
    else:
        row.preference_value = value
        row.source = source
        row.confidence = clamped


def _load_pref_map(db: Session, user_id: UUID) -> dict[str, Preference]:
    rows = db.scalars(
        select(Preference).where(
            Preference.user_id == user_id,
            Preference.source == "order_history",
        )
    ).all()
    return {row.preference_key: row for row in rows}


def record_preferences_from_order(db: Session, order: Order) -> None:
    """Update persistent preferences inside the active DB transaction after a placed order.

    Reads exclusively from trusted Order, OrderItem, Restaurant, and Dish records.
    """
    restaurant = db.get(Restaurant, order.restaurant_id)
    order_items = db.scalars(select(OrderItem).where(OrderItem.order_id == order.id)).all()
    existing = _load_pref_map(db, order.user_id)

    # Order count & last order number
    prev_stats = dict(existing[_STATS_KEY].preference_value) if _STATS_KEY in existing else {}
    total_orders = int(prev_stats.get("total_orders", 0)) + 1
    confidence = min(0.95, 0.5 + 0.1 * total_orders)
    _upsert_preference(
        db,
        user_id=order.user_id,
        key=_STATS_KEY,
        value={"total_orders": total_orders, "last_order_number": order.order_number},
        confidence=confidence,
    )

    # Favorite cuisines
    if restaurant is not None and restaurant.cuisine:
        cuisines = (
            dict(existing[_CUISINES_KEY].preference_value)
            if _CUISINES_KEY in existing
            else {}
        )
        cuisines[restaurant.cuisine] = int(cuisines.get(restaurant.cuisine, 0)) + 1
        _upsert_preference(
            db,
            user_id=order.user_id,
            key=_CUISINES_KEY,
            value=cuisines,
            confidence=confidence,
        )

        # Favorite restaurants
        rests = (
            dict(existing[_RESTAURANTS_KEY].preference_value)
            if _RESTAURANTS_KEY in existing
            else {}
        )
        cur_r = dict(rests.get(restaurant.id) or {"name": restaurant.name, "count": 0})
        cur_r["name"] = restaurant.name
        cur_r["count"] = int(cur_r.get("count", 0)) + 1
        rests[restaurant.id] = cur_r
        _upsert_preference(
            db,
            user_id=order.user_id,
            key=_RESTAURANTS_KEY,
            value=rests,
            confidence=confidence,
        )

    # Favorite dishes & average spice preference
    dishes_map = dict(existing[_DISHES_KEY].preference_value) if _DISHES_KEY in existing else {}
    prev_spice = dict(existing[_SPICE_KEY].preference_value) if _SPICE_KEY in existing else {}
    spice_sum = float(prev_spice.get("avg_spice", 0.0)) * int(prev_spice.get("samples", 0))
    spice_samples = int(prev_spice.get("samples", 0))

    for item in order_items:
        cur_d = dict(dishes_map.get(item.dish_id) or {"name": item.dish_name, "count": 0})
        cur_d["name"] = item.dish_name
        cur_d["count"] = int(cur_d.get("count", 0)) + int(item.quantity)
        dishes_map[item.dish_id] = cur_d

        dish = db.get(Dish, item.dish_id)
        if dish is not None:
            spice_sum += float(dish.spice_level) * int(item.quantity)
            spice_samples += int(item.quantity)

    if dishes_map:
        _upsert_preference(
            db,
            user_id=order.user_id,
            key=_DISHES_KEY,
            value=dishes_map,
            confidence=confidence,
        )
    if spice_samples > 0:
        _upsert_preference(
            db,
            user_id=order.user_id,
            key=_SPICE_KEY,
            value={
                "avg_spice": round(spice_sum / spice_samples, 2),
                "samples": spice_samples,
            },
            confidence=min(0.95, 0.4 + 0.08 * spice_samples),
        )

    # Spend profile
    prev_spend = dict(existing[_SPEND_KEY].preference_value) if _SPEND_KEY in existing else {}
    prev_count = int(prev_spend.get("orders_count", 0))
    prev_avg = float(prev_spend.get("avg_order_total", 0.0))
    new_count = prev_count + 1
    new_avg = round((prev_avg * prev_count + float(order.total_amount)) / new_count, 2)
    _upsert_preference(
        db,
        user_id=order.user_id,
        key=_SPEND_KEY,
        value={"avg_order_total": new_avg, "orders_count": new_count},
        confidence=confidence,
    )


def get_user_preference_summary(db: Session, user_id: UUID) -> PreferenceSummaryResponse:
    """Return learned ordering preferences for the authenticated user."""
    prefs = _load_pref_map(db, user_id)
    if not prefs:
        return PreferenceSummaryResponse()

    cuisine_counts: dict[str, int] = (
        {str(k): int(v) for k, v in prefs[_CUISINES_KEY].preference_value.items()}
        if _CUISINES_KEY in prefs and isinstance(prefs[_CUISINES_KEY].preference_value, dict)
        else {}
    )
    sorted_cuisines = [
        name for name, _cnt in sorted(cuisine_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    fav_rests: list[FavoriteItemCount] = []
    if _RESTAURANTS_KEY in prefs and isinstance(prefs[_RESTAURANTS_KEY].preference_value, dict):
        for rid, entry in prefs[_RESTAURANTS_KEY].preference_value.items():
            if isinstance(entry, dict):
                fav_rests.append(
                    FavoriteItemCount(
                        id=str(rid),
                        name=str(entry.get("name", rid)),
                        count=int(entry.get("count", 0)),
                    )
                )
        fav_rests.sort(key=lambda x: (-x.count, x.id))

    fav_dishes: list[FavoriteItemCount] = []
    if _DISHES_KEY in prefs and isinstance(prefs[_DISHES_KEY].preference_value, dict):
        for did, entry in prefs[_DISHES_KEY].preference_value.items():
            if isinstance(entry, dict):
                fav_dishes.append(
                    FavoriteItemCount(
                        id=str(did),
                        name=str(entry.get("name", did)),
                        count=int(entry.get("count", 0)),
                    )
                )
        fav_dishes.sort(key=lambda x: (-x.count, x.id))

    avg_spice: float | None = None
    if _SPICE_KEY in prefs and isinstance(prefs[_SPICE_KEY].preference_value, dict):
        raw_sp = prefs[_SPICE_KEY].preference_value.get("avg_spice")
        avg_spice = float(raw_sp) if raw_sp is not None else None

    avg_total: float | None = None
    if _SPEND_KEY in prefs and isinstance(prefs[_SPEND_KEY].preference_value, dict):
        raw_tot = prefs[_SPEND_KEY].preference_value.get("avg_order_total")
        avg_total = float(raw_tot) if raw_tot is not None else None

    stats = prefs[_STATS_KEY].preference_value if _STATS_KEY in prefs else {}
    return PreferenceSummaryResponse(
        favorite_cuisines=sorted_cuisines[:5],
        cuisine_counts=cuisine_counts,
        favorite_restaurants=fav_rests[:5],
        favorite_dishes=fav_dishes[:5],
        avg_spice=avg_spice,
        avg_order_total=avg_total,
        total_orders=int(stats.get("total_orders", 0)) if isinstance(stats, dict) else 0,
        last_order_number=(
            str(stats["last_order_number"])
            if isinstance(stats, dict) and stats.get("last_order_number")
            else None
        ),
    )


def clear_user_preferences(db: Session, user_id: UUID) -> int:
    """Delete all learned order_history preference rows owned by user_id."""
    res = db.execute(
        delete(Preference).where(
            Preference.user_id == user_id,
            Preference.source == "order_history",
        )
    )
    db.commit()
    return int(res.rowcount or 0)
