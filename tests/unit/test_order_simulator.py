"""Tests for Phase 8 persistent order lifecycle simulator, cancellation, history, and SSE."""

import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import app
from app.models import Order, User
from app.services.simulator import cancel_order, track_order

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


@pytest.fixture
def sim_env(tmp_path: Path) -> Generator[tuple[TestClient, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "sim_test.db"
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

    settings = Settings(order_simulator_step_seconds=10, delivery_speed_kmh=25.0)

    def _override_get_db() -> Generator[Session]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_db_session_factory] = lambda: session_factory
    app.dependency_overrides[get_settings] = lambda: settings

    client = TestClient(app)
    try:
        yield client, session_factory, settings
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _create_user_and_order(client: TestClient, *, diet: str = "veg") -> tuple[dict[str, str], dict]:
    token = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": [], "city": "Bengaluru", "budget": 5000},
    ).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/api/cart/items", headers=headers, json={"dish_id": "D0001", "quantity": 1})
    conf_id = client.post("/api/orders/preview", headers=headers).json()["confirmation_id"]
    order = client.post(
        "/api/orders",
        headers=headers,
        json={"confirmation_id": conf_id},
    ).json()
    return headers, order


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_line = ""
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_line = line.split(":", 1)[1].strip()
        if data_line:
            events.append((event_name, json.loads(data_line)))
    return events


