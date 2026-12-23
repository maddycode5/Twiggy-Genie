"""End-to-end remote MCP server tests using the official Python MCP Streamable HTTP client."""

import asyncio
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.auth.security import hash_token
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Dish, EvalToken, ToolLog
from mcp_server.server import HELPER_MCP_TOOLS, MANDATORY_MCP_TOOLS

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


@pytest.fixture
def mcp_app_env(
    tmp_path: Path,
) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "mcp_test.db"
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
        order_simulator_step_seconds=15,
        delivery_speed_kmh=25.0,
    )

    def _override_get_db() -> Generator[Session]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override_get_db
    test_app.dependency_overrides[get_db_session_factory] = lambda: session_factory
    test_app.dependency_overrides[get_settings] = lambda: settings

    try:
        yield test_app, session_factory, settings
    finally:
        test_app.dependency_overrides.clear()
        engine.dispose()


def _parse_tool_json(result) -> dict:
    assert result.content, "Expected non-empty MCP tool content"
    return json.loads(result.content[0].text)


def _issue_eval_token(test_app: FastAPI, **profile: object) -> str:
    with TestClient(test_app) as client:
        resp = client.post("/api/eval/token", json=profile)
        assert resp.status_code == 200
        return resp.json()["token"]


def test_mcp_auth_rejects_missing_invalid_and_expired_tokens(
    mcp_app_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, session_factory, _settings = mcp_app_env

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
                # Missing Authorization header
                r1 = await c.post("/mcp", json={})
                assert r1.status_code == 401
                assert r1.headers["www-authenticate"] == "Bearer"

                # Invalid token
                r2 = await c.post(
                    "/mcp",
                    headers={"Authorization": "Bearer twg_eval_forged"},
                    json={},
                )
                assert r2.status_code == 401

                # Expired token
                r_tok = await c.post(
                    "/api/eval/token",
                    json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500},
                )
                expired_token = r_tok.json()["token"]
                with session_factory() as db:
                    row = db.scalars(
                        select(EvalToken).where(EvalToken.token_hash == hash_token(expired_token))
                    ).one()
                    row.expires_at = datetime.now(UTC) - timedelta(seconds=10)
                    db.commit()

                r3 = await c.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {expired_token}"},
                    json={},
                )
                assert r3.status_code == 401
                assert r3.json()["error"] == "token_expired"

    asyncio.run(_run())


