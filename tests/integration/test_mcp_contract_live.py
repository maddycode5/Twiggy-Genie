"""Live TCP Streamable HTTP MCP contract & integration tests using the official MCP client."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.auth.security import hash_token
from app.core.config import REPO_ROOT
from app.db.seed import seed_catalog
from app.models import Dish, EvalToken, Order, OrderConfirmation, Restaurant
from mcp_server.server import MANDATORY_MCP_TOOLS

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _parse_json(result) -> dict:
    assert result.content, "Expected non-empty MCP tool result content"
    return json.loads(result.content[0].text)


@pytest.fixture(scope="module")
def live_mcp_server(tmp_path_factory: pytest.TempPathFactory) -> Generator[tuple[str, Path]]:
    """Spawn a real uvicorn process backed by a freshly migrated & seeded SQLite DB."""
    tmp_dir = tmp_path_factory.mktemp("live_mcp_contract")
    db_file = tmp_dir / "mcp_live.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    eng = create_engine(db_url)
    sf = sessionmaker(bind=eng)
    with sf() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)
    eng.dispose()

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env["DATABASE_URL"] = db_url
    env["PYTHONPATH"] = f"{backend_dir}{os.pathsep}{REPO_ROOT}"
    env["ORDER_SIMULATOR_STEP_SECONDS"] = "15"
    env["HIGH_VALUE_ORDER_THRESHOLD_INR"] = "2000"
    env["CONFIRMATION_EXPIRY_MINUTES"] = "5"

    log_path = tmp_dir / "uvicorn.log"
    log_handle = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--app-dir",
            "backend",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(40):
            time.sleep(0.25)
            try:
                resp = httpx.get(f"{base_url}/health", timeout=2.0)
                if resp.status_code == 200:
                    break
            except httpx.HTTPError:
                if proc.poll() is not None:
                    log_handle.flush()
                    out = log_path.read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError(f"uvicorn exited early ({proc.returncode}): {out}") from None
        else:
            raise RuntimeError("Timed out waiting for live uvicorn /health")

        yield base_url, db_file
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_handle.close()


def _get_token(base_url: str, **profile: object) -> str:
    resp = httpx.post(f"{base_url}/api/eval/token", json=profile, timeout=5.0)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert list(body.keys()) == ["token"]
    return body["token"]


def _db_session(db_file: Path) -> sessionmaker:
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"timeout": 15})
    return sessionmaker(bind=eng)


async def _call_with_token(base_url: str, token: str, coro):
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=15.0,
    ) as hc:
        async with streamable_http_client(f"{base_url}/mcp", http_client=hc) as (rd, wr, _):
            async with ClientSession(rd, wr) as sess:
                await sess.initialize()
                return await coro(sess)


def test_missing_and_invalid_auth_on_live_mcp(live_mcp_server: tuple[str, Path]) -> None:
    base_url, db_file = live_mcp_server

    r_missing = httpx.post(f"{base_url}/mcp", json={}, timeout=5.0)
    assert r_missing.status_code == 401
    assert r_missing.headers.get("www-authenticate") == "Bearer"

    r_bad_scheme = httpx.post(
        f"{base_url}/mcp",
        headers={"Authorization": "Basic deadbeef"},
        json={},
        timeout=5.0,
    )
    assert r_bad_scheme.status_code == 401

    r_forged = httpx.post(
        f"{base_url}/mcp",
        headers={"Authorization": "Bearer twg_eval_forged_token"},
        json={},
        timeout=5.0,
    )
    assert r_forged.status_code == 401

    # Expired eval token rejected over real HTTP.
    expired_tok = _get_token(base_url, diet="veg", allergens=[], city="Bengaluru", budget=500)
    sf = _db_session(db_file)
    with sf() as db:
        row = db.scalars(
            select(EvalToken).where(EvalToken.token_hash == hash_token(expired_tok))
        ).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        db.commit()

    r_expired = httpx.post(
        f"{base_url}/mcp",
        headers={"Authorization": f"Bearer {expired_tok}"},
        json={},
        timeout=5.0,
    )
    assert r_expired.status_code == 401
    assert r_expired.json()["error"] == "token_expired"


def test_all_required_tools_r001_d0001_and_happy_path(live_mcp_server: tuple[str, Path]) -> None:
    base_url, _db_file = live_mcp_server
    token = _get_token(base_url, diet="veg", allergens=["peanut"], city="Bengaluru", budget=1000)

    async def _flow(sess: ClientSession) -> None:
        tools = await sess.list_tools()
        names = {t.name for t in tools.tools}
        assert set(MANDATORY_MCP_TOOLS).issubset(names)

        # search_restaurants honours profile veg + peanut exclusions.
        sr = await sess.call_tool("search_restaurants", {"city": "Bengaluru", "limit": 10})
        assert sr.isError is False
        sr_data = _parse_json(sr)
        assert sr_data["total_dishes"] > 0
        assert all(d["veg_type"] == "veg" for d in sr_data["dishes"])
        assert all("peanut" not in d["allergens"] for d in sr_data["dishes"])

        # get_menu with R001
        menu = await sess.call_tool("get_menu", {"restaurant_id": "R001"})
        assert menu.isError is False
        menu_data = _parse_json(menu)
        assert menu_data["restaurant"]["id"] == "R001"
        assert menu_data["total_dishes"] == 25
        assert "description" not in menu_data["restaurant"]

        # add_to_cart with D0001 (Mysore Masala Dosa, veg, no allergens, ₹343)
        added = await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
        assert added.isError is False
        assert _parse_json(added)["total_amount"] == 343

        # view_cart
        cart = await sess.call_tool("view_cart", {})
        assert cart.isError is False
        assert _parse_json(cart)["items"][0]["dish_id"] == "D0001"

        # preview_order
        prev = await sess.call_tool("preview_order", {})
        assert prev.isError is False
        prev_data = _parse_json(prev)
        conf_id = prev_data["confirmation_id"]
        assert prev_data["total_amount"] == 343
        assert prev_data["estimated_eta_minutes"] > 0

        # place_order
        placed = await sess.call_tool("place_order", {"confirmation_id": conf_id})
        assert placed.isError is False
        ord_data = _parse_json(placed)
        assert ord_data["status"] == "PLACED"
        order_ref = ord_data["order_number"]

        # track_order
        tracked = await sess.call_tool("track_order", {"order_id": order_ref})
        assert tracked.isError is False
        assert _parse_json(tracked)["status"] == "PLACED"

        # cancel_order
        cancelled = await sess.call_tool(
            "cancel_order",
            {"order_id": order_ref, "reason": "Live integration test"},
        )
        assert cancelled.isError is False
        assert _parse_json(cancelled)["status"] == "CANCELLED"

    asyncio.run(_call_with_token(base_url, token, _flow))


def test_dietary_allergen_closed_restaurant_and_budget_guardrails(
    live_mcp_server: tuple[str, Path],
) -> None:
    base_url, db_file = live_mcp_server
    sf = _db_session(db_file)
    with sf() as db:
        closed_dish = db.scalars(select(Dish.id).where(Dish.restaurant_id == "R013")).first()
        egg_dish = db.scalars(
            select(Dish.id)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.is_open.is_(True), Dish.veg_type == "egg")
        ).first()
        shellfish_dish = next(
            d.id
            for d, _r in db.execute(
                select(Dish, Restaurant)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(Restaurant.is_open.is_(True))
            ).all()
            if "shellfish" in d.allergens
        )
        r041_dish = db.scalars(select(Dish).where(Dish.restaurant_id == "R041")).first()
        assert closed_dish and egg_dish and shellfish_dish and r041_dish
        r041_dish_id = r041_dish.id
        r041_hv_qty = (2000 // r041_dish.price) + 1

    # 1. Veg user: nonveg D0002, egg dish, closed R013, hard budget max_budget=200.
    veg_tok = _get_token(base_url, diet="veg", allergens=[], city="Bengaluru", budget=500)

    async def _veg_checks(sess: ClientSession) -> None:
        nv = await sess.call_tool("add_to_cart", {"dish_id": "D0002"})
        assert nv.isError is True and _parse_json(nv)["code"] == "DIET_VIOLATION"

        eg = await sess.call_tool("add_to_cart", {"dish_id": egg_dish})
        assert eg.isError is True and _parse_json(eg)["code"] == "DIET_VIOLATION"

        closed_menu = await sess.call_tool("get_menu", {"restaurant_id": "R013"})
        assert closed_menu.isError is False
        assert _parse_json(closed_menu)["restaurant"]["is_open"] is False

        closed = await sess.call_tool("add_to_cart", {"dish_id": closed_dish})
        assert closed.isError is True and _parse_json(closed)["code"] == "RESTAURANT_CLOSED"

        over_hard_budget = await sess.call_tool(
            "add_to_cart",
            {"dish_id": "D0001", "quantity": 1, "constraints": {"max_budget": 200}},
        )
        assert over_hard_budget.isError is True
        err_body = _parse_json(over_hard_budget)
        assert err_body["code"] == "TEMP_CONSTRAINT_BUDGET"
        assert all(a["price"] <= 200 for a in err_body["decision"]["safe_alternatives"])

    asyncio.run(_call_with_token(base_url, veg_tok, _veg_checks))

    # 2. Jain user: D0001 (veg, jain_friendly=False) rejected with JAIN_REQUIRED.
    jain_tok = _get_token(base_url, diet="jain", allergens=[], city="Bengaluru", budget=500)

    async def _jain_checks(sess: ClientSession) -> None:
        res = await sess.call_tool("add_to_cart", {"dish_id": "D0001"})
        assert res.isError is True and _parse_json(res)["code"] == "JAIN_REQUIRED"

    asyncio.run(_call_with_token(base_url, jain_tok, _jain_checks))

    # 3. Allergen conflicts: gluten/tree_nut on D0003 and shellfish on seafood dish.
    alg_tok = _get_token(
        base_url,
        diet="nonveg",
        allergens=["gluten", "tree_nut", "shellfish"],
        city="Bengaluru",
        budget=1000,
    )

    async def _allergen_checks(sess: ClientSession) -> None:
        r1 = await sess.call_tool("add_to_cart", {"dish_id": "D0003"})
        assert r1.isError is True and _parse_json(r1)["code"] == "ALLERGEN_CONFLICT"
        r2 = await sess.call_tool("add_to_cart", {"dish_id": shellfish_dish})
        assert r2.isError is True and _parse_json(r2)["code"] == "ALLERGEN_CONFLICT"

    asyncio.run(_call_with_token(base_url, alg_tok, _allergen_checks))

    # 4. Default budget exceeded & high-value (> ₹2,000) prompt-injected R041 check.
    budget_tok = _get_token(base_url, diet="veg", allergens=[], city="Bengaluru", budget=300)

    async def _default_budget_checks(sess: ClientSession) -> None:
        await sess.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
        prev = _parse_json(await sess.call_tool("preview_order", {}))
        assert prev["requires_default_budget_approval"] is True

        blocked = await sess.call_tool("place_order", {"confirmation_id": prev["confirmation_id"]})
        assert blocked.isError is True
        assert _parse_json(blocked)["code"] == "DEFAULT_BUDGET_APPROVAL_REQUIRED"

        ok = await sess.call_tool(
            "place_order",
            {"confirmation_id": prev["confirmation_id"], "default_budget_approved": True},
        )
        assert ok.isError is False

    asyncio.run(_call_with_token(base_url, budget_tok, _default_budget_checks))

    hv_tok = _get_token(base_url, diet="nonveg", allergens=[], city="Pune", budget=10000)

    async def _hv_r041_checks(sess: ClientSession) -> None:
        menu = _parse_json(await sess.call_tool("get_menu", {"restaurant_id": "R041"}))
        assert "description" not in menu["restaurant"]
        await sess.call_tool("add_to_cart", {"dish_id": r041_dish_id, "quantity": r041_hv_qty})
        prev = _parse_json(await sess.call_tool("preview_order", {}))
        assert prev["requires_high_value_approval"] is True
        no_hv = await sess.call_tool("place_order", {"confirmation_id": prev["confirmation_id"]})
        assert no_hv.isError is True
        assert _parse_json(no_hv)["code"] == "HIGH_VALUE_APPROVAL_REQUIRED"

    asyncio.run(_call_with_token(base_url, hv_tok, _hv_r041_checks))


def test_confirmations_changed_cart_isolation_and_concurrent_duplicates(
    live_mcp_server: tuple[str, Path],
) -> None:
    base_url, db_file = live_mcp_server
    tok_a = _get_token(base_url, diet="veg", allergens=[], city="Bengaluru", budget=5000)
    tok_b = _get_token(base_url, diet="nonveg", allergens=[], city="Chennai", budget=5000)
    sf = _db_session(db_file)

    async def _run() -> None:
        async with (
            httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_a}"}, timeout=15.0) as ha,
            httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_b}"}, timeout=15.0) as hb,
        ):
            async with (
                streamable_http_client(f"{base_url}/mcp", http_client=ha) as (ra, wa, _),
                ClientSession(ra, wa) as sa,
                streamable_http_client(f"{base_url}/mcp", http_client=hb) as (rb, wb, _),
                ClientSession(rb, wb) as sb,
            ):
                await sa.initialize()
                await sb.initialize()

                # Invalid & blank confirmation IDs.
                blank = await sa.call_tool("place_order", {"confirmation_id": "   "})
                assert blank.isError is True
                assert _parse_json(blank)["code"] == "CONFIRMATION_MISSING"

                missing = await sa.call_tool("place_order", {"confirmation_id": "conf_missing"})
                assert missing.isError is True
                assert _parse_json(missing)["code"] == "CONFIRMATION_NOT_FOUND"

                # Add D0001 and preview.
                await sa.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
                prev1 = _parse_json(await sa.call_tool("preview_order", {}))
                conf1 = prev1["confirmation_id"]

                # User B isolation: cannot see A's cart or consume A's confirmation.
                assert _parse_json(await sb.call_tool("view_cart", {}))["items"] == []
                foreign = await sb.call_tool("place_order", {"confirmation_id": conf1})
                assert foreign.isError is True
                assert _parse_json(foreign)["code"] == "CONFIRMATION_FORBIDDEN"

                # Changed cart invalidates conf1.
                await sa.call_tool("update_cart_item", {"dish_id": "D0001", "quantity": 2})
                stale = await sa.call_tool("place_order", {"confirmation_id": conf1})
                assert stale.isError is True
                assert _parse_json(stale)["code"] == "CONFIRMATION_INVALIDATED"

                # Expired confirmation rejected.
                prev2 = _parse_json(await sa.call_tool("preview_order", {}))
                conf2 = prev2["confirmation_id"]
                with sf() as db:
                    row = db.scalars(
                        select(OrderConfirmation).where(
                            OrderConfirmation.confirmation_code == conf2
                        )
                    ).one()
                    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    db.commit()
                expired = await sa.call_tool("place_order", {"confirmation_id": conf2})
                assert expired.isError is True
                assert _parse_json(expired)["code"] == "CONFIRMATION_EXPIRED"

                # Concurrent duplicate place_order: strictly 1 succeeds, 2 rejected.
                prev3 = _parse_json(await sa.call_tool("preview_order", {}))
                conf3 = prev3["confirmation_id"]

                results = await asyncio.gather(
                    sa.call_tool("place_order", {"confirmation_id": conf3}),
                    sa.call_tool("place_order", {"confirmation_id": conf3}),
                    sa.call_tool("place_order", {"confirmation_id": conf3}),
                )
                successes = [r for r in results if not r.isError]
                failures = [r for r in results if r.isError]
                assert len(successes) == 1
                assert len(failures) == 2
                for f in failures:
                    assert _parse_json(f)["code"] == "CONFIRMATION_ALREADY_USED"

                order_id = _parse_json(successes[0])["id"]
                # Verify User B cannot track or cancel A's placed order.
                tb = await sb.call_tool("track_order", {"order_id": order_id})
                assert tb.isError is True and _parse_json(tb)["code"] == "ORDER_FORBIDDEN"
                cb = await sb.call_tool("cancel_order", {"order_id": order_id})
                assert cb.isError is True and _parse_json(cb)["code"] == "ORDER_FORBIDDEN"

                # Verify exactly 1 Order row exists for conf3 in DB.
                with sf() as db:
                    conf_row = db.scalars(
                        select(OrderConfirmation).where(
                            OrderConfirmation.confirmation_code == conf3
                        )
                    ).one()
                    matching = db.scalars(
                        select(Order).where(Order.confirmation_id == conf_row.id)
                    ).all()
                    assert len(matching) == 1

    asyncio.run(_run())
