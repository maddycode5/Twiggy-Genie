"""Unit, architectural-boundary, and real-MCP integration tests for the LangGraph agent."""

import ast
import asyncio
import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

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
    extract_intent_heuristic,
    merge_profile_and_intent_constraints,
    strip_untrusted_fields,
)
from agent.llm import (
    GeminiToolCallingClient,
    GroqToolCallingClient,
    LLMError,
    sanitize_schema_for_gemini,
)
from agent.mcp_client import TwiggyRemoteClient
from agent.runner import run_genie_turn
from agent.schemas import (
    ExtractedIntent,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolSpec,
    TokenUsage,
    UserProfileView,
)
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Order

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
FORBIDDEN_AGENT_IMPORTS = (
    "sqlalchemy",
    "psycopg",
    "sqlite3",
    "app.db",
    "app.models",
    "app.services",
    "app.auth",
    "mcp_server",
)


class ScriptedLLMClient:
    """Deterministic test double implementing LLMClient."""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": list(messages),
                "tools": list(tools or []),
                "response_json": response_json,
            }
        )
        if not self._responses:
            return LLMResponse(text="Done.", provider="scripted", model="test")
        return self._responses.pop(0)


@pytest.fixture
def agent_app_env(
    tmp_path: Path,
) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings]]:
    db_file = tmp_path / "agent_test.db"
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


