"""Idempotent JSON dataset seeder for Twiggy Genie (restaurants & dishes only).

Intentionally excludes intents.json — intents.json is reserved strictly for evaluation.
"""

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT, get_settings
from app.db.session import get_session_factory
from app.models.catalog import Dish, Restaurant

REQUIRED_RESTAURANT_FIELDS = {
    "id",
    "name",
    "city",
    "cuisine",
    "description",
    "lat",
    "lng",
    "rating",
    "open_hours",
    "is_open",
    "price_band",
}

REQUIRED_DISH_FIELDS = {
    "id",
    "restaurant_id",
    "name",
    "veg_type",
    "jain_friendly",
    "spice_level",
    "allergens",
    "price",
    "prep_minutes",
    "rating",
}

EXPECTED_RESTAURANTS = 120
EXPECTED_DISHES = 3000
EXPECTED_CITIES = 6
EXPECTED_CLOSED_RESTAURANTS = 9
EXPECTED_DISHES_PER_RESTAURANT = 25


@dataclass(frozen=True)
class SeedSummary:
    """Counts reported by an idempotent catalogue seed run."""

    restaurants_inserted: int
    restaurants_updated: int
    dishes_inserted: int
    dishes_updated: int
    total_restaurants: int
    total_dishes: int
    cities: list[str]
    closed_restaurants: int
    closed_restaurant_ids: list[str]


def resolve_dataset_dir(dataset_dir: str | Path | None = None) -> Path:
    """Resolve the dataset directory path relative to the repo root if needed."""
    raw = Path(dataset_dir or get_settings().dataset_dir)
    return raw if raw.is_absolute() else (REPO_ROOT / raw).resolve()


def _load_json_records(path: Path, required_fields: set[str], label: str) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError(f"Expected JSON array in {path}, got {type(payload).__name__}")

    seen_ids: set[str] = set()
    for idx, row in enumerate(payload):
        if not isinstance(row, dict):
            raise ValueError(f"{label}[{idx}] must be a JSON object")
        missing = required_fields - row.keys()
        if missing:
            raise ValueError(f"{label}[{idx}] missing required fields: {sorted(missing)}")
        row_id = row["id"]
        if not isinstance(row_id, str) or not row_id:
            raise ValueError(f"{label}[{idx}] has invalid id: {row_id!r}")
        if row_id in seen_ids:
            raise ValueError(f"Duplicate {label} id in dataset: {row_id}")
        seen_ids.add(row_id)

    return payload


def verify_catalog_integrity(session: Session) -> dict[str, Any]:
    """Assert expected catalogue counts and structural invariants in the database."""
    total_restaurants = session.scalar(select(func.count()).select_from(Restaurant)) or 0
    total_dishes = session.scalar(select(func.count()).select_from(Dish)) or 0
    cities = sorted(session.scalars(select(Restaurant.city).distinct()).all())
    closed_ids = sorted(
        session.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(False))).all()
    )
    orphan_dishes = (
        session.scalar(
            select(func.count())
            .select_from(Dish)
            .outerjoin(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.id.is_(None))
        )
        or 0
    )
    per_restaurant_counts = dict(
        session.execute(select(Dish.restaurant_id, func.count()).group_by(Dish.restaurant_id)).all()
    )
    non_veg_jain = (
        session.scalar(
            select(func.count())
            .select_from(Dish)
            .where(Dish.jain_friendly.is_(True), Dish.veg_type != "veg")
        )
        or 0
    )

    if total_restaurants != EXPECTED_RESTAURANTS:
        raise ValueError(f"Expected {EXPECTED_RESTAURANTS} restaurants, got {total_restaurants}")
    if total_dishes != EXPECTED_DISHES:
        raise ValueError(f"Expected {EXPECTED_DISHES} dishes, got {total_dishes}")
    if len(cities) != EXPECTED_CITIES:
        raise ValueError(f"Expected {EXPECTED_CITIES} cities, got {len(cities)} ({cities})")
    if len(closed_ids) != EXPECTED_CLOSED_RESTAURANTS:
        raise ValueError(
            f"Expected {EXPECTED_CLOSED_RESTAURANTS} closed restaurants, got {len(closed_ids)}"
        )
    if orphan_dishes != 0:
        raise ValueError(f"Found {orphan_dishes} orphan dishes without a valid restaurant")
    if non_veg_jain != 0:
        raise ValueError(f"Found {non_veg_jain} jain_friendly dishes that are not veg")

    restaurant_ids = set(session.scalars(select(Restaurant.id)).all())
    mismatched_counts = {
        rid: per_restaurant_counts.get(rid, 0)
        for rid in sorted(restaurant_ids)
        if per_restaurant_counts.get(rid, 0) != EXPECTED_DISHES_PER_RESTAURANT
    }
    if mismatched_counts:
        raise ValueError(
            f"Expected {EXPECTED_DISHES_PER_RESTAURANT} dishes per restaurant; "
            f"mismatches: {mismatched_counts}"
        )

    return {
        "total_restaurants": total_restaurants,
        "total_dishes": total_dishes,
        "cities": cities,
        "closed_restaurants": len(closed_ids),
        "closed_restaurant_ids": closed_ids,
    }