def test_full_lifecycle_progression_and_restart_persistence(
    sim_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = sim_env
    headers, order = _create_user_and_order(client)
    order_id = UUID(order["id"])
    order_number = order["order_number"]
    placed_at = datetime.fromisoformat(order["placed_at"])

    # Step through PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED.
    with session_factory() as db:
        owner = db.get(User, UUID(order["user_id"]))
        assert owner is not None

        t0 = track_order(db, owner, order_id=str(order_id), step_seconds=10, now=placed_at)
        assert t0.status == "PLACED"
        assert t0.cancellable is True
        assert t0.is_terminal is False
        assert t0.next_status == "ACCEPTED"
        assert t0.remaining_eta_minutes > 0

        # Lookup by human-readable order_number works identically.
        t1 = track_order(
            db,
            owner,
            order_id=order_number,
            step_seconds=10,
            now=placed_at + timedelta(seconds=10),
        )
        assert t1.status == "ACCEPTED"
        assert t1.cancellable is True
        assert t1.accepted_at is not None
        assert t1.next_status == "PREPARING"

        # Simulate restart skipping PREPARING directly into OUT_FOR_DELIVERY:
        # every intermediate stage must be materialised in order_events with exact timestamps.
        t3 = track_order(
            db,
            owner,
            order_id=str(order_id),
            step_seconds=10,
            now=placed_at + timedelta(seconds=35),
        )
        assert t3.status == "OUT_FOR_DELIVERY"
        assert t3.cancellable is False
        assert t3.preparing_at is not None
        assert t3.out_for_delivery_at is not None
        assert [ev.to_status for ev in t3.events] == [
            "PLACED",
            "ACCEPTED",
            "PREPARING",
            "OUT_FOR_DELIVERY",
        ]

        t4 = track_order(
            db,
            owner,
            order_id=str(order_id),
            step_seconds=10,
            now=placed_at + timedelta(seconds=60),
        )
        assert t4.status == "DELIVERED"
        assert t4.is_terminal is True
        assert t4.cancellable is False
        assert t4.remaining_eta_minutes == 0
        assert t4.next_status is None
        assert [ev.to_status for ev in t4.events] == [
            "PLACED",
            "ACCEPTED",
            "PREPARING",
            "OUT_FOR_DELIVERY",
            "DELIVERED",
        ]

        # Re-polling delivered order never duplicates events or changes status.
        t5 = track_order(
            db,
            owner,
            order_id=str(order_id),
            step_seconds=10,
            now=placed_at + timedelta(hours=2),
        )
        assert t5.status == "DELIVERED"
        assert len(t5.events) == 5

    # REST endpoint reflects persisted DELIVERED state after a fresh request.
    rest_track = client.get(f"/api/orders/{order_number}/track", headers=headers)
    assert rest_track.status_code == 200
    assert rest_track.json()["status"] == "DELIVERED"


def test_cancellation_policy_and_cancelled_orders_never_advance(
    sim_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = sim_env
    headers, order_placed = _create_user_and_order(client)
    _h2, order_accepted = _create_user_and_order(client)
    _h3, order_elapsed = _create_user_and_order(client)

    # 1. Cancel in PLACED status succeeds via REST.
    cancel_resp = client.post(
        f"/api/orders/{order_placed['id']}/cancel",
        headers=headers,
        json={"reason": "Ordered by mistake"},
    )
    assert cancel_resp.status_code == 200
    body = cancel_resp.json()
    assert body["status"] == "CANCELLED"
    assert body["cancellable"] is False
    assert body["is_terminal"] is True
    assert body["remaining_eta_minutes"] == 0
    assert body["cancellation_reason"] == "Ordered by mistake"
    assert body["events"][-1]["to_status"] == "CANCELLED"

    # Re-cancelling an already-cancelled order returns 409 ORDER_ALREADY_CANCELLED.
    recancel = client.post(f"/api/orders/{order_placed['id']}/cancel", headers=headers)
    assert recancel.status_code == 409
    assert recancel.json()["code"] == "ORDER_ALREADY_CANCELLED"

    # Cancelled order MUST NEVER advance even far in the future.
    with session_factory() as db:
        owner = db.get(User, UUID(order_placed["user_id"]))
        assert owner is not None
        later = track_order(
            db,
            owner,
            order_id=order_placed["id"],
            step_seconds=10,
            now=datetime.now(UTC) + timedelta(days=2),
        )
        assert later.status == "CANCELLED"
        assert [ev.to_status for ev in later.events] == ["PLACED", "CANCELLED"]

        # 2. Cancel in ACCEPTED status succeeds.
        owner_acc = db.get(User, UUID(order_accepted["user_id"]))
        assert owner_acc is not None
        placed_acc = datetime.fromisoformat(order_accepted["placed_at"])
        acc = cancel_order(
            db,
            owner_acc,
            order_id=order_accepted["id"],
            reason="Changed mind",
            step_seconds=10,
            now=placed_acc + timedelta(seconds=12),
        )
        assert acc.status == "CANCELLED"
        assert [ev.to_status for ev in acc.events] == ["PLACED", "ACCEPTED", "CANCELLED"]

        # 3. Cancel after elapsed time crosses into PREPARING (without prior tracking) is refused.
        owner_el = db.get(User, UUID(order_elapsed["user_id"]))
        assert owner_el is not None
        placed_el = datetime.fromisoformat(order_elapsed["placed_at"])
        from app.services.orders import OrderConflictError

        with pytest.raises(OrderConflictError) as exc_info:
            cancel_order(
                db,
                owner_el,
                order_id=order_elapsed["id"],
                step_seconds=10,
                now=placed_el + timedelta(seconds=21),
            )
        assert exc_info.value.code == "ORDER_NOT_CANCELLABLE"
        synced = db.get(Order, UUID(order_elapsed["id"]))
        assert synced is not None and synced.status == "PREPARING"


def test_order_history_and_cross_user_isolation(
    sim_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, _session_factory, _settings = sim_env
    headers_a, order_a1 = _create_user_and_order(client)
    # Place a second order for User A and cancel it.
    client.post("/api/cart/items", headers=headers_a, json={"dish_id": "D0001", "quantity": 1})
    conf2 = client.post("/api/orders/preview", headers=headers_a).json()["confirmation_id"]
    order_a2 = client.post("/api/orders", headers=headers_a, json={"confirmation_id": conf2}).json()
    client.post(f"/api/orders/{order_a2['id']}/cancel", headers=headers_a)

    headers_b, _order_b = _create_user_and_order(client)

    # User A sees only their own 2 orders.
    hist_a = client.get("/api/orders", headers=headers_a)
    assert hist_a.status_code == 200
    assert hist_a.json()["total"] == 2
    ids_a = {o["id"] for o in hist_a.json()["orders"]}
    assert ids_a == {order_a1["id"], order_a2["id"]}

    # Filter history by CANCELLED.
    cancelled_only = client.get("/api/orders", headers=headers_a, params={"status": "CANCELLED"})
    assert cancelled_only.status_code == 200
    assert cancelled_only.json()["total"] == 1
    assert cancelled_only.json()["orders"][0]["id"] == order_a2["id"]

    # Cross-user access denied on track, cancel, and SSE events.
    assert client.get(f"/api/orders/{order_a1['id']}", headers=headers_b).status_code == 403
    assert client.get(f"/api/orders/{order_a1['id']}/track", headers=headers_b).status_code == 403
    assert client.post(f"/api/orders/{order_a1['id']}/cancel", headers=headers_b).status_code == 403
    assert client.get(f"/api/orders/{order_a1['id']}/events", headers=headers_b).status_code == 403
    assert client.get(f"/api/orders/{order_a1['id']}/events").status_code == 401
    assert client.get("/api/orders/TWG-NOPE0000/events", headers=headers_a).status_code == 404


def test_authenticated_sse_streams_live_status_updates_to_terminal(
    sim_env: tuple[TestClient, sessionmaker[Session], Settings],
) -> None:
    client, session_factory, _settings = sim_env
    headers, order = _create_user_and_order(client)

    # Backdate placed_at by 39s so step_seconds=10 emits OUT_FOR_DELIVERY immediately,
    # then naturally transitions to DELIVERED ~1s later and closes the stream!
    with session_factory() as db:
        row = db.get(Order, UUID(order["id"]))
        assert row is not None
        row.placed_at = datetime.now(UTC) - timedelta(seconds=39)
        db.commit()

    resp = client.get(
        f"/api/orders/{order['id']}/events",
        headers=headers,
        params={"poll_interval_seconds": 0.1},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["x-accel-buffering"] == "no"

    events = _parse_sse_events(resp.text)
    assert len(events) >= 2
    assert all(name == "order_status" for name, _payload in events)
    statuses = [payload["status"] for _name, payload in events]
    assert statuses[0] == "OUT_FOR_DELIVERY"
    assert statuses[-1] == "DELIVERED"

    # Streaming a cancelled order emits CANCELLED once and closes immediately.
    h2, cancel_ord = _create_user_and_order(client)
    client.post(f"/api/orders/{cancel_ord['id']}/cancel", headers=h2)
    cancelled_stream = client.get(f"/api/orders/{cancel_ord['id']}/events", headers=h2)
    assert cancelled_stream.status_code == 200
    c_events = _parse_sse_events(cancelled_stream.text)
    assert len(c_events) == 1
    assert c_events[0][1]["status"] == "CANCELLED"