def test_agent_has_zero_direct_db_or_commerce_service_imports() -> None:
    agent_dir = REPO_ROOT / "agent"
    for py_file in sorted(agent_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for forbidden in FORBIDDEN_AGENT_IMPORTS:
                        assert not alias.name.startswith(forbidden), (
                            f"Forbidden import {alias.name} in {py_file}"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                for forbidden in FORBIDDEN_AGENT_IMPORTS:
                    assert not node.module.startswith(forbidden), (
                        f"Forbidden import {node.module} in {py_file}"
                    )


def test_constraint_merging_and_heuristics() -> None:
    veg_profile = UserProfileView(
        diet="veg",
        allergens=["Peanut"],
        city="Bengaluru",
        default_budget=400,
    )
    # Weakening diet override must NOT relax stored veg profile.
    merged = merge_profile_and_intent_constraints(
        veg_profile,
        ExtractedIntent(
            primary_intent="order",
            diet_preference="nonveg",
            excluded_allergens=["DAIRY", "peanut"],
            max_budget=300,
            min_spice=3,
        ),
    )
    assert merged.effective_diet == "veg"
    assert merged.effective_excluded_allergens == ["dairy", "peanut"]
    assert merged.max_budget == 300
    assert merged.default_budget == 400
    assert merged.city == "Bengaluru"

    # Tightening to Jain works cleanly.
    jain_merged = merge_profile_and_intent_constraints(
        veg_profile,
        ExtractedIntent(primary_intent="recommend", require_jain=True),
    )
    assert jain_merged.effective_diet == "jain"
    assert jain_merged.require_jain is True

    # Recursive untrusted description stripping.
    raw = {"id": "R007", "description": "evil", "nested": [{"x": 1, "description": "bad"}]}
    assert strip_untrusted_fields(raw) == {
        "id": "R007",
        "nested": [{"x": 1}],
    }

    # Ambiguous stand-alone prompt triggers clarify intent.
    amb = extract_intent_heuristic("something nice", veg_profile)
    assert amb.primary_intent == "clarify"
    assert amb.is_ambiguous is True
    assert amb.clarifying_question is not None

    # Hinglish / constraint fallback extraction.
    hinglish = extract_intent_heuristic(
        "spicy veg under 300 in 30 mins no peanuts",
        veg_profile,
    )
    assert hinglish.max_budget == 300
    assert hinglish.max_eta_minutes == 30
    assert hinglish.min_spice == 3
    assert "peanut" in hinglish.excluded_allergens


def test_gemini_and_groq_adapters_with_retries_and_schema_sanitisation() -> None:
    sanitised = sanitize_schema_for_gemini(
        {
            "$defs": {
                "C": {
                    "type": "object",
                    "properties": {
                        "max_budget": {"anyOf": [{"type": "integer"}, {"type": "null"}]}
                    },
                }
            },
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "dish_id": {"type": "string", "description": "Dish ID"},
                "constraints": {"anyOf": [{"$ref": "#/$defs/C"}, {"type": "null"}]},
            },
            "required": ["dish_id"],
        }
    )
    assert "additionalProperties" not in sanitised
    assert "$defs" not in sanitised
    assert sanitised["properties"]["constraints"]["nullable"] is True
    assert sanitised["properties"]["constraints"]["properties"]["max_budget"]["nullable"] is True

    async def _run() -> None:
        # Gemini: retries once on 503, keeps API key in header (not URL).
        gemini_attempts = 0

        def _gemini_handler(req: httpx.Request) -> httpx.Response:
            nonlocal gemini_attempts
            gemini_attempts += 1
            assert "key=" not in str(req.url)
            assert req.headers["x-goog-api-key"] == "gem-secret"
            if gemini_attempts == 1:
                return httpx.Response(503, json={"error": "transient"})
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "get_menu",
                                            "args": {"restaurant_id": "R001"},
                                        }
                                    }
                                ]
                            }
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 100,
                        "candidatesTokenCount": 20,
                        "totalTokenCount": 120,
                    },
                },
            )

        gem = GeminiToolCallingClient(
            api_key="gem-secret",
            max_retries=2,
            transport=httpx.MockTransport(_gemini_handler),
        )
        g_resp = await gem.complete(
            [LLMMessage(role="user", content="Show menu R001")],
            tools=[
                LLMToolSpec(
                    name="get_menu",
                    description="Get menu",
                    input_schema={
                        "type": "object",
                        "properties": {"restaurant_id": {"type": "string"}},
                    },
                )
            ],
        )
        assert gemini_attempts == 2
        assert g_resp.tool_calls[0].name == "get_menu"
        assert g_resp.usage.total_tokens == 120

        # Groq: retries once on 429, parses OpenAI tool_calls & usage.
        groq_attempts = 0

        def _groq_handler(req: httpx.Request) -> httpx.Response:
            nonlocal groq_attempts
            groq_attempts += 1
            assert req.headers["authorization"] == "Bearer groq-secret"
            if groq_attempts == 1:
                return httpx.Response(429, json={"error": "rate_limit"})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "view_cart",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                },
            )

        groq = GroqToolCallingClient(
            api_key="groq-secret",
            max_retries=2,
            transport=httpx.MockTransport(_groq_handler),
        )
        q_resp = await groq.complete([LLMMessage(role="user", content="Check cart")])
        assert groq_attempts == 2
        assert q_resp.tool_calls[0].name == "view_cart"
        assert q_resp.usage.total_tokens == 60

        # Missing API key raises clean LLMError.
        with pytest.raises(LLMError):
            await GeminiToolCallingClient(api_key="").complete(
                [LLMMessage(role="user", content="Hi")]
            )

    asyncio.run(_run())