def seed_catalog(
    session: Session,
    dataset_dir: str | Path | None = None,
    *,
    verify: bool = True,
) -> SeedSummary:
    """Idempotently seed restaurants.json and dishes.json into the database.

    Preserves all original string IDs (R001-R120, D0001-D3000) and fields verbatim,
    including raw untrusted restaurant descriptions. Never reads intents.json.
    """
    resolved_dir = resolve_dataset_dir(dataset_dir)
    restaurants_data = _load_json_records(
        resolved_dir / "restaurants.json",
        REQUIRED_RESTAURANT_FIELDS,
        "restaurants",
    )
    dishes_data = _load_json_records(
        resolved_dir / "dishes.json",
        REQUIRED_DISH_FIELDS,
        "dishes",
    )

    restaurant_id_set = {row["id"] for row in restaurants_data}
    for row in dishes_data:
        if row["restaurant_id"] not in restaurant_id_set:
            raise ValueError(
                f"Dish {row['id']} references unknown restaurant_id {row['restaurant_id']}"
            )

    existing_restaurants = {r.id: r for r in session.scalars(select(Restaurant)).all()}
    restaurants_inserted = 0
    restaurants_updated = 0

    for row in restaurants_data:
        existing = existing_restaurants.get(row["id"])
        values = {
            "name": row["name"],
            "city": row["city"],
            "cuisine": row["cuisine"],
            "description": row["description"],
            "lat": float(row["lat"]),
            "lng": float(row["lng"]),
            "rating": float(row["rating"]),
            "open_hours": row["open_hours"],
            "is_open": bool(row["is_open"]),
            "price_band": int(row["price_band"]),
        }
        if existing is None:
            session.add(Restaurant(id=row["id"], **values))
            restaurants_inserted += 1
        elif any(getattr(existing, key) != val for key, val in values.items()):
            for key, val in values.items():
                setattr(existing, key, val)
            restaurants_updated += 1

    # Flush restaurants first so dish foreign keys always succeed.
    session.flush()

    existing_dishes = {d.id: d for d in session.scalars(select(Dish)).all()}
    dishes_inserted = 0
    dishes_updated = 0

    for row in dishes_data:
        existing = existing_dishes.get(row["id"])
        values = {
            "restaurant_id": row["restaurant_id"],
            "name": row["name"],
            "veg_type": row["veg_type"],
            "jain_friendly": bool(row["jain_friendly"]),
            "spice_level": int(row["spice_level"]),
            "allergens": list(row["allergens"]),
            "price": int(row["price"]),
            "prep_minutes": int(row["prep_minutes"]),
            "rating": float(row["rating"]),
        }
        if existing is None:
            session.add(Dish(id=row["id"], is_available=True, **values))
            dishes_inserted += 1
        elif any(getattr(existing, key) != val for key, val in values.items()):
            for key, val in values.items():
                setattr(existing, key, val)
            dishes_updated += 1

    session.commit()

    stats = verify_catalog_integrity(session) if verify else {
        "total_restaurants": session.scalar(select(func.count()).select_from(Restaurant)) or 0,
        "total_dishes": session.scalar(select(func.count()).select_from(Dish)) or 0,
        "cities": sorted(session.scalars(select(Restaurant.city).distinct()).all()),
        "closed_restaurants": len(
            session.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(False))).all()
        ),
        "closed_restaurant_ids": sorted(
            session.scalars(select(Restaurant.id).where(Restaurant.is_open.is_(False))).all()
        ),
    }

    return SeedSummary(
        restaurants_inserted=restaurants_inserted,
        restaurants_updated=restaurants_updated,
        dishes_inserted=dishes_inserted,
        dishes_updated=dishes_updated,
        **stats,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotently seed Twiggy Genie catalogue JSON.")
    parser.add_argument(
        "--dataset-dir",
        type=str,
        default=None,
        help="Path to twiggy_genie_v1 directory (defaults to DATASET_DIR setting).",
    )
    args = parser.parse_args()

    session_factory = get_session_factory()
    with session_factory() as session:
        summary = seed_catalog(session, dataset_dir=args.dataset_dir, verify=True)

    print(json.dumps(asdict(summary), indent=2))


if __name__ == "__main__":
    main()
