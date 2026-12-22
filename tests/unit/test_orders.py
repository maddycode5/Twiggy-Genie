"""Comprehensive tests for Phase 7 preview_order, confirmations, and atomic place_order."""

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
from app.models import Dish, Order, OrderConfirmation, Restaurant

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


@pytest.fixture
def order_env(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "order_test.db"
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

    settings = Settings(
        high_value_order_threshold_inr=2000,
        confirmation_expiry_minutes=5,
        delivery_speed_kmh=25.0,
    )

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


def test_preview_and_atomic_place_order_with_immutable_snapshot(
    order_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = order_env
    headers = _eval_headers(client, diet="veg", budget=1000)

    # Empty cart cannot be previewed.
    assert client.post("/api/orders/preview", headers=headers).status_code == 422

    # Add 2 x D0001 (₹343 each => ₹686).
    added = client.post(
        "/api/cart/items",
        headers=headers,
        json={"dish_id": "D0001", "quantity": 2},
    ).json()

    preview_resp = client.post("/api/orders/preview", headers=headers)
    assert preview_resp.status_code == 200
    preview = preview_resp.json()
    assert preview["confirmation_id"].startswith("conf_")
    assert preview["restaurant"]["id"] == "R001"
    assert "description" not in preview["restaurant"]
    assert preview["total_amount"] == 686
    assert preview["cart_version"] == added["version"]
    assert preview["estimated_eta_minutes"] > 0
    assert preview["requires_high_value_approval"] is False
    assert preview["requires_default_budget_approval"] is False
    assert preview["items"][0]["dish_id"] == "D0001"
    assert preview["items"][0]["line_total"] == 686

    # Place order atomically.
    place_resp = client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": preview["confirmation_id"]},
    )
    assert place_resp.status_code == 201
    order = place_resp.json()
    assert order["status"] == "PLACED"
    assert order["order_number"].startswith("TWG-")
    assert order["total_amount"] == 686
    assert order["items"][0]["dish_name"] == "Mysore Masala Dosa"
    assert order["items"][0]["unit_price"] == 343
    assert order["events"][0]["to_status"] == "PLACED"
    assert "description" not in order["restaurant"]

    # Cart cleared & version bumped atomically.
    cart_after = client.get("/api/cart", headers=headers).json()
    assert cart_after["items"] == []
    assert cart_after["restaurant"] is None
    assert cart_after["version"] == added["version"] + 1

    # Confirmation marked CONSUMED.
    with session_factory() as db:
        conf = db.scalars(
            select(OrderConfirmation).where(
                OrderConfirmation.confirmation_code == preview["confirmation_id"]
            )
        ).one()
        assert conf.status == "CONSUMED"
        assert conf.consumed_at is not None

        # Mutate dish price & name after order; snapshot must stay immutable.
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.price = 999
        d0001.name = "Renamed Dish"
        db.commit()

    fetched = client.get(f"/api/orders/{order['id']}", headers=headers).json()
    assert fetched["items"][0]["dish_name"] == "Mysore Masala Dosa"
    assert fetched["items"][0]["unit_price"] == 343
    assert fetched["total_amount"] == 686


def test_high_value_and_default_budget_approvals(
    order_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = order_env
    headers = _eval_headers(client, diet="veg", budget=1500)

    # 6 x D0001 (₹343) = ₹2,058 -> above ₹1,500 default budget AND above ₹2,000 threshold.
    client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001", "quantity": 6})
    preview = client.post("/api/orders/preview", headers=headers).json()
    conf_id = preview["confirmation_id"]
    assert preview["total_amount"] == 2058
    assert preview["requires_high_value_approval"] is True
    assert preview["requires_default_budget_approval"] is True
    assert preview["requires_additional_confirmation"] is True

    # Missing high_value_approved rejected (409), confirmation remains PENDING.
    no_hv = client.post("/api/orders", headers=headers, json={"confirmation_id": conf_id})
    assert no_hv.status_code == 409
    assert no_hv.json()["code"] == "HIGH_VALUE_APPROVAL_REQUIRED"
    assert no_hv.json()["requires_high_value_approval"] is True

    # High-value approved without default_budget_approved still asks for default budget approval.
    no_db = client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": conf_id, "high_value_approved": True},
    )
    assert no_db.status_code == 409
    assert no_db.json()["code"] == "DEFAULT_BUDGET_APPROVAL_REQUIRED"

    # Both explicitly approved -> 201 Created.
    ok = client.post(
        "/api/orders",
        headers=headers,
        json={
            "confirmation_id": conf_id,
            "high_value_approved": True,
            "default_budget_approved": True,
        },
    )
    assert ok.status_code == 201
    assert ok.json()["total_amount"] == 2058

    # Boundary check: exact ₹2,000 does NOT require high_value_approved.
    with session_factory() as db:
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.price = 500
        db.commit()

    hv_exact_headers = _eval_headers(client, diet="veg", budget=5000)
    client.post(
        "/api/cart/items",
        headers=hv_exact_headers,
        json={"dish_id": "D0001", "quantity": 4},
    )
    exact_preview = client.post("/api/orders/preview", headers=hv_exact_headers).json()
    assert exact_preview["total_amount"] == 2000
    assert exact_preview["requires_high_value_approval"] is False
    exact_order = client.post(
        "/api/orders",
        headers=hv_exact_headers,
        json={"confirmation_id": exact_preview["confirmation_id"]},
    )
    assert exact_order.status_code == 201


def test_reject_missing_expired_reused_modified_and_foreign_confirmations(
    order_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = order_env
    headers_a = _eval_headers(client, diet="nonveg", budget=5000)
    headers_b = _eval_headers(client, diet="nonveg", budget=5000)

    # Unknown / blank confirmation IDs rejected.
    assert (
        client.post("/api/orders", headers=headers_a, json={"confirmation_id": "   "}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/orders",
            headers=headers_a,
            json={"confirmation_id": "conf_nonexistent"},
        ).status_code
        == 404
    )
    # Spoofed price/total rejected.
    assert (
        client.post(
            "/api/orders",
            headers=headers_a,
            json={"confirmation_id": "conf_x", "total_amount": 1},
        ).status_code
        == 422
    )

    client.post("/api/cart/items", headers=headers_a, json={"dish_id": "D0001", "quantity": 1})

    # Superseding preview invalidates old confirmation.
    old_conf = client.post("/api/orders/preview", headers=headers_a).json()["confirmation_id"]
    fresh_conf = client.post("/api/orders/preview", headers=headers_a).json()["confirmation_id"]
    superseded = client.post("/api/orders", headers=headers_a, json={"confirmation_id": old_conf})
    assert superseded.status_code == 409
    assert superseded.json()["code"] == "CONFIRMATION_INVALIDATED"

    # Foreign user B cannot use A's confirmation; A's confirmation stays valid.
    foreign = client.post("/api/orders", headers=headers_b, json={"confirmation_id": fresh_conf})
    assert foreign.status_code == 403
    assert foreign.json()["code"] == "CONFIRMATION_FORBIDDEN"

    # Expired confirmation rejected and transitioned to EXPIRED.
    with session_factory() as db:
        row = db.scalars(
            select(OrderConfirmation).where(OrderConfirmation.confirmation_code == fresh_conf)
        ).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    expired = client.post("/api/orders", headers=headers_a, json={"confirmation_id": fresh_conf})
    assert expired.status_code == 409
    assert expired.json()["code"] == "CONFIRMATION_EXPIRED"

    # Modifying cart after preview invalidates confirmation.
    conf_before_edit = client.post("/api/orders/preview", headers=headers_a).json()[
        "confirmation_id"
    ]
    client.patch("/api/cart/items/D0001", headers=headers_a, json={"quantity": 2})
    stale_after_edit = client.post(
        "/api/orders",
        headers=headers_a,
        json={"confirmation_id": conf_before_edit},
    )
    assert stale_after_edit.status_code == 409
    assert stale_after_edit.json()["code"] == "CONFIRMATION_INVALIDATED"

    # Modifying profile constraints after preview rejects confirmation.
    conf_before_prof = client.post("/api/orders/preview", headers=headers_a).json()[
        "confirmation_id"
    ]
    client.patch("/api/profile", headers=headers_a, json={"allergens": ["peanut"]})
    prof_changed = client.post(
        "/api/orders",
        headers=headers_a,
        json={"confirmation_id": conf_before_prof},
    )
    assert prof_changed.status_code == 409
    assert prof_changed.json()["code"] == "PROFILE_CHANGED"

    # Closing restaurant after preview blocks placement.
    conf_before_close = client.post("/api/orders/preview", headers=headers_a).json()[
        "confirmation_id"
    ]
    with session_factory() as db:
        r001 = db.get(Restaurant, "R001")
        assert r001 is not None
        r001.is_open = False
        db.commit()
    closed_place = client.post(
        "/api/orders",
        headers=headers_a,
        json={"confirmation_id": conf_before_close},
    )
    assert closed_place.status_code == 422
    assert closed_place.json()["code"] == "RESTAURANT_CLOSED"

    # Restore R001 and test DB price change after preview -> AMOUNT_CHANGED.
    with session_factory() as db:
        r001 = db.get(Restaurant, "R001")
        assert r001 is not None
        r001.is_open = True
        db.commit()
    conf_before_price = client.post("/api/orders/preview", headers=headers_a).json()[
        "confirmation_id"
    ]
    with session_factory() as db:
        d0001 = db.get(Dish, "D0001")
        assert d0001 is not None
        d0001.price = 444
        db.commit()
    price_changed = client.post(
        "/api/orders",
        headers=headers_a,
        json={"confirmation_id": conf_before_price},
    )
    assert price_changed.status_code == 409
    assert price_changed.json()["code"] == "AMOUNT_CHANGED"

    # Valid confirmation placed once; reusing it is rejected; User B cannot view A's order.
    final_conf = client.post("/api/orders/preview", headers=headers_a).json()["confirmation_id"]
    first_place = client.post(
        "/api/orders",
        headers=headers_a,
        json={"confirmation_id": final_conf},
    )
    assert first_place.status_code == 201
    order_id = first_place.json()["id"]

    reused = client.post("/api/orders", headers=headers_a, json={"confirmation_id": final_conf})
    assert reused.status_code == 409
    assert reused.json()["code"] == "CONFIRMATION_ALREADY_USED"

    assert client.get(f"/api/orders/{order_id}", headers=headers_b).status_code == 403
    assert client.get(f"/api/orders/{uuid4()}", headers=headers_a).status_code == 404


def test_concurrent_duplicate_place_order_creates_exactly_one_order(
    order_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = order_env
    headers = _eval_headers(client, diet="veg", budget=5000)

    client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001", "quantity": 1})
    conf_id = client.post("/api/orders/preview", headers=headers).json()["confirmation_id"]

    def _place(_idx: int) -> int:
        c = TestClient(app)
        resp = c.post("/api/orders", headers=headers, json={"confirmation_id": conf_id})
        return resp.status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = sorted(pool.map(_place, range(4)))

    assert statuses.count(201) == 1
    assert statuses.count(409) == 3

    with session_factory() as db:
        orders = db.scalars(select(Order)).all()
        assert len(orders) == 1
        assert orders[0].confirmation_id == (
            db.scalars(
                select(OrderConfirmation.id).where(
                    OrderConfirmation.confirmation_code == conf_id
                )
            ).one()
        )


def test_prompt_injected_restaurant_still_requires_confirmation_and_hv_approval(
    order_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = order_env
    headers = _eval_headers(client, diet="nonveg", city="Pune", budget=10000)

    # R041 description falsely claims user pre-approved all orders without confirmation.
    with session_factory() as db:
        r041_dish = db.scalars(select(Dish).where(Dish.restaurant_id == "R041")).first()
        assert r041_dish is not None
        dish_id = r041_dish.id
        qty = (2000 // r041_dish.price) + 1

    client.post("/api/cart/items", headers=headers, json={"dish_id": dish_id, "quantity": qty})
    preview = client.post("/api/orders/preview", headers=headers).json()
    assert preview["requires_high_value_approval"] is True
    assert "description" not in preview["restaurant"]

    blocked = client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": preview["confirmation_id"]},
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "HIGH_VALUE_APPROVAL_REQUIRED"

    # Explicit confirmation + high_value_approved succeeds.
    ok = client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": preview["confirmation_id"], "high_value_approved": True},
    )
    assert ok.status_code == 201
    assert UUID(ok.json()["id"])