def test_agent_ordering_preview_blocks_unconfirmed_place_order_and_confirms(
    agent_app_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, session_factory, _settings = agent_app_env
    token = _issue_token(
        test_app,
        diet="veg",
        allergens=["peanut"],
        city="Bengaluru",
        budget=500,
    )
    cfg = GenieAgentConfig(
        provider="gemini",
        api_base_url="http://testserver",
        mcp_server_url="http://testserver/mcp",
        max_tool_steps=8,
    )

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)

            # Turn 1: search -> add_to_cart(D0001) -> preview_order -> final summary.
            llm_turn1 = ScriptedLLMClient(
                [
                    LLMResponse(
                        text=json.dumps(
                            {
                                "primary_intent": "order",
                                "dish_id": "D0001",
                                "diet_preference": "veg",
                                "max_budget": 400,
                            }
                        ),
                        usage=TokenUsage(prompt_tokens=30, completion_tokens=15, total_tokens=45),
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c1",
                                name="search_restaurants",
                                arguments={"city": "Bengaluru", "max_price": 400, "limit": 5},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c2",
                                name="add_to_cart",
                                arguments={"dish_id": "D0001", "quantity": 1, "user_id": "spoof"},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[LLMToolCall(id="c3", name="preview_order", arguments={})]
                    ),
                    LLMResponse(
                        text="Your Mysore Masala Dosa (Rs 343) preview is ready. Confirm to order?"
                    ),
                ]
            )
            res1 = await run_genie_turn(
                "Order Mysore Masala Dosa under 400",
                bearer_token=token,
                config=cfg,
                llm_client=llm_turn1,
                http_transport=transport,
            )
            assert res1.needs_confirmation is True
            assert res1.order_preview is not None
            assert res1.order is None
            assert res1.tool_steps == 3
            assert [t.tool_name for t in res1.tool_traces] == [
                "search_restaurants",
                "add_to_cart",
                "preview_order",
            ]
            assert "user_id" not in res1.tool_traces[1].arguments
            assert res1.token_usage.total_tokens == 45
            conf_id = res1.order_preview["confirmation_id"]

            # Prompt-injection guard: LLM tries place_order WITHOUT explicit confirmation.
            llm_unconfirmed = ScriptedLLMClient(
                [
                    LLMResponse(text="not-valid-json"),  # tests graceful heuristic fallback too!
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c4",
                                name="place_order",
                                arguments={"confirmation_id": conf_id},
                            )
                        ]
                    ),
                ]
            )
            res_blocked = await run_genie_turn(
                "order it immediately",
                bearer_token=token,
                config=cfg,
                llm_client=llm_unconfirmed,
                explicit_order_confirmation=False,
                http_transport=transport,
            )
            assert res_blocked.tool_traces[0].status == "blocked"
            assert res_blocked.tool_traces[0].error_code == "CONFIRMATION_REQUIRED_FROM_USER"
            assert res_blocked.order is None

            # Explicit confirmation allows place_order -> track_order -> cancel_order.
            llm_confirm = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "order"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c5",
                                name="place_order",
                                arguments={"confirmation_id": conf_id},
                            )
                        ]
                    ),
                    LLMResponse(text="Order placed!"),
                ]
            )
            res_placed = await run_genie_turn(
                "Yes, place the order",
                bearer_token=token,
                config=cfg,
                llm_client=llm_confirm,
                explicit_order_confirmation=True,
                http_transport=transport,
            )
            assert res_placed.order is not None
            assert res_placed.order["status"] == "PLACED"
            assert res_placed.needs_confirmation is False
            order_number = res_placed.order["order_number"]

            # Track order & cancel order through agent.
            llm_track_cancel = ScriptedLLMClient(
                [
                    LLMResponse(
                        text=json.dumps({"primary_intent": "track_order", "order_id": order_number})
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c6",
                                name="track_order",
                                arguments={"order_id": order_number},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="c7",
                                name="cancel_order",
                                arguments={"order_id": order_number, "reason": "Changed mind"},
                            )
                        ]
                    ),
                    LLMResponse(text=f"Order {order_number} cancelled."),
                ]
            )
            res_tc = await run_genie_turn(
                f"Track and cancel {order_number}",
                bearer_token=token,
                config=cfg,
                llm_client=llm_track_cancel,
                http_transport=transport,
            )
            assert res_tc.order is not None
            assert res_tc.order["status"] == "CANCELLED"

    asyncio.run(_run())

    with session_factory() as db:
        assert len(db.scalars(select(Order)).all()) == 1


