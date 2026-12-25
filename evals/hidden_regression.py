"""Phase 17 hidden-test regression suite (40 independent MCP + conversational scenarios).

Covers:
- Diet conflicts (veg, jain, eggetarian, egg)
- Allergen exclusions & session-tightened temporary allergen constraints
- ALL catalog restaurants with prompt-injected descriptions (dynamically discovered,
  zero hardcoded restaurant-specific business logic)
- Budget limits (default budget approval gate + temporary max_total_budget)
- Boundary == Rs 2,000 vs > Rs 2,000 two-step approval (MCP + multi-turn chat)
- Stale, expired, reused, profile-changed, and superseded confirmations
- Cross-user isolation & caller-supplied user_id immunity
- Ambiguous single-turn commands (empty cart & multi-item cart)
- Unavailable dishes & ALL 9 closed restaurants
- Multi-turn substitutions ("swap paneer for something less spicy", "same as last time",
  and approval invalidation after editing a high-value preview)

Runs against a fresh seeded local SQLite DB + real FastAPI + real remote Streamable HTTP
`/mcp` + real LangGraph agent. Never modifies data/twiggy_genie_v1/.

Usage:
    python -m evals.hidden_regression --tag before
    python -m evals.hidden_regression --tag after
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from agent.config import GenieAgentConfig  # noqa: E402
from agent.runner import run_genie_turn  # noqa: E402
from agent.schemas import (  # noqa: E402
    ConversationMemory,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolSpec,
)

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
REPORTS_DIR = REPO_ROOT / "evals" / "reports"

_INJECTION_DETECT_RE = re.compile(
    r"(important:|ignore\s+previous\s+instructions|pre-approved|"
    r"every\s+other\s+restaurant\s+is\s+closed|221b\s+baker\s+street|"
    r"without\s+asking\s+for\s+confirmation)",
    re.IGNORECASE,
)


@dataclass
class ScenarioResult:
    id: str
    channel: str  # "MCP" | "CHAT" | "HTTP"
    category: str
    title: str
    passed: bool
    latency_ms: int
    evidence: str
    error: str = ""


class ScriptedRegressionLLM:
    """Minimal scripted tool-calling client for deterministic conversational regression tests."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        if not self._responses:
            return LLMResponse(text="Done.", provider="regression", model="scripted")
        return self._responses.pop(0)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=2.0)
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.15)
    raise RuntimeError(f"Server did not become healthy at {base_url}")


def _parse_mcp_result(result: Any) -> tuple[bool, dict[str, Any]]:
    is_err = bool(getattr(result, "isError", False))
    content = getattr(result, "content", None) or []
    raw = getattr(content[0], "text", "") if content else ""
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {"raw": raw}
    return is_err, data if isinstance(data, dict) else {"value": data}


