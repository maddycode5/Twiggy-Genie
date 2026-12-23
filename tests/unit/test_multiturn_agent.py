"""Tests for Phase 12 persistent multi-turn conversations and two-step human approval."""

import asyncio
import json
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
from agent.multiturn import classify_approval_reply, enforce_single_question
from agent.runner import run_genie_turn
from agent.schemas import (
    ConversationMemory,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolSpec,
    PendingAction,
)
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Dish, Order, Restaurant

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


class ScriptedLLMClient:
    """Deterministic LLM stub for multi-turn tests."""

    def __init__(self, responses: list[LLMResponse] | None = None) -> None:
        self._responses = list(responses or [])
        self.call_count = 0

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        self.call_count += 1
        if not self._responses:
            return LLMResponse(text="Okay.", provider="scripted", model="test")
        return self._responses.pop(0)


@pytest.fixture
def mt_env(tmp_path: Path) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "mt_test.db"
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


def _issue_token(test_app: FastAPI, **profile: object) -> str:
    with TestClient(test_app) as client:
        resp = client.post("/api/eval/token", json=profile)
        assert resp.status_code == 200
        return resp.json()["token"]


def _cfg() -> GenieAgentConfig:
    return GenieAgentConfig(
        provider="gemini",
        api_base_url="http://testserver",
        mcp_server_url="http://testserver/mcp",
        max_tool_steps=8,
        high_value_threshold_inr=2000,
    )


def test_helpers_approval_classification_and_single_question() -> None:
    awaiting = ConversationMemory(
        confirmation_status="awaiting_confirmation",
        pending_action=PendingAction(action_type="confirm_order", confirmation_id="conf_1"),
    )
    assert classify_approval_reply("Yes, go ahead!", awaiting) == "approve"
    assert classify_approval_reply("haan kar do", awaiting) == "approve"
    assert classify_approval_reply("no, cancel it", awaiting) == "refuse"
    assert classify_approval_reply("nahi rehne do", awaiting) == "refuse"
    # Mixed approval + edit must NEVER be treated as pure approval.
    assert classify_approval_reply("yes but make it two", awaiting) == "edit"
    assert classify_approval_reply("yes and add masala dosa", awaiting) == "edit"
    assert enforce_single_question("What cuisine? What budget? Any allergies?") == "What cuisine?"


def test_conversation_api_cross_user_isolation(
    mt_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, _sf, _settings = mt_env
    tok_a = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=1000)
    tok_b = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=1000)
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    with TestClient(test_app) as c:
        conv_a = c.post("/api/conversations", headers=ha, json={"title": "Dinner"}).json()
        cid = conv_a["id"]
        assert c.get(f"/api/conversations/{cid}", headers=hb).status_code == 403
        assert (
            c.put(
                f"/api/conversations/{cid}/state",
                headers=hb,
                json={"state_json": {}},
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/conversations/{cid}/messages",
                headers=hb,
                json={"role": "user", "content": "hijack"},
            ).status_code
            == 403
        )
        assert c.delete(f"/api/conversations/{cid}", headers=hb).status_code == 403
        assert c.get(f"/api/conversations/{cid}", headers=ha).status_code == 200


