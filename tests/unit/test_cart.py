"""Comprehensive tests for Phase 6 persistent cart management."""

from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db
from app.main import app
from app.models import Cart, Dish, OrderConfirmation
from app.services.cart import CartConflictError, _bump_cart_version

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


@pytest.fixture
def cart_env(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "cart_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False, "timeout": 15},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()

    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    with session_factory() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(high_value_order_threshold_inr=2000, delivery_speed_kmh=25.0)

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


def _eval_headers(
    client: TestClient,
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = 5000,
) -> dict[str, str]:
    token = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget},
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _seed_pending_confirmation(
    db: Session,
    *,
    cart_id: UUID,
    user_id: UUID,
    restaurant_id: str,
    cart_version: int,
    expected_total: int,
) -> UUID:
    conf = OrderConfirmation(
        confirmation_code=f"CONF-{uuid4().hex[:12]}",
        user_id=user_id,
        cart_id=cart_id,
        restaurant_id=restaurant_id,
        cart_version=cart_version,
        expected_total=expected_total,
        estimated_eta_minutes=20,
        profile_snapshot={"diet": "veg"},
        items_snapshot=[],
        status="PENDING",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db.add(conf)
    db.commit()
    return conf.id


def test_add_view_update_remove_clear_and_db_pricing(
    cart_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = cart_env
    headers = _eval_headers(client, diet="veg", budget=1000)

    # Empty cart starts at version 1.
    empty = client.get("/api/cart", headers=headers)
    assert empty.status_code == 200
    assert empty.json()["version"] == 1
    assert empty.json()["items"] == []
    assert empty.json()["total_amount"] == 0

    # Add D0001 (Mysore Masala Dosa, R001, veg, ₹343).
    added = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 1},
    )
    assert added.status_code == 200
    body = added.json()
    assert body["version"] == 2
    assert body["restaurant"]["id"] == "R001"
    assert "description" not in body["restaurant"]
    assert body["subtotal"] == 343
    assert body["total_amount"] == 343
    assert body["item_count"] == 1
    assert body["estimated_eta_minutes"] is not None

    # Adding same dish merges quantity and bumps version.
    merged = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 2},
    )
    assert merged.status_code == 200
    assert merged.json()["version"] == 3
    assert merged.json()["items"][0]["quantity"] == 3
    assert merged.json()["total_amount"] == 343 * 3  # 1029 > default budget 1000 => warning
    assert merged.json()["requires_default_budget_approval"] is True

    # Changing DB dish price is reflected immediately when viewing cart (never stale client price).
    with session_factory() as db:
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.price = 400
        db.commit()

    viewed = client.get("/api/cart", headers=headers)
    assert viewed.status_code == 200
    assert viewed.json()["items"][0]["unit_price"] == 400
    assert viewed.json()["total_amount"] == 1200

    # Restore D0001 price and test update quantity, remove, and clear.
    with session_factory() as db:
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.price = 343
        db.commit()

    updated = client.patch("/api/cart/items/D0001", headers=headers, json={"quantity": 2})
    assert updated.status_code == 200
    assert updated.json()["version"] == 4
    assert updated.json()["total_amount"] == 686

    # Invalid update quantity 0 rejected by guardrail (does not delete or bump version).
    bad_qty = client.patch("/api/cart/items/D0001", headers=headers, json={"quantity": 0})
    assert bad_qty.status_code == 422
    assert bad_qty.json()["code"] == "INVALID_QUANTITY"
    assert client.get("/api/cart", headers=headers).json()["version"] == 4

    # High-value warning (> ₹2,000) surfaces when quantity pushes total over ₹2,000.
    hv = client.patch("/api/cart/items/D0001", headers=headers, json={"quantity": 6})
    assert hv.status_code == 200
    assert hv.json()["total_amount"] == 343 * 6  # 2058
    assert hv.json()["requires_high_value_approval"] is True

    # Remove single item resets restaurant_id to None and bumps version.
    removed = client.delete("/api/cart/items/D0001", headers=headers)
    assert removed.status_code == 200
    assert removed.json()["version"] == 6
    assert removed.json()["items"] == []
    assert removed.json()["restaurant"] is None

    # Clearing an already-empty cart is idempotent and does not bump version.
    cleared_empty = client.delete("/api/cart", headers=headers)
    assert cleared_empty.status_code == 200
    assert cleared_empty.json()["version"] == 6

    # Add then clear removes items and bumps version.
    client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001", "quantity": 1})
    cleared = client.delete("/api/cart", headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["version"] == 8
    assert cleared.json()["items"] == []
    assert cleared.json()["restaurant"] is None


def test_unsafe_items_and_spoofing_rejected_without_mutating_cart(
    cart_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = cart_env
    headers = _eval_headers(client, diet="veg", allergens=["gluten", "tree_nut"], budget=500)

    # Nonveg dish D0002 rejected with safe alternatives.
    nv = client.post("/api/cart/items", headers=headers, json={"dish_id": "D0002", "quantity": 1})
    assert nv.status_code == 422
    assert nv.json()["code"] == "DIET_VIOLATION"
    assert len(nv.json()["decision"]["safe_alternatives"]) > 0

    # Allergen dish D0003 (gluten, tree_nut) rejected.
    alg = client.post("/api/cart/items", headers=headers, json={"dish_id": "D0003", "quantity": 1})
    assert alg.status_code == 422
    assert alg.json()["code"] == "ALLERGEN_CONFLICT"

    # Closed restaurant R013 dish rejected.
    with session_factory() as db:
        closed_dish = db.scalars(select(Dish).where(Dish.restaurant_id == "R013")).first()
        assert closed_dish is not None
        closed_id = closed_dish.id
    closed_resp = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": closed_id, "quantity": 1},
    )
    assert closed_resp.status_code == 422
    assert closed_resp.json()["code"] == "RESTAURANT_CLOSED"

    # Spoofed price or user_id rejected by extra="forbid".
    assert (
        client.post(
            "/api/cart/items",
            headers=headers,
            json={"dish_id": "D0001", "quantity": 1, "price": 1},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/cart/items",
            headers=headers,
            json={"dish_id": "D0001", "quantity": 1, "user_id": str(uuid4())},
        ).status_code
        == 422
    )

    # Adding 30 then 25 (sum 55 > 50) rejected cleanly; quantity stays 30.
    ok_30 = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 30},
    )
    assert ok_30.status_code == 200
    over_50 = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 25},
    )
    assert over_50.status_code == 422
    assert over_50.json()["code"] == "INVALID_QUANTITY"
    assert client.get("/api/cart", headers=headers).json()["items"][0]["quantity"] == 30

    # Explicit budget constraint blocks mutation.
    over_budget = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 1, "constraints": {"max_budget": 100}},
    )
    assert over_budget.status_code == 422
    assert over_budget.json()["code"] == "TEMP_CONSTRAINT_BUDGET"