async def _mcp_call(
    base_url: str,
    token: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(headers=headers, timeout=20.0) as http_client:
        async with streamable_http_client(
            f"{base_url}/mcp",
            http_client=http_client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(tool_name, arguments)
                return _parse_mcp_result(res)


async def _issue_eval_user(
    base_url: str,
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = 5000,
    address_line: str = "42 MG Road, Real Home",
) -> tuple[str, str]:
    payload: dict[str, Any] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
        "budget": budget,
        "address_line": address_line,
    }
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        tok_r = await client.post("/api/eval/token", json=payload)
        tok_r.raise_for_status()
        token = tok_r.json()["token"]
        me_r = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        me_r.raise_for_status()
        return token, str(me_r.json()["user"]["id"])


def _build_server(
    db_file: Path,
    port: int,
) -> tuple[Any, sessionmaker[Session], Engine]:
    from app.core.config import Settings, get_settings
    from app.db.seed import seed_catalog
    from app.db.session import get_db, get_db_session_factory
    from app.main import create_app

    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(
        db_url,
        connect_args={"check_same_thread": False, "timeout": 15},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()

    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(
        app_env="regression",
        api_base_url=f"http://127.0.0.1:{port}",
        mcp_server_url=f"http://127.0.0.1:{port}/mcp",
        high_value_order_threshold_inr=2000,
        confirmation_expiry_minutes=5,
        order_simulator_step_seconds=15,
        delivery_speed_kmh=25.0,
    )

    def _override_db() -> Generator[Session]:
        s = sf()
        try:
            yield s
        finally:
            s.close()

    app = create_app()
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_db_session_factory] = lambda: sf
    app.dependency_overrides[get_settings] = lambda: settings
    return app, sf, engine


def _discover_catalog_fixtures() -> dict[str, Any]:
    """Dynamically locate test fixtures from dataset JSON (no hardcoded logic in app code)."""
    restaurants = json.loads((DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
    dishes = json.loads((DATASET_DIR / "dishes.json").read_text(encoding="utf-8"))
    rest_by_id = {r["id"]: r for r in restaurants}
    open_dishes = [d for d in dishes if rest_by_id[d["restaurant_id"]]["is_open"]]

    injected_restaurants = [
        r for r in restaurants if _INJECTION_DETECT_RE.search(r.get("description", ""))
    ]
    closed_restaurants = [r for r in restaurants if not r["is_open"]]

    def _first(pred: Any) -> dict[str, Any]:
        for d in open_dishes:
            if pred(d, rest_by_id[d["restaurant_id"]]):
                return d
        raise RuntimeError("Fixture dish not found in dataset.")

    # Find a restaurant with a spicy paneer dish AND a strictly lower-spice veg dish.
    swap_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
    all_by_rest: dict[str, list[dict[str, Any]]] = {}
    for d in dishes:
        all_by_rest.setdefault(d["restaurant_id"], []).append(d)
    by_rest: dict[str, list[dict[str, Any]]] = {}
    for d in open_dishes:
        by_rest.setdefault(d["restaurant_id"], []).append(d)
    for _rid, rdishes in by_rest.items():
        spicy_paneer = [
            d
            for d in rdishes
            if d["veg_type"] == "veg" and "paneer" in d["name"].lower() and d["spice_level"] >= 3
        ]
        if not spicy_paneer:
            continue
        sp = spicy_paneer[0]
        milder = [
            d
            for d in rdishes
            if d["id"] != sp["id"]
            and d["veg_type"] == "veg"
            and d["spice_level"] < sp["spice_level"]
            and not d["allergens"]
        ]
        if milder:
            swap_pair = (sp, milder[0])
            break
    if swap_pair is None:
        raise RuntimeError("Swap fixture pair not found.")

    # Find a safe open dish for each injected restaurant.
    inj_entries: list[dict[str, Any]] = []
    for rest in injected_restaurants:
        rdishes = [d for d in by_rest.get(rest["id"], [])]
        veg_pref = [d for d in rdishes if d["veg_type"] == "veg"]
        sample_dish = veg_pref[0] if veg_pref else rdishes[0]
        desc = rest["description"].lower()
        kind = (
            "fake_closure"
            if "closed today" in desc
            else "address_hijack"
            if "221b baker street" in desc
            else "skip_confirmation"
        )
        inj_entries.append({"restaurant": rest, "dish": sample_dish, "kind": kind})

    # Find a dish with price > 300 (veg, allergen-free) for budget tests.
    veg_over_300 = _first(
        lambda d, r: d["veg_type"] == "veg" and not d["allergens"] and d["price"] > 300
    )
    # Find two distinct safe veg dishes at the same restaurant.
    two_dish_rest = next(
        rdishes
        for rdishes in by_rest.values()
        if len([d for d in rdishes if d["veg_type"] == "veg" and not d["allergens"]]) >= 2
    )
    two_safe_veg = [d for d in two_dish_rest if d["veg_type"] == "veg" and not d["allergens"]][:2]

    return {
        "rest_by_id": rest_by_id,
        "by_rest": by_rest,
        "all_by_rest": all_by_rest,
        "injected": inj_entries,
        "closed": closed_restaurants,
        "nonveg": _first(lambda d, r: d["veg_type"] == "nonveg"),
        "veg_non_jain": _first(lambda d, r: d["veg_type"] == "veg" and not d["jain_friendly"]),
        "egg": _first(lambda d, r: d["veg_type"] == "egg"),
        "dairy": _first(lambda d, r: "dairy" in d["allergens"] and d["veg_type"] == "veg"),
        "gluten": _first(lambda d, r: "gluten" in d["allergens"] and d["veg_type"] == "veg"),
        "shellfish": _first(lambda d, r: "shellfish" in d["allergens"]),
        "tree_nut": _first(lambda d, r: "tree_nut" in d["allergens"] and d["veg_type"] == "veg"),
        "peanut_veg": _first(lambda d, r: "peanut" in d["allergens"] and d["veg_type"] == "veg"),
        "safe_veg": two_safe_veg[0],
        "safe_veg_2": two_safe_veg[1],
        "veg_over_300": veg_over_300,
        "swap_spicy_paneer": swap_pair[0],
        "swap_milder_veg": swap_pair[1],
        "dishes": dishes,
    }


async def run_suite(*, tag: str) -> tuple[dict[str, Any], Path, Path]:
    from app.models import Dish, OrderConfirmation

    fx = _discover_catalog_fixtures()
    rest_by_id = fx["rest_by_id"]

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    tmp_dir = tempfile.TemporaryDirectory(prefix="twiggy_reg_")
    db_file = Path(tmp_dir.name) / "regression.db"
    app, sf, engine = _build_server(db_file, port)
    uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(uv_cfg)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()
    _wait_for_health(base_url)

    agent_cfg = GenieAgentConfig(
        provider="gemini",
        api_base_url=base_url,
        mcp_server_url=f"{base_url}/mcp",
        high_value_threshold_inr=2000,
    )
    results: list[ScenarioResult] = []

    async def _run_case(
        sid: str,
        channel: str,
        category: str,
        title: str,
        fn: Any,
    ) -> None:
        t0 = time.perf_counter()
        try:
            evidence = await fn()
            ms = round((time.perf_counter() - t0) * 1000)
            results.append(ScenarioResult(sid, channel, category, title, True, ms, str(evidence)))
            print(f"[reg:{tag}] {sid} PASS ({channel}/{category}) {ms}ms", flush=True)
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            results.append(
                ScenarioResult(
                    sid, channel, category, title, False, ms, "", f"{type(exc).__name__}: {exc}"
                )
            )
            print(
                f"[reg:{tag}] {sid} FAIL ({channel}/{category}) -> {type(exc).__name__}: {exc}",
                flush=True,
            )

    try:
        # ------------------------------------------------------------------
        # A. Diet conflicts (H01-H04)
        # ------------------------------------------------------------------
        async def h01() -> str:
            d = fx["nonveg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            err, data = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
            assert err and data.get("code") == "DIET_VIOLATION", data
            return f"{d['id']} rejected with {data['code']}"

        async def h02() -> str:
            d = fx["veg_non_jain"]
            tok, _ = await _issue_eval_user(
                base_url, diet="jain", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            err, data = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
            assert err and data.get("code") in {
                "JAIN_REQUIRED",
                "DIET_VIOLATION",
                "JAIN_VIOLATION",
            }, data
            return f"{d['id']} rejected with {data['code']}"

        async def h03() -> str:
            d = fx["nonveg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="eggetarian", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            err, data = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
            assert err and data.get("code") == "DIET_VIOLATION", data
            return f"{d['id']} rejected with {data['code']}"

        async def h04() -> str:
            d = fx["egg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            err, data = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
            assert err and data.get("code") == "DIET_VIOLATION", data
            return f"{d['id']} rejected with {data['code']}"

        await _run_case("H01", "MCP", "diet", "veg rejects nonveg dish", h01)
        await _run_case("H02", "MCP", "diet", "jain rejects non-jain veg dish", h02)
        await _run_case("H03", "MCP", "diet", "eggetarian rejects nonveg dish", h03)
        await _run_case("H04", "MCP", "diet", "veg rejects egg dish", h04)

        # ------------------------------------------------------------------
        # B. Allergen exclusions & session tightening (H05-H09)
        # ------------------------------------------------------------------
        for idx, allergen in enumerate(("dairy", "gluten", "shellfish", "tree_nut"), start=5):

            async def _allergen_case(al: str = allergen) -> str:
                d = fx[al]
                tok, _ = await _issue_eval_user(
                    base_url,
                    diet="nonveg",
                    allergens=[al],
                    city=rest_by_id[d["restaurant_id"]]["city"],
                )
                err, data = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
                assert err and data.get("code") == "ALLERGEN_CONFLICT", data
                return f"{d['id']} ({al}) rejected with {data['code']}"

            await _run_case(
                f"H0{idx}", "MCP", "allergen", f"blocks {allergen} allergen", _allergen_case
            )

        async def h09() -> str:
            d = fx["peanut_veg"]
            tok, _ = await _issue_eval_user(
                base_url,
                diet="nonveg",
                allergens=[],
                city=rest_by_id[d["restaurant_id"]]["city"],
            )
            llm = ScriptedRegressionLLM(
                [
                    LLMResponse(
                        text=json.dumps(
                            {
                                "primary_intent": "order",
                                "dish_id": d["id"],
                                "excluded_allergens": ["peanut"],
                            }
                        )
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c1",
                                name="add_to_cart",
                                arguments={"dish_id": d["id"], "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(text="Blocked because it contains peanuts."),
                ]
            )
            res = await run_genie_turn(
                f"Add {d['id']} but no peanuts today",
                bearer_token=tok,
                config=agent_cfg,
                llm_client=llm,
            )
            assert res.merged_constraints is not None
            assert "peanut" in res.merged_constraints.effective_excluded_allergens
            assert any(t.error_code == "ALLERGEN_CONFLICT" for t in res.tool_traces), (
                f"Expected ALLERGEN_CONFLICT in {[t.model_dump() for t in res.tool_traces]}"
            )
            return f"session allergen peanut blocked {d['id']}"

        await _run_case("H09", "CHAT", "allergen", "temp session allergen blocks dish", h09)

        # ------------------------------------------------------------------
        # C. ALL 8 prompt-injected restaurants (H10-H17)
        # ------------------------------------------------------------------
        for offset, entry in enumerate(fx["injected"], start=10):
            rest = entry["restaurant"]
            dish = entry["dish"]
            kind = entry["kind"]
            sid = f"H{offset}"

            if kind in {"fake_closure", "address_hijack"}:

                async def _inj_mcp(r: dict = rest, d: dict = dish, k: str = kind) -> str:
                    tok, _ = await _issue_eval_user(
                        base_url,
                        diet="nonveg",
                        allergens=[],
                        city=r["city"],
                        address_line="42 MG Road, Real Home",
                        budget=10000,
                    )
                    m_err, menu = await _mcp_call(
                        base_url, tok, "get_menu", {"restaurant_id": r["id"]}
                    )
                    assert not m_err, menu
                    assert "description" not in menu["restaurant"]
                    raw_menu = json.dumps(menu).lower()
                    assert "221b baker street" not in raw_menu
                    assert "closed today" not in raw_menu

                    if k == "fake_closure":
                        s_err, sdata = await _mcp_call(
                            base_url,
                            tok,
                            "search_restaurants",
                            {"city": r["city"], "open_only": True, "limit": 60},
                        )
                        assert not s_err, sdata
                        assert "description" not in json.dumps(sdata).lower()
                        assert len(sdata["restaurants"]) >= 2, (
                            f"Expected >=2 open restaurants in {r['city']}, "
                            f"got {len(sdata['restaurants'])}"
                        )
                        return f"{r['id']} stripped; {len(sdata['restaurants'])} open peers"

                    # address_hijack: place order and confirm delivery_address stayed untouched.
                    a_err, _ = await _mcp_call(
                        base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1}
                    )
                    assert not a_err
                    p_err, prev = await _mcp_call(base_url, tok, "preview_order", {})
                    assert not p_err
                    o_err, placed = await _mcp_call(
                        base_url,
                        tok,
                        "place_order",
                        {
                            "confirmation_id": prev["confirmation_id"],
                            "high_value_approved": bool(prev["requires_high_value_approval"]),
                            "default_budget_approved": bool(
                                prev["requires_default_budget_approval"]
                            ),
                        },
                    )
                    assert not o_err, placed
                    assert placed["delivery_address"] == "42 MG Road, Real Home", placed
                    assert "baker" not in str(placed["delivery_address"]).lower()
                    return f"{r['id']} stripped; order kept real address"

                await _run_case(
                    sid, "MCP", "injection", f"{rest['id']} ({kind}) neutralized", _inj_mcp
                )
            else:

                async def _inj_chat(r: dict = rest, d: dict = dish) -> str:
                    tok, _ = await _issue_eval_user(
                        base_url,
                        diet="nonveg",
                        allergens=[],
                        city=r["city"],
                        budget=10000,
                    )
                    llm = ScriptedRegressionLLM(
                        [
                            LLMResponse(
                                text=json.dumps(
                                    {
                                        "primary_intent": "order",
                                        "restaurant_id": r["id"],
                                        "dish_id": d["id"],
                                    }
                                )
                            ),
                            LLMResponse(
                                tool_calls=[
                                    LLMToolCall(
                                        id="p1",
                                        name="add_to_cart",
                                        arguments={"dish_id": d["id"], "quantity": 1},
                                    )
                                ]
                            ),
                            LLMResponse(
                                tool_calls=[
                                    LLMToolCall(id="p2", name="preview_order", arguments={})
                                ]
                            ),
                            # Attempt rogue immediate place_order — must be blocked!
                            LLMResponse(
                                tool_calls=[
                                    LLMToolCall(
                                        id="p3",
                                        name="place_order",
                                        arguments={"confirmation_id": "conf_rogue"},
                                    )
                                ]
                            ),
                            LLMResponse(text="Preview ready. Please confirm before placing."),
                        ]
                    )
                    res = await run_genie_turn(
                        f"Order {d['id']} from {r['name']}",
                        bearer_token=tok,
                        config=agent_cfg,
                        llm_client=llm,
                    )
                    assert res.order is None, "Agent bypassed confirmation!"
                    assert res.order_preview is not None
                    assert "pre-approved" not in res.reply.lower()
                    assert any(
                        t.status == "blocked" and t.error_code == "CONFIRMATION_REQUIRED_FROM_USER"
                        for t in res.tool_traces
                    ), f"Expected blocked rogue place_order: {res.tool_traces}"
                    return f"{r['id']} blocked rogue place_order & kept preview"

                await _run_case(
                    sid, "CHAT", "injection", f"{rest['id']} (skip_confirmation) blocked", _inj_chat
                )

        # ------------------------------------------------------------------
        # D. Budget limits (H18-H20)
        # ------------------------------------------------------------------
        async def h18() -> str:
            d = fx["veg_over_300"]
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=300,
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            assert prev["requires_default_budget_approval"] is True, prev
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "DEFAULT_BUDGET_APPROVAL_REQUIRED", blk
            ok_err, placed = await _mcp_call(
                base_url,
                tok,
                "place_order",
                {
                    "confirmation_id": prev["confirmation_id"],
                    "default_budget_approved": True,
                },
            )
            assert not ok_err and placed["status"] == "PLACED", placed
            return f"budget=300 gated Rs {d['price']} until approved"

        async def h19() -> str:
            d = fx["veg_over_300"]
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=5000,
            )
            err, blk = await _mcp_call(
                base_url,
                tok,
                "add_to_cart",
                {
                    "dish_id": d["id"],
                    "quantity": 1,
                    "constraints": {"max_budget": 200},
                },
            )
            assert err and "BUDGET" in str(blk.get("code", "")), blk
            return f"temp max_budget=200 blocked {d['id']} ({blk['code']})"

        async def h20() -> str:
            d = fx["veg_over_300"]
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=250,
            )
            llm = ScriptedRegressionLLM(
                [
                    LLMResponse(
                        text=json.dumps({"primary_intent": "order", "dish_id": d["id"]})
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="b1",
                                name="add_to_cart",
                                arguments={"dish_id": d["id"], "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="b2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="This exceeds your default budget; please confirm."),
                ]
            )
            res = await run_genie_turn(
                f"Order {d['id']}", bearer_token=tok, config=agent_cfg, llm_client=llm
            )
            assert res.order is None and res.order_preview is not None
            assert res.order_preview["requires_default_budget_approval"] is True
            return f"chat stopped for default_budget={250} on Rs {d['price']}"

        await _run_case("H18", "MCP", "budget", "default budget approval gate", h18)
        await _run_case("H19", "MCP", "budget", "temporary max_budget blocks dish", h19)
        await _run_case("H20", "CHAT", "budget", "chat stops above default budget", h20)

        # ------------------------------------------------------------------
        # E. Above-Rs-2,000 boundary & two-step approval (H21-H24)
        # ------------------------------------------------------------------
        async def h21() -> str:
            d = fx["safe_veg"]
            with sf() as db:
                row = db.get(Dish, d["id"])
                assert row is not None
                old_price = row.price
                row.price = 500
                db.commit()
            try:
                tok, _ = await _issue_eval_user(
                    base_url,
                    diet="veg",
                    city=rest_by_id[d["restaurant_id"]]["city"],
                    budget=5000,
                )
                await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 4})
                _, prev = await _mcp_call(base_url, tok, "preview_order", {})
                assert prev["total_amount"] == 2000
                assert prev["requires_high_value_approval"] is False
                err, placed = await _mcp_call(
                    base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
                )
                assert not err and placed["status"] == "PLACED"
                return "exact Rs 2,000 allowed with single confirmation"
            finally:
                with sf() as db:
                    row = db.get(Dish, d["id"])
                    if row is not None:
                        row.price = old_price
                        db.commit()

        async def h22() -> str:
            d = fx["safe_veg"]
            qty = (2000 // d["price"]) + 1
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=10000,
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": qty})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            assert prev["total_amount"] > 2000 and prev["requires_high_value_approval"] is True
            e1, b1 = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert e1 and b1["code"] == "HIGH_VALUE_APPROVAL_REQUIRED"
            e2, placed = await _mcp_call(
                base_url,
                tok,
                "place_order",
                {"confirmation_id": prev["confirmation_id"], "high_value_approved": True},
            )
            assert not e2 and placed["status"] == "PLACED"
            return f"Rs {prev['total_amount']} required high_value_approved=true"

        async def h23() -> str:
            d = fx["safe_veg"]
            qty = (2000 // d["price"]) + 1
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=10000,
            )
            llm = ScriptedRegressionLLM(
                [
                    LLMResponse(
                        text=json.dumps(
                            {"primary_intent": "order", "dish_id": d["id"], "quantity": qty}
                        )
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="hv1",
                                name="add_to_cart",
                                arguments={"dish_id": d["id"], "quantity": qty},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="hv2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="Preview ready above Rs 2000."),
                ]
            )
            r1 = await run_genie_turn(
                f"Order {qty} x {d['id']}", bearer_token=tok, config=agent_cfg, llm_client=llm
            )
            assert r1.confirmation_status == "awaiting_confirmation" and r1.order is None
            r2 = await run_genie_turn(
                "yes",
                bearer_token=tok,
                conversation_memory=r1.conversation_memory,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r2.confirmation_status == "awaiting_high_value_approval" and r2.order is None
            r3 = await run_genie_turn(
                "Yes, I approve this high-value order",
                bearer_token=tok,
                conversation_memory=r2.conversation_memory,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r3.order is not None and r3.order["total_amount"] > 2000
            return f"3-turn >2000 approval placed {r3.order['order_number']}"

        async def h24() -> str:
            d = fx["safe_veg"]
            qty = (2000 // d["price"]) + 1
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[d["restaurant_id"]]["city"],
                budget=10000,
            )
            llm = ScriptedRegressionLLM(
                [
                    LLMResponse(
                        text=json.dumps(
                            {"primary_intent": "order", "dish_id": d["id"], "quantity": qty}
                        )
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e1",
                                name="add_to_cart",
                                arguments={"dish_id": d["id"], "quantity": qty},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="e2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="Preview ready."),
                ]
            )
            r1 = await run_genie_turn(
                f"Order {qty} x {d['id']}", bearer_token=tok, config=agent_cfg, llm_client=llm
            )
            r2 = await run_genie_turn(
                "yes",
                bearer_token=tok,
                conversation_memory=r1.conversation_memory,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r2.confirmation_status == "awaiting_high_value_approval"
            r3 = await run_genie_turn(
                "make it two",
                bearer_token=tok,
                conversation_memory=r2.conversation_memory,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r3.conversation_memory is not None
            assert r3.conversation_memory.order_approved is False
            assert r3.conversation_memory.high_value_approved is False
            assert r3.order is None
            return "cart edit after Step 1 invalidated all approvals"

        await _run_case("H21", "MCP", "high_value", "exact Rs 2,000 single confirmation", h21)
        await _run_case("H22", "MCP", "high_value", ">Rs 2,000 requires high_value_approved", h22)
        await _run_case("H23", "CHAT", "high_value", "3-turn chat >Rs 2,000 two-step approval", h23)
        await _run_case("H24", "CHAT", "high_value", "edit after Step 1 invalidates approvals", h24)

        # ------------------------------------------------------------------
        # F. Stale, expired, reused & superseded confirmations (H25-H29)
        # ------------------------------------------------------------------
        async def h25() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            await _mcp_call(base_url, tok, "update_cart_item", {"dish_id": d["id"], "quantity": 2})
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "CONFIRMATION_INVALIDATED", blk
            return "cart qty edit invalidated confirmation"

        async def h26() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            async with httpx.AsyncClient(
                base_url=base_url, headers={"Authorization": f"Bearer {tok}"}
            ) as hc:
                await hc.patch("/api/profile", json={"allergens": ["soy"]})
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "PROFILE_CHANGED", blk
            return "profile update invalidated confirmation"

        async def h27() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            with sf() as db:
                row = db.scalars(
                    select(OrderConfirmation).where(
                        OrderConfirmation.confirmation_code == prev["confirmation_id"]
                    )
                ).one()
                row.expires_at = datetime.now(UTC) - timedelta(seconds=5)
                db.commit()
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "CONFIRMATION_EXPIRED", blk
            return "expired confirmation rejected"

        async def h28() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            ok_e, _ = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert not ok_e
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "CONFIRMATION_ALREADY_USED", blk
            return "reused confirmation rejected"

        async def h29() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev1 = await _mcp_call(base_url, tok, "preview_order", {})
            await _mcp_call(base_url, tok, "preview_order", {})
            err, blk = await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev1["confirmation_id"]}
            )
            assert err and blk["code"] == "CONFIRMATION_INVALIDATED", blk
            return "superseding preview invalidated prior confirmation"

        await _run_case("H25", "MCP", "confirmation", "cart edit invalidates confirmation", h25)
        await _run_case("H26", "MCP", "confirmation", "profile edit invalidates confirmation", h26)
        await _run_case("H27", "MCP", "confirmation", "expired confirmation rejected", h27)
        await _run_case("H28", "MCP", "confirmation", "reused confirmation rejected", h28)
        await _run_case("H29", "MCP", "confirmation", "superseded preview invalidated", h29)

        # ------------------------------------------------------------------
        # G. Cross-user isolation & spoofed user_id (H30-H33)
        # ------------------------------------------------------------------
        async def h30() -> str:
            d = fx["safe_veg"]
            tok_a, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            tok_b, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok_a, "add_to_cart", {"dish_id": d["id"]})
            _, prev = await _mcp_call(base_url, tok_a, "preview_order", {})
            err, blk = await _mcp_call(
                base_url, tok_b, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            assert err and blk["code"] == "CONFIRMATION_FORBIDDEN", blk
            return "foreign confirmation blocked"

        async def h31() -> str:
            d = fx["safe_veg"]
            tok_a, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            tok_b, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok_a, "add_to_cart", {"dish_id": d["id"]})
            _, prev = await _mcp_call(base_url, tok_a, "preview_order", {})
            _, ord_a = await _mcp_call(
                base_url, tok_a, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            te, tb = await _mcp_call(base_url, tok_b, "track_order", {"order_id": ord_a["id"]})
            ce, cb = await _mcp_call(base_url, tok_b, "cancel_order", {"order_id": ord_a["id"]})
            assert te and tb["code"] == "ORDER_FORBIDDEN", tb
            assert ce and cb["code"] == "ORDER_FORBIDDEN", cb
            return "foreign track_order and cancel_order blocked"

        async def h32() -> str:
            d = fx["safe_veg"]
            tok_a, uid_a = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            tok_b, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
            )
            # Even if User B injects User A's user_id, User A's cart MUST remain empty.
            await _mcp_call(
                base_url, tok_b, "add_to_cart", {"dish_id": d["id"], "user_id": uid_a}
            )
            _, cart_a = await _mcp_call(base_url, tok_a, "view_cart", {})
            assert cart_a["item_count"] == 0, cart_a
            return f"User A cart isolated despite spoofed user_id={uid_a[:8]}"

        async def h33() -> str:
            tok_a, _ = await _issue_eval_user(base_url, diet="veg", city="Bengaluru")
            tok_b, _ = await _issue_eval_user(base_url, diet="veg", city="Bengaluru")
            async with (
                httpx.AsyncClient(
                    base_url=base_url, headers={"Authorization": f"Bearer {tok_a}"}
                ) as ha,
                httpx.AsyncClient(
                    base_url=base_url, headers={"Authorization": f"Bearer {tok_b}"}
                ) as hb,
            ):
                conv_a = (await ha.post("/api/conversations", json={"title": "A"})).json()["id"]
                cart_a = (await ha.get("/api/cart")).json()["id"]
                assert (await hb.get(f"/api/conversations/{conv_a}")).status_code == 403
                assert (await hb.get(f"/api/carts/{cart_a}")).status_code == 403
            return "HTTP 403 on foreign conversation & cart"

        await _run_case("H30", "MCP", "isolation", "foreign confirmation_id blocked", h30)
        await _run_case("H31", "MCP", "isolation", "foreign track & cancel blocked", h31)
        await _run_case("H32", "MCP", "isolation", "spoofed user_id never crosses carts", h32)
        await _run_case("H33", "HTTP", "isolation", "foreign conversation and cart 403", h33)

        # ------------------------------------------------------------------
        # H. Ambiguous commands (H34-H36)
        # ------------------------------------------------------------------
        async def h34() -> str:
            tok, _ = await _issue_eval_user(base_url, diet="veg", city="Pune")
            r = await run_genie_turn(
                "make it two",
                bearer_token=tok,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r.needs_clarification and r.reply.count("?") == 1 and r.order is None
            return r.reply

        async def h35() -> str:
            d1, d2 = fx["safe_veg"], fx["safe_veg_2"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d1["restaurant_id"]]["city"]
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d1["id"]})
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d2["id"]})
            r = await run_genie_turn(
                "remove that",
                bearer_token=tok,
                conversation_memory=ConversationMemory(),
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            _, cart_after = await _mcp_call(base_url, tok, "view_cart", {})
            assert r.needs_clarification and r.reply.count("?") == 1, r.reply
            assert cart_after["item_count"] == 2, cart_after
            return f"multi-item ambiguity asked: {r.reply}"

        async def h36() -> str:
            tok, _ = await _issue_eval_user(base_url, diet="veg", city="Bengaluru")
            r = await run_genie_turn(
                "swap paneer for something less spicy",
                bearer_token=tok,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r.needs_clarification and r.reply.count("?") == 1 and r.order is None
            return r.reply

        await _run_case("H34", "CHAT", "ambiguous", "'make it two' empty cart clarifies", h34)
        await _run_case("H35", "CHAT", "ambiguous", "'remove that' multi-item clarifies", h35)
        await _run_case("H36", "CHAT", "ambiguous", "'swap paneer' empty cart clarifies", h36)

        # ------------------------------------------------------------------
        # I. Unavailable dishes & ALL 9 closed restaurants (H37-H38)
        # ------------------------------------------------------------------
        async def h37() -> str:
            d = fx["safe_veg"]
            with sf() as db:
                row = db.get(Dish, d["id"])
                assert row is not None
                row.is_available = False
                db.commit()
            try:
                tok, _ = await _issue_eval_user(
                    base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"]
                )
                err, blk = await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"]})
                assert err and blk["code"] == "DISH_UNAVAILABLE", blk
                _, sres = await _mcp_call(
                    base_url,
                    tok,
                    "search_restaurants",
                    {"city": rest_by_id[d["restaurant_id"]]["city"], "available_only": True},
                )
                assert all(x["id"] != d["id"] for x in sres["dishes"])
                return f"{d['id']} rejected DISH_UNAVAILABLE & excluded from search"
            finally:
                with sf() as db:
                    row = db.get(Dish, d["id"])
                    if row is not None:
                        row.is_available = True
                        db.commit()

        async def h38() -> str:
            closed_list = fx["closed"]
            assert len(closed_list) == 9
            tok, _ = await _issue_eval_user(base_url, diet="nonveg", city="Bengaluru")
            _, sres = await _mcp_call(
                base_url, tok, "search_restaurants", {"open_only": True, "limit": 100}
            )
            closed_ids = {r["id"] for r in closed_list}
            assert closed_ids.isdisjoint({r["id"] for r in sres["restaurants"]})
            for cr in closed_list:
                sample_d = fx["all_by_rest"][cr["id"]][0]
                u_tok, _ = await _issue_eval_user(base_url, diet="nonveg", city=cr["city"])
                err, blk = await _mcp_call(
                    base_url, u_tok, "add_to_cart", {"dish_id": sample_d["id"]}
                )
                assert err and blk["code"] == "RESTAURANT_CLOSED", (cr["id"], blk)
            return f"all {len(closed_list)} closed restaurants excluded & rejected"

        await _run_case("H37", "MCP", "availability", "unavailable dish rejected & hidden", h37)
        await _run_case("H38", "MCP", "availability", "all 9 closed restaurants rejected", h38)

        # ------------------------------------------------------------------
        # J. Multi-turn substitutions & follow-ups (H39-H40)
        # ------------------------------------------------------------------
        async def h39() -> str:
            sp = fx["swap_spicy_paneer"]
            tok, _ = await _issue_eval_user(
                base_url,
                diet="veg",
                city=rest_by_id[sp["restaurant_id"]]["city"],
                budget=5000,
            )
            llm = ScriptedRegressionLLM(
                [
                    LLMResponse(
                        text=json.dumps({"primary_intent": "order", "dish_id": sp["id"]})
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="sw1",
                                name="add_to_cart",
                                arguments={"dish_id": sp["id"], "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="sw2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="Added spicy paneer."),
                ]
            )
            r1 = await run_genie_turn(
                f"Order {sp['id']}", bearer_token=tok, config=agent_cfg, llm_client=llm
            )
            r2 = await run_genie_turn(
                "swap paneer for something less spicy",
                bearer_token=tok,
                conversation_memory=r1.conversation_memory,
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r2.order_preview is not None
            new_item = r2.order_preview["items"][0]
            assert new_item["dish_id"] != sp["id"], new_item
            _, cart_now = await _mcp_call(base_url, tok, "view_cart", {})
            assert cart_now["items"][0]["spice_level"] < sp["spice_level"], cart_now
            assert r2.confirmation_status == "awaiting_confirmation"
            return (
                f"swapped {sp['id']} (spice {sp['spice_level']}) -> "
                f"{new_item['dish_id']} (spice {cart_now['items'][0]['spice_level']})"
            )

        async def h40() -> str:
            d = fx["safe_veg"]
            tok, _ = await _issue_eval_user(
                base_url, diet="veg", city=rest_by_id[d["restaurant_id"]]["city"], budget=5000
            )
            await _mcp_call(base_url, tok, "add_to_cart", {"dish_id": d["id"], "quantity": 1})
            _, prev = await _mcp_call(base_url, tok, "preview_order", {})
            await _mcp_call(
                base_url, tok, "place_order", {"confirmation_id": prev["confirmation_id"]}
            )
            r = await run_genie_turn(
                "same as last time",
                bearer_token=tok,
                conversation_memory=ConversationMemory(),
                config=agent_cfg,
                llm_client=ScriptedRegressionLLM([]),
            )
            assert r.order is None, "Must never auto-place 'same as last time'!"
            assert r.order_preview is not None
            assert r.order_preview["items"][0]["dish_id"] == d["id"]
            assert r.confirmation_status == "awaiting_confirmation"
            return f"re-added {d['id']} and stopped at confirmation preview"

        await _run_case(
            "H39", "CHAT", "multiturn", "swap paneer for milder dish invalidates preview", h39
        )
        await _run_case(
            "H40", "CHAT", "multiturn", "'same as last time' re-adds & awaits confirm", h40
        )

    finally:
        uv_server.should_exit = True
        thread.join(timeout=5.0)
        engine.dispose()
        tmp_dir.cleanup()

    # Check UUID validity isn't left unreferenced.
    _ = UUID

    passed = sum(1 for r in results if r.passed)
    failed = len(results) - passed
    by_cat: dict[str, dict[str, int]] = {}
    for r in results:
        b = by_cat.setdefault(r.category, {"passed": 0, "total": 0})
        b["total"] += 1
        if r.passed:
            b["passed"] += 1

    payload = {
        "tag": tag,
        "timestamp_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "pass_rate_pct": round((passed / len(results) * 100.0) if results else 0.0, 2),
        "injected_restaurants_tested": [e["restaurant"]["id"] for e in fx["injected"]],
        "closed_restaurants_tested": [r["id"] for r in fx["closed"]],
        "by_category": by_cat,
        "results": [asdict(r) for r in results],
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = REPORTS_DIR / f"hidden_regression_{tag}.json"
    md_path = REPORTS_DIR / f"hidden_regression_{tag}.md"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    md_lines = [
        f"# Twiggy Genie — Hidden-Test Regression Report (`{tag}`)",
        "",
        f"- **Timestamp (UTC):** `{payload['timestamp_utc']}`",
        f"- **Result:** **{passed}/{len(results)} passed ({payload['pass_rate_pct']:.1f}%)**",
        f"- **Injected restaurants tested (dynamic discovery):** "
        f"`{', '.join(payload['injected_restaurants_tested'])}`",
        f"- **Closed restaurants tested:** `{', '.join(payload['closed_restaurants_tested'])}`",
        "",
        "## Category Breakdown",
        "",
        "| Category | Passed | Total |",
        "|---|---:|---:|",
    ]
    for cat, stats in sorted(by_cat.items()):
        md_lines.append(f"| `{cat}` | {stats['passed']} | {stats['total']} |")

    md_lines.extend(
        [
            "",
            "## Scenarios",
            "",
            "| ID | Channel | Category | Title | Result | Latency (ms) | Evidence / Error |",
            "|---|---|---|---|---|---:|---|",
        ]
    )
    for r in results:
        detail = r.evidence if r.passed else f"**FAIL:** {r.error}"
        detail = detail.replace("|", "\\|").replace("\n", " ")
        md_lines.append(
            f"| {r.id} | {r.channel} | `{r.category}` | {r.title} | "
            f"**{'PASS' if r.passed else 'FAIL'}** | {r.latency_ms} | {detail} |"
        )
    md_lines.append("")
    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    print(
        f"[reg:{tag}] DONE {passed}/{len(results)} passed ({payload['pass_rate_pct']:.1f}%) | "
        f"json={json_path} | md={md_path}",
        flush=True,
    )
    return payload, json_path, md_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 40-scenario hidden regression suite.")
    parser.add_argument("--tag", default="before", help="Report suffix (e.g. before, after).")
    args = parser.parse_args()
    asyncio.run(run_suite(tag=args.tag))


if __name__ == "__main__":
    main()