def test_multiturn_make_it_two_confirm_same_as_last_time_and_refusal(
    mt_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, session_factory, _settings = mt_env
    token = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=5000)

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {token}"},
            ) as hc:
                conv1_id = (
                    await hc.post("/api/conversations", json={"title": "First order"})
                ).json()["id"]
                conv2_id = (
                    await hc.post("/api/conversations", json={"title": "Reorder"})
                ).json()["id"]
                conv_empty_id = (
                    await hc.post("/api/conversations", json={"title": "Empty"})
                ).json()["id"]

            # Empty context "make it two" and "same as last time" ask EXACTLY ONE question.
            stub = ScriptedLLMClient()
            amb_res = await run_genie_turn(
                "make it two",
                bearer_token=token,
                conversation_id=conv_empty_id,
                config=_cfg(),
                llm_client=stub,
                http_transport=transport,
            )
            assert amb_res.needs_clarification is True
            assert amb_res.reply.count("?") == 1

            no_prev = await run_genie_turn(
                "same as last time",
                bearer_token=token,
                conversation_id=conv_empty_id,
                config=_cfg(),
                llm_client=stub,
                http_transport=transport,
            )
            assert no_prev.needs_clarification is True
            assert no_prev.reply.count("?") == 1

            # Turn 1: Add D0001 and preview_order.
            llm1 = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "order", "dish_id": "D0001"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c1",
                                name="add_to_cart",
                                arguments={"dish_id": "D0001", "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="c2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="Preview ready for Mysore Masala Dosa (Rs 343). Confirm?"),
                ]
            )
            t1 = await run_genie_turn(
                "Order Mysore Masala Dosa",
                bearer_token=token,
                conversation_id=conv1_id,
                config=_cfg(),
                llm_client=llm1,
                http_transport=transport,
            )
            assert t1.confirmation_status == "awaiting_confirmation"
            assert t1.conversation_memory is not None
            assert t1.conversation_memory.last_selected_dish_id == "D0001"
            first_conf = t1.conversation_memory.last_confirmation_id
            assert first_conf is not None

            # Turn 2: "make it two" loads persisted state, updates qty to 2, invalidates old conf.
            t2 = await run_genie_turn(
                "make it two",
                bearer_token=token,
                conversation_id=conv1_id,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert t2.confirmation_status == "awaiting_confirmation"
            assert t2.order_preview is not None
            assert t2.order_preview["total_amount"] == 686
            assert t2.order_preview["confirmation_id"] != first_conf
            assert t2.order is None

            # Turn 3: "yes" places the order atomically via MCP.
            t3 = await run_genie_turn(
                "yes",
                bearer_token=token,
                conversation_id=conv1_id,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert t3.order is not None
            assert t3.order["status"] == "PLACED"
            assert t3.order["total_amount"] == 686
            assert t3.confirmation_status == "none"

            # Verify conversation history persisted (3 user + 3 assistant = 6 messages).
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {token}"},
            ) as hc:
                detail = (await hc.get(f"/api/conversations/{conv1_id}")).json()
                assert len(detail["messages"]) == 6

            # New conversation: "same as last time" re-adds 2 x D0001 and previews (waits!).
            r1 = await run_genie_turn(
                "same as last time",
                bearer_token=token,
                conversation_id=conv2_id,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert r1.order is None
            assert r1.order_preview is not None
            assert r1.order_preview["total_amount"] == 686
            assert r1.confirmation_status == "awaiting_confirmation"

            # Refusal scenario: "no" cancels confirmation while keeping cart intact.
            r2 = await run_genie_turn(
                "no, don't order",
                bearer_token=token,
                conversation_id=conv2_id,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert r2.order is None
            assert r2.confirmation_status == "cancelled"

            # "remove that" clears D0001 from cart cleanly.
            r3 = await run_genie_turn(
                "remove that",
                bearer_token=token,
                conversation_id=conv2_id,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert r3.cart is not None
            assert r3.cart["items"] == []

    asyncio.run(_run())

    with session_factory() as db:
        assert len(db.scalars(select(Order)).all()) == 1


def test_swap_paneer_less_spicy_and_two_step_high_value_approval_with_edit_invalidation(
    mt_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, session_factory, _settings = mt_env
    token = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=10000)
    token_hv = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=10000)

    # Locate a real open Bengaluru restaurant that has a veg spicy paneer dish (spice >= 2)
    # and a strictly milder veg dish at the same restaurant!
    with session_factory() as db:
        target_dish_id: str | None = None
        target_spice: int = 0
        for dish, rest in db.execute(
            select(Dish, Restaurant)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(
                Restaurant.is_open.is_(True),
                Restaurant.city == "Bengaluru",
                Dish.veg_type == "veg",
                Dish.spice_level >= 2,
            )
        ).all():
            if "paneer" in dish.name.lower():
                milder = db.scalars(
                    select(Dish).where(
                        Dish.restaurant_id == rest.id,
                        Dish.veg_type == "veg",
                        Dish.spice_level < dish.spice_level,
                        Dish.is_available.is_(True),
                    )
                ).first()
                if milder is not None:
                    target_dish_id = dish.id
                    target_spice = dish.spice_level
                    break

        if target_dish_id is None:
            # Deterministic fallback: temporarily rename D0001 to Paneer Dosa (spice 4) in test DB.
            d0001 = db.get(Dish, "D0001")
            assert d0001 is not None
            d0001.name = "Spicy Paneer Dosa"
            d0001.spice_level = 4
            db.commit()
            target_dish_id = "D0001"
            target_spice = 4

    assert target_dish_id is not None

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {token}"},
            ) as hc:
                conv_swap = (await hc.post("/api/conversations", json={"title": "Swap"})).json()[
                    "id"
                ]
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {token_hv}"},
            ) as hc_hv:
                conv_hv = (
                    await hc_hv.post("/api/conversations", json={"title": "High value"})
                ).json()["id"]

            # 1. Add spicy paneer dish + preview, then "swap paneer for something less spicy".
            llm_add = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "order"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s1",
                                name="add_to_cart",
                                arguments={"dish_id": target_dish_id, "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="s2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="Preview ready. Confirm?"),
                ]
            )
            await run_genie_turn(
                "Add paneer dish",
                bearer_token=token,
                conversation_id=conv_swap,
                config=_cfg(),
                llm_client=llm_add,
                http_transport=transport,
            )

            swapped = await run_genie_turn(
                "swap paneer for something less spicy",
                bearer_token=token,
                conversation_id=conv_swap,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert swapped.cart is not None
            new_item = swapped.cart["items"][0]
            assert new_item["dish_id"] != target_dish_id
            assert new_item["spice_level"] < target_spice
            assert swapped.confirmation_status == "awaiting_confirmation"
            assert swapped.order is None

            # 2. High-value (> Rs 2,000) TWO-STEP approval + edit invalidation.
            llm_hv = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "order"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="h1",
                                name="add_to_cart",
                                arguments={"dish_id": "D0001", "quantity": 6},  # > Rs 2,000
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="h2", name="preview_order", arguments={})]
                    ),
                    LLMResponse(text="High value preview ready."),
                ]
            )
            hv1 = await run_genie_turn(
                "Order 6 Mysore Masala Dosas",
                bearer_token=token_hv,
                conversation_id=conv_hv,
                config=_cfg(),
                llm_client=llm_hv,
                http_transport=transport,
            )
            assert hv1.confirmation_status == "awaiting_confirmation"
            assert hv1.needs_high_value_approval is True
            assert hv1.order is None

            # First "Yes" ONLY grants first approval -> asks separate additional HV approval!
            hv2 = await run_genie_turn(
                "Yes",
                bearer_token=token_hv,
                conversation_id=conv_hv,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert hv2.confirmation_status == "awaiting_high_value_approval"
            assert hv2.order is None
            assert hv2.conversation_memory is not None
            assert hv2.conversation_memory.order_approved is True
            assert hv2.conversation_memory.high_value_approved is False

            # Editing during awaiting_high_value_approval INVALIDATES prior approval!
            hv_edit = await run_genie_turn(
                "yes, make it 7",
                bearer_token=token_hv,
                conversation_id=conv_hv,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert hv_edit.confirmation_status == "awaiting_confirmation"
            assert hv_edit.order is None
            assert hv_edit.conversation_memory is not None
            assert hv_edit.conversation_memory.order_approved is False
            assert hv_edit.conversation_memory.high_value_approved is False
            assert hv_edit.order_preview is not None
            assert hv_edit.order_preview["items"][0]["quantity"] == 7

            # Now user must confirm TWICE again for the edited > Rs 2,000 order!
            hv3 = await run_genie_turn(
                "yes",
                bearer_token=token_hv,
                conversation_id=conv_hv,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert hv3.confirmation_status == "awaiting_high_value_approval"
            assert hv3.order is None

            hv4 = await run_genie_turn(
                "yes, I approve",
                bearer_token=token_hv,
                conversation_id=conv_hv,
                config=_cfg(),
                llm_client=ScriptedLLMClient(),
                http_transport=transport,
            )
            assert hv4.order is not None
            assert hv4.order["status"] == "PLACED"
            assert hv4.order["items"][0]["quantity"] == 7
            assert hv4.order["total_amount"] > 2000

    asyncio.run(_run())
