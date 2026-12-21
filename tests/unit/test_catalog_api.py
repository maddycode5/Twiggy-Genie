"""Tests for restaurant search, menu retrieval, Haversine ETA, and combined filters."""

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.cities import CITY_CENTROIDS
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db
from app.main import app
from app.models import Dish
from app.services.eta import estimate_delivery_eta, haversine_distance_km, travel_time_minutes

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
CLOSED_IDS = {"R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"}


@pytest.fixture
def catalog_env(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "catalog_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(db_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    with session_factory() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(delivery_speed_kmh=25.0)

    def _override_get_db() -> Generator[Session]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = lambda: settings

    client = TestClient(app)
    try:
        yield client, session_factory, settings
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_haversine_eta_math_and_speed_config() -> None:
    # Identical coordinates produce zero distance and zero travel time.
    assert haversine_distance_km(12.9716, 77.5946, 12.9716, 77.5946) == 0.0
    zero_est = estimate_delivery_eta(15, 12.9716, 77.5946, 12.9716, 77.5946, speed_kmh=25.0)
    assert zero_est.distance_km == 0.0
    assert zero_est.travel_minutes == 0
    assert zero_est.eta_minutes == 15

    # ~111.19 km per degree of latitude; at 25 km/h => ceil(111.19 / 25 * 60) = 267 min.
    dist = haversine_distance_km(12.0, 77.0, 13.0, 77.0)
    assert 111.0 < dist < 111.4
    assert travel_time_minutes(dist, 25.0) == 267
    assert travel_time_minutes(dist, 50.0) == 134

    with pytest.raises(ValueError):
        travel_time_minutes(5.0, 0.0)


def test_combined_filters_and_deterministic_ranking(
    catalog_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = catalog_env

    params = {
        "city": "bangalore",  # alias normalisation
        "diet": "veg",
        "exclude_allergens": ["Peanut,gluten", "dairy"],  # mixed comma + repeated syntax
        "min_spice": 3,
        "max_spice": 5,
        "min_price": 100,
        "max_price": 400,
        "min_rating": 3.5,
        "min_dish_rating": 3.2,
        "max_eta_minutes": 45,
        "sort_by": "eta_asc",
        "limit": 50,
    }
    first = client.get("/api/restaurants", params=params)
    second = client.get("/api/restaurants", params=params)
    assert first.status_code == 200
    assert second.status_code == 200

    body = first.json()
    assert body == second.json()  # 100% deterministic ordering
    assert body["applied_filters"]["city"] == "Bengaluru"
    assert body["applied_filters"]["exclude_allergens"] == ["dairy", "gluten", "peanut"]
    assert body["eta_origin"]["source"] == "city_fallback"
    assert body["delivery_speed_kmh"] == 25.0
    assert body["total_dishes"] > 0

    prev_eta = -1
    for dish in body["dishes"]:
        assert dish["veg_type"] == "veg"
        assert 3 <= dish["spice_level"] <= 5
        assert 100 <= dish["price"] <= 400
        assert dish["rating"] >= 3.2
        assert dish["restaurant"]["city"] == "Bengaluru"
        assert dish["restaurant"]["is_open"] is True
        assert dish["restaurant"]["rating"] >= 3.5
        assert dish["eta_minutes"] == dish["prep_minutes"] + dish["travel_minutes"]
        assert dish["eta_minutes"] <= 45
        assert set(dish["allergens"]).isdisjoint({"peanut", "gluten", "dairy"})
        assert "description" not in dish["restaurant"]
        assert dish["eta_minutes"] >= prev_eta
        prev_eta = dish["eta_minutes"]


def test_jain_eggetarian_cuisine_and_dish_name_filters(
    catalog_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = catalog_env

    jain = client.get("/api/restaurants", params={"city": "Delhi", "diet": "jain", "limit": 100})
    assert jain.status_code == 200
    assert jain.json()["total_dishes"] > 0
    for dish in jain.json()["dishes"]:
        assert dish["veg_type"] == "veg"
        assert dish["jain_friendly"] is True

    egg = client.get(
        "/api/restaurants",
        params={
            "city": "Mumbai",
            "diet": "eggetarian",
            "min_spice": 0,
            "max_spice": 0,
            "limit": 50,
        },
    )
    assert egg.status_code == 200
    for dish in egg.json()["dishes"]:
        assert dish["veg_type"] in {"veg", "egg"}
        assert dish["spice_level"] == 0

    dosa = client.get(
        "/api/restaurants",
        params={"cuisine": "South Indian", "dish_name": "dosa", "sort_by": "price_asc"},
    )
    assert dosa.status_code == 200
    dishes = dosa.json()["dishes"]
    assert len(dishes) > 0
    prices = [d["price"] for d in dishes]
    assert prices == sorted(prices)
    for d in dishes:
        assert "south indian" in d["restaurant"]["cuisine"].lower()
        assert "dosa" in d["name"].lower()

    # Rating descending order
    rated = client.get("/api/restaurants", params={"city": "Chennai", "sort_by": "rating_desc"})
    assert rated.status_code == 200
    ratings = [d["rating"] for d in rated.json()["dishes"]]
    assert ratings == sorted(ratings, reverse=True)


def test_closed_restaurants_and_unavailable_dishes(
    catalog_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = catalog_env

    # Mark D0001 temporarily unavailable.
    with session_factory() as db:
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.is_available = False
        db.commit()

    # Closed restaurants are excluded by default.
    open_search = client.get("/api/restaurants", params={"open_only": True, "limit": 100})
    assert open_search.status_code == 200
    assert all(r["id"] not in CLOSED_IDS for r in open_search.json()["restaurants"])

    # Closed restaurant menu can still be inspected and reports is_open=False.
    closed_menu = client.get("/api/restaurants/R013/menu")
    assert closed_menu.status_code == 200
    assert closed_menu.json()["restaurant"]["id"] == "R013"
    assert closed_menu.json()["restaurant"]["is_open"] is False
    assert closed_menu.json()["total_dishes"] == 25

    # Including closed restaurants increases total Bengaluru dish count by closed-restaurant menus.
    open_blr = client.get("/api/restaurants", params={"open_only": True, "city": "Bengaluru"})
    all_blr = client.get("/api/restaurants", params={"open_only": False, "city": "Bengaluru"})
    assert open_blr.status_code == 200
    assert all_blr.status_code == 200
    assert all_blr.json()["total_restaurants"] > open_blr.json()["total_restaurants"]
    assert all_blr.json()["total_dishes"] > open_blr.json()["total_dishes"]

    # Unavailable D0001 excluded by default on menu and search, visible with available_only=false.
    menu_default = client.get("/api/restaurants/R001/menu")
    assert menu_default.status_code == 200
    assert menu_default.json()["total_dishes"] == 24
    assert all(d["id"] != "D0001" for d in menu_default.json()["dishes"])

    menu_all = client.get("/api/restaurants/R001/menu", params={"available_only": False})
    assert menu_all.status_code == 200
    assert menu_all.json()["total_dishes"] == 25
    d0001_entry = next(d for d in menu_all.json()["dishes"] if d["id"] == "D0001")
    assert d0001_entry["is_available"] is False

    # Direct search excludes D0001 by default, returns it when available_only=false.
    hidden = client.get(
        "/api/restaurants",
        params={"city": "Bengaluru", "dish_name": "Mysore Masala Dosa", "limit": 100},
    )
    assert all(d["id"] != "D0001" for d in hidden.json()["dishes"])
    shown = client.get(
        "/api/restaurants",
        params={
            "city": "Bengaluru",
            "dish_name": "Mysore Masala Dosa",
            "available_only": False,
            "limit": 100,
        },
    )
    assert any(d["id"] == "D0001" for d in shown.json()["dishes"])


def test_empty_results_preserved_ids_and_validation_errors(
    catalog_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = catalog_env

    # Honest empty result matching dataset inconsistency #5 (no biryani dish name in Pune).
    empty_pune = client.get("/api/restaurants", params={"city": "Pune", "dish_name": "biryani"})
    assert empty_pune.status_code == 200
    assert empty_pune.json()["total_dishes"] == 0
    assert empty_pune.json()["total_restaurants"] == 0
    assert empty_pune.json()["dishes"] == []
    assert empty_pune.json()["restaurants"] == []

    # Unknown city returns empty result cleanly.
    unknown_city = client.get("/api/restaurants", params={"city": "Atlantis"})
    assert unknown_city.status_code == 200
    assert unknown_city.json()["total_dishes"] == 0

    # Original IDs preserved on single-resource lookups; raw description excluded on R007.
    r007 = client.get("/api/restaurants/R007")
    assert r007.status_code == 200
    assert r007.json()["id"] == "R007"
    assert "description" not in r007.json()

    d0001 = client.get("/api/dishes/D0001")
    assert d0001.status_code == 200
    assert d0001.json()["id"] == "D0001"
    assert d0001.json()["restaurant"]["id"] == "R001"
    assert "description" not in d0001.json()["restaurant"]

    # 404 on unknown restaurant / dish IDs.
    assert client.get("/api/restaurants/R999").status_code == 404
    assert client.get("/api/restaurants/R999/menu").status_code == 404
    assert client.get("/api/dishes/D9999").status_code == 404

    # 422 on invalid filter combinations.
    assert (
        client.get("/api/restaurants", params={"min_price": 500, "max_price": 200}).status_code
        == 422
    )
    assert (
        client.get("/api/restaurants", params={"min_spice": 4, "max_spice": 1}).status_code == 422
    )
    assert client.get("/api/restaurants", params={"lat": 12.9}).status_code == 422
    assert client.get("/api/restaurants", params={"max_eta_minutes": 25}).status_code == 422


def test_profile_eta_origin_and_optional_auth_behavior(
    catalog_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = catalog_env

    token = client.post(
        "/api/eval/token",
        json={
            "diet": "veg",
            "allergens": [],
            "city": "Bengaluru",
            "lat": 13.04221,
            "lng": 77.61355,  # Exact R001 coordinates => 0 travel minutes
        },
    ).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Uses profile coordinates by default when no city conflict exists.
    d0001 = client.get("/api/dishes/D0001", headers=headers)
    assert d0001.status_code == 200
    assert d0001.json()["distance_km"] == 0.0
    assert d0001.json()["travel_minutes"] == 0
    assert d0001.json()["eta_minutes"] == d0001.json()["prep_minutes"]

    # Querying another city without explicit lat/lng switches ETA origin to that city's centroid.
    delhi = client.get("/api/restaurants", params={"city": "Delhi"}, headers=headers)
    assert delhi.status_code == 200
    assert delhi.json()["eta_origin"]["source"] == "city_fallback"
    assert delhi.json()["eta_origin"]["lat"] == CITY_CENTROIDS["delhi"].lat

    # Explicit lat/lng takes highest priority.
    explicit = client.get(
        "/api/restaurants",
        params={"city": "Bengaluru", "lat": 12.9716, "lng": 77.5946},
        headers=headers,
    )
    assert explicit.status_code == 200
    assert explicit.json()["eta_origin"]["source"] == "request"

    # Malformed or invalid Bearer token is rejected (never silently treated as anonymous).
    bad = client.get("/api/restaurants/R001/menu", headers={"Authorization": "Bearer twg_eval_bad"})
    assert bad.status_code == 401