def test_restaurant_switch_substitutions_and_confirmation_invalidation(
    cart_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = cart_env
    headers = _eval_headers(client, diet="veg", allergens=["gluten"], budget=5000)

    # Find another safe veg dish from R001 and a safe veg dish from another open Bengaluru rest.
    with session_factory() as db:
        r001_safe = [
            d.id
            for d in db.scalars(select(Dish).where(Dish.restaurant_id == "R001")).all()
            if d.id != "D0001" and d.veg_type == "veg" and "gluten" not in d.allergens
        ]
        assert len(r001_safe) >= 1
        same_rest_alt_id = r001_safe[0]

        from app.models import Restaurant

        other_row = db.execute(
            select(Dish, Restaurant)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(
                Restaurant.is_open.is_(True),
                Restaurant.id != "R001",
                Dish.veg_type == "veg",
                Dish.is_available.is_(True),
            )
        ).all()
        other_safe_id = next(d.id for d, _r in other_row if "gluten" not in d.allergens)
        other_rest_id = next(r.id for d, r in other_row if d.id == other_safe_id)
        closed_dish_id = db.scalars(select(Dish.id).where(Dish.restaurant_id == "R013")).first()
        assert closed_dish_id is not None

    cart = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 1},
    ).json()

    # Seed a PENDING confirmation bound to cart version 2.
    with session_factory() as db:
        conf_id = _seed_pending_confirmation(
            db,
            cart_id=UUID(cart["id"]),
            user_id=UUID(cart["user_id"]),
            restaurant_id="R001",
            cart_version=cart["version"],
            expected_total=cart["total_amount"],
        )

    # Switching restaurant without approval returns 409 and keeps PENDING confirmation intact.
    mismatch = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": other_safe_id, "quantity": 1},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["code"] == "RESTAURANT_MISMATCH"
    assert mismatch.json()["requires_restaurant_switch_approval"] is True
    with session_factory() as db:
        conf = db.get(OrderConfirmation, conf_id)
        assert conf is not None and conf.status == "PENDING"

    # Switching with confirm_switch_restaurant=True to a closed restaurant must not wipe cart.
    bad_switch = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": closed_dish_id, "quantity": 1, "confirm_switch_restaurant": True},
    )
    assert bad_switch.status_code == 422
    assert bad_switch.json()["code"] == "RESTAURANT_CLOSED"
    still_intact = client.get("/api/cart", headers=headers).json()
    assert still_intact["restaurant"]["id"] == "R001"
    assert still_intact["items"][0]["dish_id"] == "D0001"

    # Same-restaurant substitution invalidates PENDING confirmation and bumps version.
    replaced = client.post(
        "/api/cart/replace",
        headers=headers,
        json={"old_dish_id": "D0001", "new_dish_id": same_rest_alt_id, "quantity": 2},
    )
    assert replaced.status_code == 200
    assert replaced.json()["invalidated_confirmations_count"] == 1
    assert replaced.json()["items"][0]["dish_id"] == same_rest_alt_id
    assert replaced.json()["items"][0]["quantity"] == 2
    with session_factory() as db:
        conf = db.get(OrderConfirmation, conf_id)
        assert conf is not None and conf.status == "INVALIDATED"
        assert conf.invalidated_reason is not None

    # Approved restaurant switch replaces cart contents cleanly.
    switched = client.post(
        "/api/cart/replace",
        headers=headers,
        json={
            "old_dish_id": same_rest_alt_id,
            "new_dish_id": other_safe_id,
            "quantity": 1,
            "confirm_switch_restaurant": True,
        },
    )
    assert switched.status_code == 200
    assert switched.json()["restaurant"]["id"] == other_rest_id
    assert [i["dish_id"] for i in switched.json()["items"]] == [other_safe_id]

    # Replacing a dish not in cart returns 404.
    assert (
        client.post(
            "/api/cart/replace",
            headers=headers,
            json={"old_dish_id": "D0001", "new_dish_id": other_safe_id, "quantity": 1},
        ).status_code
        == 404
    )