def test_mcp_discovery_full_order_flow_guardrails_and_isolation(
    mcp_app_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, session_factory, _settings = mcp_app_env
    token_a = _issue_eval_token(
        test_app,
        diet="veg",
        allergens=["peanut"],
        city="Bengaluru",
        budget=5000,
    )
    token_b = _issue_eval_token(
        test_app,
        diet="nonveg",
        allergens=[],
        city="Chennai",
        budget=5000,
    )

    with session_factory() as db:
        closed_dish = db.scalars(select(Dish.id).where(Dish.restaurant_id == "R013")).first()
        assert closed_dish is not None

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with (
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {token_a}"},
                ) as http_a,
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {token_b}"},
                ) as http_b,
            ):
                async with (
                    streamable_http_client(
                        "http://testserver/mcp",
                        http_client=http_a,
                    ) as (read_a, write_a, _),
                    ClientSession(read_a, write_a) as sess_a,
                    streamable_http_client(
                        "http://testserver/mcp",
                        http_client=http_b,
                    ) as (read_b, write_b, _),
                    ClientSession(read_b, write_b) as sess_b,
                ):
                    await sess_a.initialize()
                    await sess_b.initialize()

                    # 1. Exact tool discovery check.
                    listed = await sess_a.list_tools()
                    names = {t.name for t in listed.tools}
                    assert set(MANDATORY_MCP_TOOLS).issubset(names)
                    assert set(HELPER_MCP_TOOLS).issubset(names)
                    for tool in listed.tools:
                        assert tool.description
                        assert tool.inputSchema is not None
                        assert "user_id" not in tool.inputSchema.get("properties", {})

                    # 2. search_restaurants keeps veg + peanut exclusions even if looser requested.
                    search_res = await sess_a.call_tool(
                        "search_restaurants",
                        {"diet": "nonveg", "limit": 20},
                    )
                    assert search_res.isError is False
                    search_data = _parse_tool_json(search_res)
                    assert search_data["applied_filters"]["diet"] == "veg"
                    assert "peanut" in search_data["applied_filters"]["exclude_allergens"]
                    assert all(d["veg_type"] == "veg" for d in search_data["dishes"])
                    assert all("peanut" not in d["allergens"] for d in search_data["dishes"])

                    # 3. get_menu R001 preserves exact IDs and excludes raw description.
                    menu_res = await sess_a.call_tool("get_menu", {"restaurant_id": "R001"})
                    assert menu_res.isError is False
                    menu_data = _parse_tool_json(menu_res)
                    assert menu_data["restaurant"]["id"] == "R001"
                    assert menu_data["total_dishes"] == 25
                    assert "description" not in menu_data["restaurant"]

                    # 4. Unsafe adds rejected with structured JSON errors.
                    nv_err = await sess_a.call_tool("add_to_cart", {"dish_id": "D0002"})
                    assert nv_err.isError is True
                    nv_payload = _parse_tool_json(nv_err)
                    assert nv_payload["code"] == "DIET_VIOLATION"
                    assert nv_payload["decision"]["safe_alternatives"]

                    closed_err = await sess_a.call_tool("add_to_cart", {"dish_id": closed_dish})
                    assert closed_err.isError is True
                    assert _parse_tool_json(closed_err)["code"] == "RESTAURANT_CLOSED"

                    # 5. Valid add_to_cart D0001 + helper cart edits.
                    add_res = await sess_a.call_tool(
                        "add_to_cart",
                        {"dish_id": "D0001", "quantity": 1},
                    )
                    assert add_res.isError is False
                    assert _parse_tool_json(add_res)["total_amount"] == 343

                    upd_res = await sess_a.call_tool(
                        "update_cart_item",
                        {"dish_id": "D0001", "quantity": 6},  # ₹2,058 (> ₹2,000)
                    )
                    assert upd_res.isError is False
                    assert _parse_tool_json(upd_res)["requires_high_value_approval"] is True

                    # Concurrent view_cart isolation: User B must see an empty cart.
                    cart_a_res, cart_b_res = await asyncio.gather(
                        sess_a.call_tool("view_cart", {}),
                        sess_b.call_tool("view_cart", {}),
                    )
                    assert _parse_tool_json(cart_a_res)["total_amount"] == 2058
                    assert _parse_tool_json(cart_b_res)["total_amount"] == 0

                    # 6. preview_order & high-value confirmation enforcement.
                    prev_res = await sess_a.call_tool("preview_order", {})
                    assert prev_res.isError is False
                    prev = _parse_tool_json(prev_res)
                    conf_id = prev["confirmation_id"]
                    assert prev["requires_high_value_approval"] is True

                    # User B cannot consume User A's confirmation.
                    foreign_res = await sess_b.call_tool(
                        "place_order",
                        {"confirmation_id": conf_id, "high_value_approved": True},
                    )
                    assert foreign_res.isError is True
                    assert _parse_tool_json(foreign_res)["code"] == "CONFIRMATION_FORBIDDEN"

                    # Missing high_value_approved rejected.
                    no_hv = await sess_a.call_tool("place_order", {"confirmation_id": conf_id})
                    assert no_hv.isError is True
                    assert _parse_tool_json(no_hv)["code"] == "HIGH_VALUE_APPROVAL_REQUIRED"

                    # Explicit approval succeeds atomically.
                    placed_res = await sess_a.call_tool(
                        "place_order",
                        {"confirmation_id": conf_id, "high_value_approved": True},
                    )
                    assert placed_res.isError is False
                    order = _parse_tool_json(placed_res)
                    assert order["status"] == "PLACED"
                    order_number = order["order_number"]

                    # Reusing confirmation fails.
                    reuse_res = await sess_a.call_tool(
                        "place_order",
                        {"confirmation_id": conf_id, "high_value_approved": True},
                    )
                    assert reuse_res.isError is True
                    assert _parse_tool_json(reuse_res)["code"] == "CONFIRMATION_ALREADY_USED"

                    # 7. track_order & cancel_order + User B isolation.
                    track_a = await sess_a.call_tool("track_order", {"order_id": order_number})
                    assert track_a.isError is False
                    assert _parse_tool_json(track_a)["status"] == "PLACED"

                    track_b = await sess_b.call_tool("track_order", {"order_id": order_number})
                    assert track_b.isError is True
                    assert _parse_tool_json(track_b)["code"] == "ORDER_FORBIDDEN"

                    cancel_b = await sess_b.call_tool("cancel_order", {"order_id": order_number})
                    assert cancel_b.isError is True
                    assert _parse_tool_json(cancel_b)["code"] == "ORDER_FORBIDDEN"

                    cancel_a = await sess_a.call_tool(
                        "cancel_order",
                        {"order_id": order_number, "reason": "Test cancel"},
                    )
                    assert cancel_a.isError is False
                    assert _parse_tool_json(cancel_a)["status"] == "CANCELLED"

                    # 8. Helper remove_from_cart and clear_cart smoke check.
                    await sess_a.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
                    clr_res = await sess_a.call_tool("clear_cart", {})
                    assert clr_res.isError is False
                    assert _parse_tool_json(clr_res)["items"] == []

    asyncio.run(_run())

    # Audit log check: recorded tool calls without leaking any plaintext bearer token.
    with session_factory() as db:
        logs = db.scalars(select(ToolLog)).all()
        assert len(logs) >= 12
        assert all(log.source == "mcp" for log in logs)
        for log in logs:
            blob = json.dumps(log.request_payload) + json.dumps(log.response_summary)
            assert token_a not in blob
            assert token_b not in blob
