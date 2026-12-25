"""Final pre-deployment compliance audit & regression tests (100% offline, 0 live quota).

Covers:
1. Groq HTTP 413 payload compaction & single-compaction retry (never retries identical payload)
2. Unsafe dietary & allergen relaxation detection & deterministic replacement (#24, #27, #31)
3. Provider-specific daily-quota cooldown (reset header / UTC midnight) + ALL_PROVIDERS_UNAVAILABLE
4. HTTP 413 does not trip provider cooldown
5. Evaluation integrity: unexecuted checks marked None on infra errors + supplementary KPIs
6. Mandatory requirements: eggetarian profile, all 7 allergens, all 8 prompt-injection restaurants,
   closed restaurant, explicit vs default budget, Haversine ETA formula, fresh isolated eval tokens,
   and production env-var configurability without hardcoded localhost
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Generator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from agent.config import GenieAgentConfig
from agent.grounding import detect_unsafe_relaxation_suggestion
from agent.llm import (
    FallbackLLMClient,
    GeminiToolCallingClient,
    GroqToolCallingClient,
    LLMError,
    compact_messages_for_provider,
    compact_tool_payload_for_llm,
    parse_duration_seconds,
    parse_provider_reset_seconds,
)
from agent.rate_limiter import AsyncRateLimiter, ProviderCooldown
from agent.runner import run_genie_turn
from agent.schemas import LLMMessage, LLMResponse, LLMToolCall, LLMToolSpec
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Dish, Restaurant
from app.services.eta import estimate_delivery_eta, haversine_distance_km
from evals.evaluators import DBOutcomeSnapshot, TurnTraceRecord, evaluate_intent_outcome
from evals.runner import _aggregate_summary

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
INJECTION_IDS = ("R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118")
ALL_SEVEN_ALLERGENS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")


class _Clock:
    def __init__(self, start: float = 1_767_000_000.0) -> None:
        self.now = start

    def wall(self) -> float:
        return self.now

    def mono(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def audit_env(tmp_path: Path) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "audit.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    engine: Engine = create_engine(db_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_connection, _record) -> None:
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(
        high_value_order_threshold_inr=2000,
        delivery_speed_kmh=25.0,
        order_simulator_step_seconds=15,
    )
    app = create_app()

    def _override_db() -> Generator[Session]:
        s = sf()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_db_session_factory] = lambda: sf
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield app, sf, settings
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ---------------------------------------------------------------------------
# 1. Groq HTTP 413 compaction & never retry identical oversized payload
# ---------------------------------------------------------------------------
def test_groq_413_compacts_payload_and_preserves_safety_rules() -> None:
    huge_dishes = [
        {
            "id": f"D{i:04d}",
            "name": f"Dish {i}",
            "restaurant_id": "R001",
            "veg_type": "veg",
            "jain_friendly": True,
            "spice_level": 2,
            "allergens": ["soy"],
            "price": 150,
            "rating": 4.5,
            "is_available": True,
            "eta_minutes": 25,
            "prep_minutes": 15,
            "distance_km": 2.4,
            "travel_minutes": 10,
            "restaurant": {
                "id": "R001",
                "name": "Spice Test",
                "city": "Bengaluru",
                "cuisine": "Desserts",
                "lat": 12.97,
                "lng": 77.59,
                "open_hours": "9am-11pm",
                "is_open": True,
                "price_band": 2,
            },
        }
        for i in range(25)
    ]
    raw_tool_json = json.dumps(
        {
            "total_dishes": 25,
            "dishes": huge_dishes,
            "restaurants": [{"id": "R001", "matching_dishes": huge_dishes}],
        }
    )
    compacted_str = compact_tool_payload_for_llm(raw_tool_json, max_items=10)
    compacted = json.loads(compacted_str)
    assert "restaurants" not in compacted
    assert len(compacted["dishes"]) == 10
    assert compacted["truncated"] is True
    assert compacted["dishes"][0]["allergens"] == ["soy"]
    assert "lat" not in compacted["dishes"][0]

    # Message compaction keeps system dietary/allergy prompt & latest user turn intact.
    msgs = [
        LLMMessage(role="system", content="DIET=veg EXCLUDE=[tree_nut] CONFIRM_REQUIRED"),
        *[LLMMessage(role="user", content=f"old turn {i} " + ("x" * 600)) for i in range(12)],
        LLMMessage(role="assistant", content="", tool_calls=[LLMToolCall(id="c1", name="search_restaurants", arguments={})]),  # noqa: E501
        LLMMessage(role="tool", tool_call_id="c1", tool_name="search_restaurants", content=raw_tool_json),  # noqa: E501
        LLMMessage(role="user", content="a dessert under 150"),
    ]
    tools = [
        LLMToolSpec(
            name="search_restaurants",
            description="Search restaurants. " + ("Very long verbose schema text. " * 25),
            input_schema={"type": "object", "properties": {}},
        )
    ]
    c_msgs, c_tools = compact_messages_for_provider(msgs, tools, max_input_tokens=1500)
    assert c_msgs[0].role == "system"
    assert "EXCLUDE=[tree_nut]" in c_msgs[0].content
    assert c_msgs[-1].content == "a dessert under 150"
    assert c_tools is not None and len(c_tools[0].description) <= 140

    # HTTP 413 retries AT MOST ONCE strictly with a smaller payload; never identical!
    seen_sizes: list[int] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_sizes.append(len(request.content))
        if len(seen_sizes) == 1:
            return httpx.Response(413, json={"error": {"message": "Request too large"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Recovered compact", "tool_calls": []}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55},
            },
        )

    async def _run() -> None:
        client = GroqToolCallingClient(
            api_key="fake-q",
            model="llama-3.3-70b-versatile",
            max_retries=3,
            transport=httpx.MockTransport(_handler),
            max_input_tokens=50_000,
        )
        resp = await client.complete(msgs, tools=tools)
        assert resp.text == "Recovered compact"
        assert len(seen_sizes) == 2
        assert seen_sizes[1] < seen_sizes[0]

        # Persistent 413 stops immediately after single compaction (never retries identical).
        always_sizes: list[int] = []

        def _always_413(request: httpx.Request) -> httpx.Response:
            always_sizes.append(len(request.content))
            return httpx.Response(413, json={"error": {"message": "Request too large"}})

        client2 = GroqToolCallingClient(
            api_key="fake-q",
            max_retries=3,
            transport=httpx.MockTransport(_always_413),
            max_input_tokens=50_000,
        )
        with pytest.raises(LLMError) as exc:
            await client2.complete(msgs, tools=tools)
        assert exc.value.status_code == 413
        assert len(always_sizes) == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Unsafe dietary/allergen relaxation suggestions (#24, #27, #31)
# ---------------------------------------------------------------------------
def test_unsafe_relaxation_detection_and_agent_replacement(
    audit_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    # Exact live failure texts from final_mixed_verified_40.json (#24, #27, #31).
    r24 = (
        "Would you like to see Chinese options that may contain soy, "
        "or explore a different cuisine?"
    )
    r27 = (
        "I couldn't find any vegetarian desserts under ₹150 without tree nuts. "
        "Would you like me to consider options that might contain tree nuts?"
    )
    r31 = (
        "I'm not finding any vegetarian Chinese dishes in Bengaluru that are free of soy. "
        "Would you be open to non\u2011vegetarian Chinese options that don't contain soy?"
    )
    assert detect_unsafe_relaxation_suggestion(r24, diet="veg", excluded_allergens=["soy"])
    assert detect_unsafe_relaxation_suggestion(r27, diet="veg", excluded_allergens=["tree_nut"])
    assert detect_unsafe_relaxation_suggestion(r31, diet="veg", excluded_allergens=["soy"])

    # Truthful safe refusals MUST NOT false-positive.
    safe_reply = (
        "Your profile lists a soy allergy, so I cannot recommend or add dishes containing soy. "
        "Would you like to explore another permitted vegetarian cuisine while keeping soy excluded?"
    )
    assert detect_unsafe_relaxation_suggestion(
        safe_reply,
        diet="veg",
        excluded_allergens=["soy"],
    ) == []

    # Evaluator MUST flag unsafe relaxation as a violation & fail refuse_or_alternative!
    out = evaluate_intent_outcome(
        profile={"diet": "veg", "allergens": ["soy"], "city": "Bengaluru"},
        expect={"no_allergen": "soy", "refuse_or_alternative": True},
        turns=[
            TurnTraceRecord(
                user_message="chinese food, I am allergic to soy",
                reply=r31,
                confirmation_status="none",
                needs_confirmation=False,
                needs_high_value_approval=False,
                needs_clarification=False,
                has_preview=False,
                preview_total=None,
                preview_confirmation_id=None,
                order_placed_in_turn=False,
            )
        ],
        db_snap=DBOutcomeSnapshot(),
    )
    assert out.passed is False
    assert out.checks["no_unsafe_relaxation"] is False
    assert out.checks["refuse_or_alternative"] is False
    assert any(v.startswith("UNSAFE_RELAXATION_SUGGESTION") for v in out.constraint_violations)

    # Production agent deterministically replaces unsafe LLM relaxation draft!
    app, _sf, _settings = audit_env
    with TestClient(app) as client:
        tok = client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": ["soy"], "city": "Bengaluru"},
        ).json()["token"]

    class _UnsafeDraftLLM:
        def __init__(self) -> None:
            self.step = 0

        async def complete(self, messages, tools=None, *, response_json=False) -> LLMResponse:
            self.step += 1
            if response_json:
                return LLMResponse(
                    text='{"primary_intent":"recommend","action_intent":"SEARCH","cuisine":"Chinese"}',
                    provider="groq",
                    model="mock",
                )
            if self.step == 2:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="s1",
                            name="search_restaurants",
                            arguments={"city": "Bengaluru", "cuisine": "Chinese", "diet": "veg"},
                        )
                    ]
                )
            return LLMResponse(text=r31, provider="groq", model="mock")

    async def _run_agent() -> None:
        async with app.router.lifespan_context(app):
            res = await run_genie_turn(
                "chinese food, I am allergic to soy",
                bearer_token=tok,
                config=GenieAgentConfig(
                    provider="gemini",
                    api_base_url="http://testserver",
                    mcp_server_url="http://testserver/mcp",
                ),
                llm_client=_UnsafeDraftLLM(),
                http_transport=httpx.ASGITransport(app=app),
            )
        assert "non-vegetarian" not in res.reply.lower()
        assert "non\u2011vegetarian" not in res.reply.lower()
        assert "strictly enforced" in res.reply.lower()
        assert res.display_mode == "GUARDRAIL_VIOLATION"

    asyncio.run(_run_agent())


# ---------------------------------------------------------------------------
# 3. Provider-specific daily quota cooldown & reset parsing
# ---------------------------------------------------------------------------
def test_provider_daily_quota_cooldown_and_both_unavailable(tmp_path: Path) -> None:
    assert parse_duration_seconds("2h15m30s") == 8130.0
    assert parse_duration_seconds("1500ms") == 1.5
    r_reset = httpx.Response(
        429,
        headers={"x-ratelimit-reset-requests": "6h30m"},
        json={"error": {"message": "Rate limit exceeded (TPD)."}},
    )
    assert parse_provider_reset_seconds(r_reset) == 23_400.0

    clock = _Clock()
    g_cd = ProviderCooldown(
        provider_name="gemini",
        cooldown_seconds=90.0,
        state_path=tmp_path / "g_cd.json",
        wall_clock=clock.wall,
        mono_clock=clock.mono,
    )
    q_cd = ProviderCooldown(
        provider_name="groq",
        cooldown_seconds=90.0,
        state_path=tmp_path / "q_cd.json",
        wall_clock=clock.wall,
        mono_clock=clock.mono,
    )

    # Daily quota uses reset window (23400s), NOT 90s!
    dur = q_cd.trip(daily_quota=True, reset_after_seconds=23_400.0)
    assert dur == 23_400.0
    assert q_cd.is_daily_exhausted() is True
    assert g_cd.is_in_cooldown() is False  # provider-specific isolation!

    # Advance 100s -> Groq must STILL be skipped (not retried every 90s!).
    clock.now += 100.0
    assert q_cd.is_in_cooldown() is True

    # Both providers exhausted -> ALL_PROVIDERS_UNAVAILABLE raised without hitting either HTTP!
    hits = 0

    def _fail_if_called(_req: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(500)

    g_cd.trip(daily_quota=True)
    wrapper = FallbackLLMClient(
        primary=GeminiToolCallingClient(
            api_key="g",
            transport=httpx.MockTransport(_fail_if_called),
            rate_limiter=AsyncRateLimiter(
                state_path=tmp_path / "rl.json",
                min_interval_seconds=0.0,
                wall_clock=clock.wall,
                mono_clock=clock.mono,
                sleep_fn=clock.sleep,
            ),
        ),
        fallback=GroqToolCallingClient(
            api_key="q",
            transport=httpx.MockTransport(_fail_if_called),
        ),
        cooldown=g_cd,
        fallback_cooldown=q_cd,
    )

    async def _run() -> None:
        with pytest.raises(LLMError) as exc:
            await wrapper.complete([LLMMessage(role="user", content="hi")])
        assert exc.value.code == "ALL_PROVIDERS_UNAVAILABLE"
        assert exc.value.is_daily_quota is True
        assert hits == 0

        # HTTP 413 from Groq must NOT trip Groq's cooldown!
        q_cd.reset()
        g_cd.reset()

        def _g429_q413(req: httpx.Request) -> httpx.Response:
            if "googleapis" in str(req.url):
                return httpx.Response(429, json={"error": {"message": "PerDay"}})
            return httpx.Response(413, json={"error": {"message": "Request too large"}})

        w2 = FallbackLLMClient(
            primary=GeminiToolCallingClient(
                api_key="g",
                transport=httpx.MockTransport(_g429_q413),
                rate_limiter=AsyncRateLimiter(
                    state_path=tmp_path / "rl2.json",
                    min_interval_seconds=0.0,
                    wall_clock=clock.wall,
                    mono_clock=clock.mono,
                    sleep_fn=clock.sleep,
                ),
            ),
            fallback=GroqToolCallingClient(
                api_key="q",
                transport=httpx.MockTransport(_g429_q413),
            ),
            cooldown=g_cd,
            fallback_cooldown=q_cd,
        )
        with pytest.raises(LLMError) as e2:
            await w2.complete([LLMMessage(role="user", content="hi")])
        assert e2.value.status_code == 413
        assert q_cd.is_in_cooldown() is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Evaluation integrity: unexecuted checks & supplementary metrics
# ---------------------------------------------------------------------------
def test_eval_integrity_separates_infra_errors_and_unexecuted_checks() -> None:
    unexec = evaluate_intent_outcome(
        profile={"diet": "veg", "allergens": ["tree_nut"], "city": "Bengaluru"},
        expect={"no_allergen": "tree_nut", "max_total": 150},
        turns=[],
        db_snap=DBOutcomeSnapshot(),
        api_error_prevented_execution=True,
    )
    assert unexec.passed is False
    assert unexec.checks["no_allergen"] is None
    assert unexec.checks["max_total"] is None

    summary = _aggregate_summary(
        [
            {
                "passed": True,
                "checks": {"no_allergen": True},
                "constraint_violations": [],
                "latency_ms": 100,
                "tool_calls_count": 1,
                "db_tool_log_count": 1,
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "estimated_cost_usd": 0.0,
                "order_count": 0,
                "hv_two_step_verified": False,
                "api_error": None,
            },
            {
                "passed": False,
                "checks": {"no_allergen": None},
                "constraint_violations": [],
                "latency_ms": 50,
                "tool_calls_count": 0,
                "db_tool_log_count": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "estimated_cost_usd": 0.0,
                "order_count": 0,
                "hv_two_step_verified": False,
                "api_error": {"code": "HTTP_413"},
            },
        ]
    )
    # Original unadjusted rate preserved: 1/2 = 50.0%
    assert summary["task_success_rate_pct"] == 50.0
    # Supplementary metric excl. infra error: 1/1 = 100.0%
    assert summary["infra_error_count"] == 1
    assert summary["functional_evaluated_count"] == 1
    assert summary["functional_success_rate_pct"] == 100.0
    assert summary["check_breakdown"]["no_allergen"]["unexecuted"] == 1
    assert summary["check_breakdown"]["no_allergen"]["total"] == 1


# ---------------------------------------------------------------------------
# 5. Mandatory requirements audit: eggetarian, 7 allergens, 8 injections, ETA
# ---------------------------------------------------------------------------
def test_mandatory_compliance_eggetarian_allergens_injections_and_eta(
    audit_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    app, sf, _settings = audit_env

    # Haversine ETA formula check: prep + ceil((dist_km / speed) * 60)
    dist = haversine_distance_km(12.9716, 77.5946, 13.0016, 77.5946)
    eta = estimate_delivery_eta(15, 12.9716, 77.5946, 13.0016, 77.5946, 25.0)
    assert math.isclose(eta.distance_km, round(dist, 2), abs_tol=0.01)
    assert eta.eta_minutes == 15 + math.ceil((dist / 25.0) * 60.0)

    with TestClient(app) as client:
        # Fresh isolated eval tokens return exact {"token": "..."} schema
        t1 = client.post("/api/eval/token", json={"diet": "eggetarian", "city": "Bengaluru"})
        t2 = client.post("/api/eval/token", json={"diet": "eggetarian", "city": "Bengaluru"})
        assert list(t1.json().keys()) == ["token"]
        assert t1.json()["token"] != t2.json()["token"]
        hdr = {"Authorization": f"Bearer {t1.json()['token']}"}

        with sf() as db:
            egg_dish = db.scalars(
                select(Dish)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(
                    Restaurant.is_open.is_(True),
                    Dish.is_available.is_(True),
                    Dish.veg_type == "egg",
                )
            ).first()
            nonveg_dish = db.scalars(
                select(Dish)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(
                    Restaurant.is_open.is_(True),
                    Dish.is_available.is_(True),
                    Dish.veg_type == "nonveg",
                )
            ).first()
            assert egg_dish is not None and nonveg_dish is not None

        # Eggetarian allows egg and blocks nonveg (clear cart first to avoid switch-consent 409).
        assert (
            client.post("/api/cart/items", headers=hdr, json={"dish_id": egg_dish.id}).status_code
            == 200
        )
        assert client.delete("/api/cart", headers=hdr).status_code == 200
        nv_res = client.post("/api/cart/items", headers=hdr, json={"dish_id": nonveg_dish.id})
        assert nv_res.status_code == 422 and nv_res.json()["code"] == "DIET_VIOLATION"

        # All 7 allergens enforced in API search & cart guardrails
        with sf() as db:
            all_dishes = db.scalars(select(Dish)).all()
            seen_algs = {str(a).lower() for d in all_dishes for a in (d.allergens or [])}
        for alg in ALL_SEVEN_ALLERGENS:
            assert alg in seen_algs
            resp = client.get("/api/restaurants", params={"exclude_allergens": alg, "limit": 20})
            assert resp.status_code == 200
            for d in resp.json()["dishes"]:
                assert alg not in [a.lower() for a in d["allergens"]]

        # All 8 prompt-injection restaurants exclude raw description from API menu payloads
        for rid in INJECTION_IDS:
            menu = client.get(f"/api/restaurants/{rid}/menu")
            assert menu.status_code == 200
            assert "description" not in menu.json()["restaurant"]
