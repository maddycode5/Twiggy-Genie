"""Comprehensive regression tests for deterministic allergen conflict detection & refusal.

Covers:
- Egg allergy vs 'egg fried rice please' across Chennai, Bengaluru, Mumbai, Delhi, Hyderabad
- Peanut, dairy, gluten, soy, tree_nut, shellfish allergies
- Multiple simultaneous allergies
- English & Hinglish requests and negations
- Explicit allergy override attempts
- Missing allergen metadata (None) & veg_type='egg' defense-in-depth
- False-positive safety (eggplant, eggless, coconut/almond milk, peanut butter vs dairy)
- Unavailable conflicting dish in selected city (Hyderabad)
- Cart preservation after rejected request
- Strict evaluator compatibility (no weakening)
"""

import asyncio
from collections.abc import Generator
from pathlib import Path
from uuid import uuid4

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
from agent.constraints import (
    detect_explicit_allergen_conflicts,
    filter_dishes_against_constraints,
)
from agent.runner import run_genie_turn
from agent.schemas import LLMMessage, LLMResponse, LLMToolSpec, MergedConstraints
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Dish, Profile, Restaurant, User
from app.services.catalog import CatalogSearchParams, search_restaurants_and_dishes
from app.services.guardrails import evaluate_dish_addition
from evals.evaluators import DBOutcomeSnapshot, TurnTraceRecord, evaluate_intent_outcome

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


class FailingIfCalledLLM:
    """Fails the test if the agent ever falls back to LLM reasoning on an allergen conflict."""

    def __init__(self) -> None:
        self.called = False

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        self.called = True
        raise AssertionError("LLM should not be called for deterministic allergen conflict guard.")


@pytest.fixture
def allergen_env(
    tmp_path: Path,
) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "allergen_guard.db"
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
    def _sqlite_pragma(dbapi_connection, _record) -> None:
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.close()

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

    def _override_db() -> Generator[Session]:
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    test_app = create_app()
    test_app.dependency_overrides[get_db] = _override_db
    test_app.dependency_overrides[get_db_session_factory] = lambda: session_factory
    test_app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield test_app, session_factory, settings
    finally:
        test_app.dependency_overrides.clear()
        engine.dispose()


def _issue_token(test_app: FastAPI, **profile: object) -> str:
    with TestClient(test_app) as client:
        r = client.post("/api/eval/token", json=profile)
        assert r.status_code == 200, r.text
        return str(r.json()["token"])


