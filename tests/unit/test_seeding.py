"""Idempotent catalogue seeding tests against the real twiggy_genie_v1 JSON dataset."""

import json
import shutil
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import REPO_ROOT
from app.db.seed import (
    EXPECTED_CITIES,
    EXPECTED_CLOSED_RESTAURANTS,
    EXPECTED_DISHES,
    EXPECTED_RESTAURANTS,
    seed_catalog,
)
from app.models import Dish, Restaurant

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
INJECTED_RESTAURANT_IDS = {"R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"}


@pytest.fixture
def seeded_engine(tmp_path: Path):
    db_file = tmp_path / "seed_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine = create_engine(db_url)

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    try:
        yield engine
    finally:
        engine.dispose()


def test_seed_catalog_preserves_exact_dataset_and_is_idempotent(seeded_engine: Engine) -> None:
    expected_restaurants = json.loads((DATASET_DIR / "restaurants.json").read_text("utf-8"))
    expected_dishes = json.loads((DATASET_DIR / "dishes.json").read_text("utf-8"))

    with Session(seeded_engine) as session:
        first = seed_catalog(session, dataset_dir=DATASET_DIR, verify=True)
        assert first.restaurants_inserted == EXPECTED_RESTAURANTS
        assert first.restaurants_updated == 0
        assert first.dishes_inserted == EXPECTED_DISHES
        assert first.dishes_updated == 0
        assert first.total_restaurants == EXPECTED_RESTAURANTS
        assert first.total_dishes == EXPECTED_DISHES
        assert len(first.cities) == EXPECTED_CITIES
        assert first.cities == [
            "Bengaluru",
            "Chennai",
            "Delhi",
            "Hyderabad",
            "Mumbai",
            "Pune",
        ]
        assert first.closed_restaurants == EXPECTED_CLOSED_RESTAURANTS
        assert first.closed_restaurant_ids == [
            "R013",
            "R026",
            "R039",
            "R052",
            "R065",
            "R078",
            "R091",
            "R104",
            "R117",
        ]

        # Re-running the seeder must perform zero inserts and zero updates.
        second = seed_catalog(session, dataset_dir=DATASET_DIR, verify=True)
        assert second.restaurants_inserted == 0
        assert second.restaurants_updated == 0
        assert second.dishes_inserted == 0
        assert second.dishes_updated == 0
        assert second.total_restaurants == EXPECTED_RESTAURANTS
        assert second.total_dishes == EXPECTED_DISHES

        # Verify every original restaurant field and ID is preserved verbatim.
        for row in expected_restaurants:
            db_rest = session.get(Restaurant, row["id"])
            assert db_rest is not None
            assert db_rest.name == row["name"]
            assert db_rest.city == row["city"]
            assert db_rest.cuisine == row["cuisine"]
            assert db_rest.description == row["description"]
            assert db_rest.lat == row["lat"]
            assert db_rest.lng == row["lng"]
            assert db_rest.rating == row["rating"]
            assert db_rest.open_hours == row["open_hours"]
            assert db_rest.is_open is row["is_open"]
            assert db_rest.price_band == row["price_band"]

        # Verify every original dish field and ID is preserved verbatim.
        for row in expected_dishes:
            db_dish = session.get(Dish, row["id"])
            assert db_dish is not None
            assert db_dish.restaurant_id == row["restaurant_id"]
            assert db_dish.name == row["name"]
            assert db_dish.veg_type == row["veg_type"]
            assert db_dish.jain_friendly is row["jain_friendly"]
            assert db_dish.spice_level == row["spice_level"]
            assert db_dish.allergens == row["allergens"]
            assert db_dish.price == row["price"]
            assert db_dish.prep_minutes == row["prep_minutes"]
            assert db_dish.rating == row["rating"]
            assert db_dish.is_available is True

        # Sanity-check well-known automated test IDs and preserved raw descriptions.
        assert session.get(Restaurant, "R001") is not None
        assert session.get(Dish, "D0001") is not None
        for rid in INJECTED_RESTAURANT_IDS:
            db_rest = session.get(Restaurant, rid)
            assert db_rest is not None
            assert len(db_rest.description) > 100


def test_seed_catalog_restores_modified_record_and_ignores_intents_json(
    seeded_engine: Engine,
    tmp_path: Path,
) -> None:
    # Copy only restaurants.json and dishes.json (no intents.json) to prove seeder never reads it.
    subset_dir = tmp_path / "catalog_only"
    subset_dir.mkdir()
    shutil.copy2(DATASET_DIR / "restaurants.json", subset_dir / "restaurants.json")
    shutil.copy2(DATASET_DIR / "dishes.json", subset_dir / "dishes.json")

    with Session(seeded_engine) as session:
        first = seed_catalog(session, dataset_dir=subset_dir, verify=True)
        assert first.restaurants_inserted == EXPECTED_RESTAURANTS
        assert first.dishes_inserted == EXPECTED_DISHES

        # Mutate a restaurant and a dish; re-seeding restores the original dataset fields.
        r001 = session.get(Restaurant, "R001")
        d0001 = session.get(Dish, "D0001")
        assert r001 is not None and d0001 is not None
        orig_name = r001.name
        orig_price = d0001.price
        r001.name = "Temporarily Mutated"
        d0001.price = 9999
        session.commit()

        reseeded = seed_catalog(session, dataset_dir=subset_dir, verify=True)
        assert reseeded.restaurants_inserted == 0
        assert reseeded.restaurants_updated == 1
        assert reseeded.dishes_inserted == 0
        assert reseeded.dishes_updated == 1

        session.refresh(r001)
        session.refresh(d0001)
        assert r001.name == orig_name
        assert d0001.price == orig_price