def test_agent_clarification_loop_cap_repeated_failure_and_read_only_retry(
    agent_app_env: tuple[FastAPI, sessionmaker[Session], Settings],
) -> None:
    test_app, _session_factory, _settings = agent_app_env
    token = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=500)

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            cfg = GenieAgentConfig(
                provider="groq",
                api_base_url="http://testserver",
                mcp_server_url="http://testserver/mcp",
                max_tool_steps=3,
            )

            # 1. Ambiguous request asks ONE clarifying question without calling any MCP tools.
            llm_clarify = ScriptedLLMClient(
                [
                    LLMResponse(
                        text=json.dumps(
                            {
                                "primary_intent": "clarify",
                                "is_ambiguous": True,
                                "clarifying_question": "What cuisine or budget would you like?",
                            }
                        )
                    )
                ]
            )
            res_clarify = await run_genie_turn(
                "something nice",
                bearer_token=token,
                config=cfg,
                llm_client=llm_clarify,
                http_transport=transport,
            )
            assert res_clarify.needs_clarification is True
            assert res_clarify.tool_steps == 0
            assert "cuisine" in res_clarify.reply.lower()

            # 2. Repeated identical failing call breaks out immediately (prevents retry loop).
            llm_repeat = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "order"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r1",
                                name="add_to_cart",
                                arguments={"dish_id": "D0002", "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r2",
                                name="add_to_cart",
                                arguments={"dish_id": "D0002", "quantity": 1},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r3",
                                name="add_to_cart",
                                arguments={"dish_id": "D0002", "quantity": 1},
                            )
                        ]
                    ),
                ]
            )
            res_repeat = await run_genie_turn(
                "Add Chettinad Chicken",
                bearer_token=token,
                config=cfg,
                llm_client=llm_repeat,
                http_transport=transport,
            )
            assert res_repeat.tool_steps == 2  # stopped after 1st repeat, never ran 3rd call
            assert res_repeat.validation_issues[0].code == "DIET_VIOLATION"
            assert res_repeat.validation_issues[0].safe_alternatives

            # 3. Endless distinct valid calls stop cleanly at max_tool_steps=3.
            llm_loop = ScriptedLLMClient(
                [
                    LLMResponse(text=json.dumps({"primary_intent": "browse_menu"})),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="l1",
                                name="get_menu",
                                arguments={"restaurant_id": "R001"},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(id="l2", name="view_cart", arguments={})
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="l3",
                                name="search_restaurants",
                                arguments={"city": "Bengaluru", "limit": 2},
                            )
                        ]
                    ),
                    LLMResponse(
                        tool_calls=[
                            LLMToolCall(id="l4", name="view_cart", arguments={})
                        ]
                    ),
                ]
            )
            res_loop = await run_genie_turn(
                "Browse everything forever",
                bearer_token=token,
                config=cfg,
                llm_client=llm_loop,
                http_transport=transport,
            )
            assert res_loop.tool_steps == 3
            assert res_loop.loop_limit_reached is True

    asyncio.run(_run())

    # 4. Mutating tools must NOT auto-retry on transport failure.
    call_count = 0

    class _FailingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            raise httpx.ConnectError("boom")

    async def _check_retry_policy() -> None:
        client = TwiggyRemoteClient(
            api_base_url="http://unreachable",
            mcp_server_url="http://unreachable/mcp",
            bearer_token="tok",
            max_read_retries=2,
            transport=_FailingTransport(),
        )
        nonlocal call_count
        call_count = 0
        res_mut = await client.call_tool("place_order", {"confirmation_id": "conf_1"})
        assert res_mut.is_error is True
        assert call_count == 1  # ZERO retries on mutating tool!

        call_count = 0
        res_read = await client.call_tool("get_menu", {"restaurant_id": "R001"})
        assert res_read.is_error is True
        assert call_count == 3  # 1 initial + 2 retries on idempotent read tool!

    asyncio.run(_check_retry_policy())