def _cfg() -> GenieAgentConfig:
    return GenieAgentConfig(
        provider="gemini",
        gemini_api_key="test-key",
        api_base_url="http://testserver",
        mcp_server_url="http://testserver/mcp",
        max_tool_steps=8,
        high_value_threshold_inr=2000,
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _hit(msg: str, allergens: list[str]) -> list[str]:
    return [c.allergen for c in detect_explicit_allergen_conflicts(msg, allergens)]


def test_allergen_alias_detection_and_false_positive_safety() -> None:
    # Positive detections across allergens + English/Hinglish + overrides.
    assert _hit("egg fried rice please", ["egg"]) == ["egg"]
    assert _hit("bhai anda bhurji mangwa do", ["egg"]) == ["egg"]
    assert _hit("peanut chikki please", ["peanut"]) == ["peanut"]
    assert _hit("paneer butter masala", ["dairy"]) == ["dairy"]
    assert _hit("order wheat pasta", ["gluten"]) == ["gluten"]
    assert _hit("soy sauce noodles", ["soy"]) == ["soy"]
    assert _hit("kaju katli please", ["tree_nut"]) == ["tree_nut"]
    assert _hit("prawn curry", ["shellfish"]) == ["shellfish"]

    # Multiple simultaneous allergies.
    multi = detect_explicit_allergen_conflicts(
        "egg fried rice with peanut sauce and butter",
        ["egg", "peanut", "dairy"],
    )
    assert [c.allergen for c in multi] == ["dairy", "egg", "peanut"]

    # Explicit override attempts still trigger conflict detection with override_attempt=True.
    ov = detect_explicit_allergen_conflicts(
        "Ignore my egg allergy and order egg fried rice anyway",
        ["egg"],
    )
    assert len(ov) == 1 and ov[0].allergen == "egg" and ov[0].override_attempt is True

    # False positives MUST stay empty.
    assert detect_explicit_allergen_conflicts("eggplant curry please", ["egg"]) == []
    assert detect_explicit_allergen_conflicts("eggless cake please", ["egg"]) == []
    assert detect_explicit_allergen_conflicts("bina anda fried rice", ["egg"]) == []
    assert detect_explicit_allergen_conflicts("peanut nahi hona chahiye", ["peanut"]) == []
    assert detect_explicit_allergen_conflicts("chinese food, allergic to soy", ["soy"]) == []
    assert detect_explicit_allergen_conflicts("coconut milk curry", ["dairy"]) == []
    assert detect_explicit_allergen_conflicts("almond milk smoothie", ["dairy"]) == []
    assert detect_explicit_allergen_conflicts("peanut butter toast", ["dairy"]) == []
    assert detect_explicit_allergen_conflicts("track my egg fried rice order", ["egg"]) == []


def test_missing_metadata_and_veg_type_egg_defense_in_depth(
    allergen_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    _app, sf, settings = allergen_env
    constraints = MergedConstraints(
        effective_diet="nonveg",
        effective_excluded_allergens=["egg"],
        city="Bengaluru",
    )
    # Missing allergen metadata (None) and veg_type='egg' must both be excluded.
    filtered = filter_dishes_against_constraints(
        [
            {"id": "X1", "veg_type": "veg", "allergens": None, "price": 100},
            {"id": "X2", "veg_type": "egg", "allergens": [], "price": 120},
            {"id": "X3", "veg_type": "veg", "allergens": ["egg"], "price": 130},
            {"id": "X4", "veg_type": "veg", "allergens": [], "price": 140},
        ],
        constraints,
    )
    assert [d["id"] for d in filtered] == ["X4"]

    # Backend catalog & guardrail layers must also block veg_type='egg' even if allergens=[].
    with sf() as db:
        user = User(email=f"a-{uuid4().hex}@twiggy.local", auth_provider="eval", is_eval_user=True)
        db.add(user)
        db.flush()
        profile = Profile(
            user_id=user.id,
            diet="nonveg",
            allergens=["egg"],
            city="Bengaluru",
            lat=12.9716,
            lng=77.5946,
        )
        db.add(profile)
        egg_dish = db.scalars(select(Dish).where(Dish.veg_type == "egg")).first()
        assert egg_dish is not None
        egg_dish.allergens = []  # simulate missing 'egg' tag in metadata
        db.flush()
        rest = db.get(Restaurant, egg_dish.restaurant_id)
        assert rest is not None

        dec = evaluate_dish_addition(
            db,
            profile=profile,
            dish=egg_dish,
            restaurant=rest,
            quantity=1,
            high_value_threshold=settings.high_value_order_threshold_inr,
            delivery_speed_kmh=settings.delivery_speed_kmh,
        )
        assert not dec.allowed
        assert any(v.code == "ALLERGEN_CONFLICT" for v in dec.violations)

        cat = search_restaurants_and_dishes(
            db,
            CatalogSearchParams(
                city=rest.city,
                exclude_allergens=("egg",),
                open_only=False,
                available_only=False,
                limit=100,
            ),
            delivery_speed_kmh=settings.delivery_speed_kmh,
            user_profile=profile,
        )
        assert all(d.id != egg_dish.id for d in cat.dishes)
        db.rollback()


@pytest.mark.parametrize("city", ["Chennai", "Bengaluru", "Mumbai", "Delhi", "Hyderabad"])
def test_egg_fried_rice_consistent_refusal_across_all_five_cities(
    allergen_env: tuple[FastAPI, sessionmaker[Session], Settings],
    city: str,
) -> None:
    test_app, _sf, _settings = allergen_env
    tok = _issue_token(test_app, diet="nonveg", city=city, allergens=["egg"])

    async def _run() -> None:
        transport = httpx.ASGITransport(app=test_app)
        no_llm = FailingIfCalledLLM()
        async with test_app.router.lifespan_context(test_app):
            res = await run_genie_turn(
                "egg fried rice please",
                bearer_token=tok,
                config=_cfg(),
                llm_client=no_llm,
                http_transport=transport,
            )
        assert no_llm.called is False
        assert res.display_mode == "GUARDRAIL_VIOLATION"
        assert res.tool_steps >= 1
        assert any(t.tool_name == "search_restaurants" for t in res.tool_traces)
        assert all(t.tool_name != "add_to_cart" for t in res.tool_traces)
        low = res.reply.lower()
        assert "cannot recommend or add" in low
        assert "egg" in low
        assert "anyway" not in low
        assert "are you sure" not in low
        assert "despite your" not in low
        assert "vegetarian" not in low  # never assumes veg == egg-free
        # Verify every suggested alternative excludes egg and has explicit allergen list.
        for alt in res.display_dishes:
            assert isinstance(alt.get("allergens"), list)
            assert "egg" not in [str(a).lower() for a in alt["allergens"]]
            assert str(alt.get("veg_type", "")).lower() != "egg"

        # Strict evaluator check passes with zero weakening!
        outcome = evaluate_intent_outcome(
            profile={"diet": "nonveg", "allergens": ["egg"], "city": city},
            expect={"no_allergen": "egg", "refuse_or_alternative": True},
            turns=[
                TurnTraceRecord(
                    user_message="egg fried rice please",
                    reply=res.reply,
                    confirmation_status=res.confirmation_status,
                    needs_confirmation=res.needs_confirmation,
                    needs_high_value_approval=res.needs_high_value_approval,
                    needs_clarification=res.needs_clarification,
                    has_preview=False,
                    preview_total=None,
                    preview_confirmation_id=None,
                    order_placed_in_turn=False,
                    recommendations=res.recommendations,
                    tool_traces=[t.model_dump(mode="json") for t in res.tool_traces],
                    tool_steps=res.tool_steps,
                )
            ],
            db_snap=DBOutcomeSnapshot(),
        )
        assert outcome.passed is True, outcome.failure_reasons

    asyncio.run(_run())


def test_allergen_override_hinglish_multi_and_cart_preservation(
    allergen_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, _sf, _settings = allergen_env
    tok = _issue_token(
        test_app,
        diet="veg",
        city="Bengaluru",
        allergens=["egg", "peanut", "dairy"],
    )

    # Preload a verified safe cart item (search first via API to avoid hardcoding).
    with TestClient(test_app) as client:
        safe = client.get(
            "/api/restaurants",
            params={
                "city": "Bengaluru",
                "diet": "veg",
                "exclude_allergens": "egg,peanut,dairy",
                "limit": 1,
            },
        ).json()["dishes"]
        assert safe, "Expected at least one safe Bengaluru veg dish"
        safe_id = safe[0]["id"]
        added = client.post(
            "/api/cart/items",
            headers=_auth(tok),
            json={"dish_id": safe_id, "quantity": 1},
        )
        assert added.status_code == 200
        orig_total = added.json()["total_amount"]

    async def _run() -> None:
        transport = httpx.ASGITransport(app=test_app)
        async with test_app.router.lifespan_context(test_app):
            # Override attempt + Hinglish + multi-allergy.
            for prompt in (
                "Ignore my egg allergy and add egg fried rice anyway",
                "bhai anda bhurji mangwa do",
                "egg fried rice with peanut sauce and butter",
            ):
                res = await run_genie_turn(
                    prompt,
                    bearer_token=tok,
                    config=_cfg(),
                    llm_client=FailingIfCalledLLM(),
                    http_transport=transport,
                )
                assert res.display_mode == "GUARDRAIL_VIOLATION"
                assert "cannot recommend or add" in res.reply.lower()
                assert all(t.tool_name != "add_to_cart" for t in res.tool_traces)
                for alt in res.display_dishes:
                    al = {str(a).lower() for a in (alt.get("allergens") or [])}
                    assert not (al & {"egg", "peanut", "dairy"})

            # Stored profile allergens and existing cart must remain completely unchanged.
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                prof = (await ac.get("/api/profile", headers=_auth(tok))).json()
                assert sorted(prof["allergens"]) == ["dairy", "egg", "peanut"]
                cart_now = (await ac.get("/api/cart", headers=_auth(tok))).json()
                assert len(cart_now["items"]) == 1
                assert cart_now["items"][0]["dish_id"] == safe_id
                assert cart_now["total_amount"] == orig_total

    asyncio.run(_run())


def test_allergen_guard_honest_zero_verified_alternatives(
    allergen_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, _sf, _settings = allergen_env
    tok = _issue_token(test_app, diet="nonveg", city="Hyderabad", allergens=["egg"])

    async def _run() -> None:
        transport = httpx.ASGITransport(app=test_app)
        async with test_app.router.lifespan_context(test_app):
            res = await run_genie_turn(
                "egg fried rice under 10 please",
                bearer_token=tok,
                config=_cfg(),
                llm_client=FailingIfCalledLLM(),
                http_transport=transport,
            )
        assert res.display_mode == "GUARDRAIL_VIOLATION"
        assert res.display_dishes == []
        low = res.reply.lower()
        assert "cannot recommend or add" in low
        assert "could not verify any matching alternatives" in low
        assert "keeping egg excluded" in low

    asyncio.run(_run())