def test_concurrent_updates_and_cross_user_isolation(
    cart_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = cart_env
    headers_a = _eval_headers(client, diet="veg", budget=5000)
    headers_b = _eval_headers(client, diet="nonveg", budget=5000)

    cart_a = client.post(
        "/api/cart/items",
        headers=headers_a,
        json={"dish_id": "D0001", "quantity": 1},
    ).json()
    cart_b = client.get("/api/cart", headers=headers_b).json()

    # Cross-user cart access denied with 403; nonexistent cart returns 404.
    assert client.get(f"/api/carts/{cart_b['id']}", headers=headers_a).status_code == 403
    assert client.get(f"/api/carts/{uuid4()}", headers=headers_a).status_code == 404
    assert client.get(f"/api/carts/{cart_a['id']}", headers=headers_a).status_code == 200

    # User B's cart remains independent from User A's items.
    assert cart_b["items"] == []

    # Concurrent optimistic updates with the same expected_version: exactly one succeeds (200),
    # the other gets 409 CART_VERSION_CONFLICT.
    target_version = cart_a["version"]

    def _update(qty: int) -> int:
        c = TestClient(app)
        resp = c.patch(
            "/api/cart/items/D0001",
            headers=headers_a,
            json={"quantity": qty, "expected_version": target_version},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(_update, [3, 4]))
    assert statuses == [200, 409]

    final_cart = client.get("/api/cart", headers=headers_a).json()
    assert final_cart["version"] == target_version + 1
    assert final_cart["items"][0]["quantity"] in {3, 4}

    # Direct atomic CAS helper check against stale version raises CartConflictError.
    with session_factory() as db:
        db_cart = db.get(Cart, UUID(cart_a["id"]))
        assert db_cart is not None and db_cart.version == target_version + 1
        with pytest.raises(CartConflictError):
            _bump_cart_version(
                db,
                cart_id=db_cart.id,
                expected_version=target_version,  # stale!
                new_restaurant_id="R001",
            )
