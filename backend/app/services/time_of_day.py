"""Pure time-of-day meal slot inference and soft ranking hints."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_IST = timezone(timedelta(hours=5, minutes=30))


@dataclass(frozen=True)
class MealSlotSpec:
    slot: str
    label: str
    preferred_cuisines: tuple[str, ...]
    keywords: tuple[str, ...]
    prefer_fast_prep: bool = False


MEAL_SLOTS: dict[str, MealSlotSpec] = {
    "breakfast": MealSlotSpec(
        slot="breakfast",
        label="Breakfast",
        preferred_cuisines=("South Indian", "Healthy"),
        keywords=("dosa", "idli", "upma", "paratha", "poha", "vada", "uttapam", "pongal"),
        prefer_fast_prep=True,
    ),
    "lunch": MealSlotSpec(
        slot="lunch",
        label="Lunch",
        preferred_cuisines=("North Indian", "Biryani", "South Indian", "Healthy"),
        keywords=("thali", "biryani", "rice", "dal", "roti", "paneer", "bowl", "curry"),
    ),
    "evening_snacks": MealSlotSpec(
        slot="evening_snacks",
        label="Evening Snacks",
        preferred_cuisines=("Street Food", "Desserts", "South Indian"),
        keywords=("chaat", "samosa", "vada", "pav", "tikki", "bhaji", "roll", "dosa"),
        prefer_fast_prep=True,
    ),
    "dinner": MealSlotSpec(
        slot="dinner",
        label="Dinner",
        preferred_cuisines=("North Indian", "Biryani", "Chinese", "South Indian", "Seafood"),
        keywords=("biryani", "curry", "paneer", "masala", "noodles", "fried rice", "dosa"),
    ),
    "late_night": MealSlotSpec(
        slot="late_night",
        label="Late Night Cravings",
        preferred_cuisines=("Street Food", "Biryani", "Desserts", "Chinese"),
        keywords=("biryani", "roll", "pav", "noodles", "gulab", "rasmalai", "chaat"),
        prefer_fast_prep=True,
    ),
}


def resolve_meal_slot(
    meal_slot: str | None = None,
    *,
    local_hour: int | None = None,
) -> MealSlotSpec:
    """Resolve an explicit meal_slot name or infer one from local hour (defaults IST)."""
    if meal_slot:
        key = meal_slot.strip().lower().replace("-", "_").replace(" ", "_")
        if key in MEAL_SLOTS:
            return MEAL_SLOTS[key]
    hour = local_hour if local_hour is not None else datetime.now(_IST).hour
    hour = max(0, min(23, int(hour)))
    if 5 <= hour <= 10:
        return MEAL_SLOTS["breakfast"]
    if 11 <= hour <= 15:
        return MEAL_SLOTS["lunch"]
    if 16 <= hour <= 18:
        return MEAL_SLOTS["evening_snacks"]
    if 19 <= hour <= 22:
        return MEAL_SLOTS["dinner"]
    return MEAL_SLOTS["late_night"]


def meal_slot_score(
    spec: MealSlotSpec,
    *,
    cuisine: str,
    dish_name: str,
    prep_minutes: int,
    preferred_cuisines: tuple[str, ...] = (),
) -> int:
    """Return a non-negative soft ranking boost (higher is better; never filters out dishes)."""
    score = 0
    cuisine_low = cuisine.strip().lower()
    name_low = dish_name.strip().lower()

    # Ordinal priority gives each meal slot a distinct top cuisine (e.g. Breakfast vs Snacks).
    for idx, preferred in enumerate(spec.preferred_cuisines):
        if cuisine_low == preferred.lower():
            score += max(1, 3 - idx)
            break
    if any(kw in name_low for kw in spec.keywords):
        score += 2
    if spec.prefer_fast_prep and prep_minutes <= 18:
        score += 1
    if preferred_cuisines and any(cuisine_low == c.lower() for c in preferred_cuisines):
        score += 3
    return score
