"""Tests for Phase 18 bonus features: preference memory, Hinglish, and time-of-day picks."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from agent.constraints import extract_intent_heuristic, infer_meal_slot
from agent.multiturn import classify_approval_reply, parse_followup_command
from agent.schemas import ConversationMemory, UserProfileView
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db
from app.main import create_app
from app.services.time_of_day import resolve_meal_slot

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


def _make_client(tmp_path: Path) -> tuple[TestClient, Engine]:
    db_file = tmp_path / "bonus_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15})

    @event.listens_for(engine, "connect")
    def _set_pragma(conn, _rec) -> None:
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(high_value_order_threshold_inr=2000, delivery_speed_kmh=25.0)
    app = create_app()

    def _override_db() -> Generator[Session]:
        s = sf()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app), engine


def test_hinglish_intent_extraction_and_synonyms() -> None:
    prof = UserProfileView(diet="nonveg", allergens=[], city="Bengaluru")
    parsed = extract_intent_heuristic(
        "Bhai 300 ke andar kuch spicy veg mangwa do, peanut nahi hona chahiye.",
        prof,
    )
    assert parsed.primary_intent == "order"
    assert parsed.max_budget == 300
    assert parsed.min_spice == 3
    assert parsed.diet_preference == "veg"
    assert "peanut" in parsed.excluded_allergens

    # Hindi allergen synonyms, Jain, mild, ETA guard.
    parsed2 = extract_intent_heuristic(
        "bina pyaaz lahsun kam teekha khana 30 min mein moongfali aur doodh mat dalna",
        prof,
    )
    assert parsed2.require_jain is True
    assert parsed2.diet_preference == "jain"
    assert parsed2.max_spice == 1
    assert parsed2.max_eta_minutes == 30
    assert parsed2.max_budget is None  # Must NOT confuse '30 min mein' with budget=30!
    assert "peanut" in parsed2.excluded_allergens
    assert "dairy" in parsed2.excluded_allergens

    # Hinglish approvals, refusals, and multi-turn follow-ups.
    mem = ConversationMemory(confirmation_status="awaiting_confirmation")
    assert classify_approval_reply("theek hai", mem) == "approve"
    assert classify_approval_reply("pakka", mem) == "approve"
    assert classify_approval_reply("rehne do", mem) == "refuse"
    assert classify_approval_reply("nahin", mem) == "refuse"

    f_qty = parse_followup_command("do kar do")
    assert f_qty is not None and f_qty.kind == "make_it_qty" and f_qty.quantity == 2
    f_rm = parse_followup_command("ise hata do")
    assert f_rm is not None and f_rm.kind == "remove_that"
    f_re = parse_followup_command("wahi mangwa do")
    assert f_re is not None and f_re.kind == "same_as_last_time"


def test_time_of_day_meal_slot_resolution() -> None:
    assert infer_meal_slot(8) == "breakfast"
    assert infer_meal_slot(13) == "lunch"
    assert infer_meal_slot(17) == "evening_snacks"
    assert infer_meal_slot(20) == "dinner"
    assert infer_meal_slot(2) == "late_night"
    assert resolve_meal_slot(local_hour=18).slot == "evening_snacks"
    assert resolve_meal_slot(meal_slot="breakfast").label == "Breakfast"


def test_preference_memory_from_past_orders_isolation_and_time_of_day_api(
    tmp_path: Path,
) -> None:
    client, engine = _make_client(tmp_path)
    try:
        tok_a = client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 5000},
        ).json()["token"]
        tok_b = client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 5000},
        ).json()["token"]
        ha = {"Authorization": f"Bearer {tok_a}"}
        hb = {"Authorization": f"Bearer {tok_b}"}

        # Before ordering: empty preference memory.
        empty_prefs = client.get("/api/profile/preferences", headers=ha).json()
        assert empty_prefs["total_orders"] == 0

        # Place real order for D0001 (R001, South Indian, Rs 343).
        assert (
            client.post("/api/cart/items", headers=ha, json={"dish_id": "D0001", "quantity": 1})
        ).status_code == 200
        preview = client.post("/api/orders/preview", headers=ha).json()
        placed = client.post(
            "/api/orders",
            headers=ha,
            json={"confirmation_id": preview["confirmation_id"]},
        )
        assert placed.status_code == 201

        # Learned preferences populated strictly from trusted order records.
        prefs_a = client.get("/api/profile/preferences", headers=ha).json()
        assert prefs_a["total_orders"] == 1
        assert "South Indian" in prefs_a["favorite_cuisines"]
        assert prefs_a["favorite_dishes"][0]["id"] == "D0001"
        assert prefs_a["avg_order_total"] == 343.0
        assert prefs_a["avg_spice"] is not None

        # Cross-user isolation: User B does not see User A's preferences.
        prefs_b = client.get("/api/profile/preferences", headers=hb).json()
        assert prefs_b["total_orders"] == 0

        # Time-of-day endpoint enforces user diet + peanut exclusion + surfaces favorites.
        tod = client.get("/api/recommendations/time-of-day?local_hour=19", headers=ha)
        assert tod.status_code == 200
        tod_data = tod.json()
        assert tod_data["meal_slot"] == "dinner"
        assert "South Indian" in tod_data["learned_favorite_cuisines"]
        assert tod_data["dishes"]
        for d in tod_data["dishes"]:
            assert d["veg_type"] == "veg"
            assert "peanut" not in d["allergens"]

        # Reset memory clears order_history preferences cleanly.
        cleared = client.delete("/api/profile/preferences", headers=ha).json()
        assert cleared["cleared"] is True and cleared["deleted_count"] >= 4
        assert client.get("/api/profile/preferences", headers=ha).json()["total_orders"] == 0
    finally:
        engine.dispose()
