"""End-to-end tests for the authenticated SSE streaming chat backend (Phase 13)."""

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

from agent.schemas import LLMMessage, LLMResponse, LLMToolCall, LLMToolSpec
from app.api.routes.chat import (
    ChatRuntimeConfig,
    StreamSessionRegistry,
    get_chat_runtime_config,
    get_stream_registry,
    sanitize_sse_payload,
)
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from app.models import Order

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
SECRET_GEMINI_KEY = "super-secret-gemini-key-xyz"
SECRET_GROQ_KEY = "super-secret-groq-key-xyz"


class ScriptedLLMClient:
    def __init__(self, responses: list[LLMResponse], *, delay_seconds: float = 0.0) -> None:
        self._responses = list(responses)
        self._delay = delay_seconds

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if not self._responses:
            return LLMResponse(text="Done.", provider="scripted", model="test")
        return self._responses.pop(0)


def _parse_sse(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        eid: int | None = None
        ename = "message"
        data_line = ""
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            if line.startswith("id:"):
                eid = int(line.split(":", 1)[1].strip())
            elif line.startswith("event:"):
                ename = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_line = line.split(":", 1)[1].strip()
        if data_line:
            events.append({"id": eid, "event": ename, "data": json.loads(data_line)})
    return events


@pytest.fixture
def chat_env(
    tmp_path: Path,
) -> Generator[tuple[FastAPI, sessionmaker[Session], Settings, StreamSessionRegistry]]:
    db_file = tmp_path / "chat_test.db"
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
        gemini_api_key=SECRET_GEMINI_KEY,
        groq_api_key=SECRET_GROQ_KEY,
        api_base_url="http://testserver",
        mcp_server_url="http://testserver/mcp",
    )
    registry = StreamSessionRegistry()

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
    test_app.dependency_overrides[get_stream_registry] = lambda: registry

    try:
        yield test_app, session_factory, settings, registry
    finally:
        test_app.dependency_overrides.clear()
        engine.dispose()


def _issue_token(test_app: FastAPI, **profile: object) -> str:
    with TestClient(test_app) as client:
        resp = client.post("/api/eval/token", json=profile)
        assert resp.status_code == 200
        return resp.json()["token"]


def test_secret_and_reasoning_redaction() -> None:
    cleaned = sanitize_sse_payload(
        {
            "summary": "Bearer tok_abc leaked with key sk_123",
            "authorization": "Bearer tok_abc",
            "reasoning": "private chain of thought",
            "thought": "internal",
            "nested": [{"api_key": "sk_123", "ok": True}],
        },
        secrets_to_redact=("tok_abc", "sk_123"),
    )
    assert cleaned == {
        "summary": "Bearer [REDACTED] leaked with key [REDACTED]",
        "nested": [{"ok": True}],
    }


def test_streaming_chat_to_mcp_ordering_flow_reconnect_and_isolation(
    chat_env: tuple[FastAPI, sessionmaker[Session], Settings, StreamSessionRegistry],
) -> None:
    test_app, session_factory, _settings, _registry = chat_env
    tok_a = _issue_token(test_app, diet="veg", allergens=["peanut"], city="Bengaluru", budget=5000)
    tok_b = _issue_token(test_app, diet="veg", allergens=[], city="Mumbai", budget=5000)

    llm_queue = [
        ScriptedLLMClient(
            [
                LLMResponse(
                    text=json.dumps({"primary_intent": "order", "dish_id": "D0001"}),
                ),
                LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="s1",
                            name="search_restaurants",
                            arguments={"city": "Bengaluru", "limit": 3},
                        )
                    ]
                ),
                LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="s2",
                            name="add_to_cart",
                            arguments={"dish_id": "D0001", "quantity": 1},
                        )
                    ]
                ),
                LLMResponse(
                    tool_calls=[LLMToolCall(id="s3", name="preview_order", arguments={})]
                ),
                LLMResponse(
                    text="Mysore Masala Dosa preview is ready for Rs 343. Please confirm."
                ),
            ]
        ),
        ScriptedLLMClient([]),  # Turn 2 "yes" is handled deterministically without LLM call!
        ScriptedLLMClient(
            [
                LLMResponse(text=json.dumps({"primary_intent": "order", "dish_id": "D0002"})),
                LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="e1",
                            name="add_to_cart",
                            arguments={"dish_id": "D0002", "quantity": 1},
                        )
                    ]
                ),
                LLMResponse(text="Chettinad Chicken is non-veg and cannot be added."),
            ]
        ),
    ]

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            test_app.dependency_overrides[get_chat_runtime_config] = lambda: ChatRuntimeConfig(
                api_base_url="http://testserver",
                mcp_server_url="http://testserver/mcp",
                llm_client_factory=lambda: llm_queue.pop(0),
                http_transport=transport,
            )

            async with (
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {tok_a}"},
                ) as ha,
                httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers={"Authorization": f"Bearer {tok_b}"},
                ) as hb,
                httpx.AsyncClient(transport=transport, base_url="http://testserver") as anon,
            ):
                # Unauthenticated rejected.
                unauth = await anon.post("/api/chat/stream", json={"message": "hi"})
                assert unauth.status_code == 401

                # Turn 1: full streaming search -> add -> preview -> confirmation_required.
                r1 = await ha.post(
                    "/api/chat/stream",
                    json={"message": "Order Mysore Masala Dosa"},
                )
                assert r1.status_code == 200
                assert r1.headers["content-type"].startswith("text/event-stream")
                assert r1.headers["x-accel-buffering"] == "no"
                stream_id = r1.headers["x-stream-id"]
                conv_id = r1.headers["x-conversation-id"]

                # Zero secrets / tokens leaked anywhere in SSE stream.
                assert tok_a not in r1.text
                assert SECRET_GEMINI_KEY not in r1.text
                assert SECRET_GROQ_KEY not in r1.text

                events1 = _parse_sse(r1.text)
                names1 = [e["event"] for e in events1]
                for expected in (
                    "meta",
                    "tool_start",
                    "tool_result",
                    "cart_updated",
                    "order_preview",
                    "confirmation_required",
                    "assistant_text",
                    "done",
                ):
                    assert expected in names1, f"Missing event {expected} in {names1}"
                # Issue 7: Ordering preview turns suppress unrelated search recommendation cards.
                assert "recommendations" not in names1
                done1 = next(e for e in events1 if e["event"] == "done")
                assert done1["data"]["display_mode"] == "PREVIEW_ORDER"

                # Cross-user stream reconnect & cancel & conversation access denied.
                assert (await hb.get(f"/api/chat/streams/{stream_id}/events")).status_code == 403
                assert (await hb.post(f"/api/chat/streams/{stream_id}/cancel")).status_code == 403
                assert (
                    await hb.post(
                        "/api/chat/stream",
                        json={"message": "hijack", "conversation_id": conv_id},
                    )
                ).status_code == 403

                # Reconnection using Last-Event-ID replays strictly later events.
                replay = await ha.get(
                    f"/api/chat/streams/{stream_id}/events",
                    headers={"Last-Event-ID": "3"},
                )
                assert replay.status_code == 200
                replayed = _parse_sse(replay.text)
                assert replayed and all(e["id"] > 3 for e in replayed)
                assert replayed[-1]["event"] == "done"

                # Turn 2: confirm via chat -> real MCP place_order -> order_status event!
                r2 = await ha.post(
                    "/api/chat/stream",
                    json={"message": "yes", "conversation_id": conv_id},
                )
                assert r2.status_code == 200
                events2 = _parse_sse(r2.text)
                names2 = [e["event"] for e in events2]
                assert "order_status" in names2
                assert "done" in names2
                order_ev = next(e for e in events2 if e["event"] == "order_status")
                assert order_ev["data"]["order"]["status"] == "PLACED"

                # Turn 3: unsafe dish emits structured error event cleanly.
                r3 = await ha.post(
                    "/api/chat/stream",
                    json={"message": "Add Chettinad Chicken", "conversation_id": conv_id},
                )
                assert r3.status_code == 200
                events3 = _parse_sse(r3.text)
                err_ev = next(e for e in events3 if e["event"] == "error")
                assert err_ev["data"]["code"] == "DIET_VIOLATION"

                # Persisted conversation history has 3 user + 3 assistant = 6 messages.
                detail = (await ha.get(f"/api/conversations/{conv_id}")).json()
                assert len(detail["messages"]) == 6

    asyncio.run(_run())

    with session_factory() as db:
        assert len(db.scalars(select(Order)).all()) == 1


def test_chat_stream_cancellation(
    chat_env: tuple[FastAPI, sessionmaker[Session], Settings, StreamSessionRegistry],
) -> None:
    test_app, _sf, _settings, registry = chat_env
    tok = _issue_token(test_app, diet="veg", allergens=[], city="Bengaluru", budget=5000)

    async def _run() -> None:
        async with test_app.router.lifespan_context(test_app):
            transport = httpx.ASGITransport(app=test_app)
            test_app.dependency_overrides[get_chat_runtime_config] = lambda: ChatRuntimeConfig(
                api_base_url="http://testserver",
                mcp_server_url="http://testserver/mcp",
                llm_client_factory=lambda: ScriptedLLMClient([], delay_seconds=5.0),
                http_transport=transport,
            )

            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {tok}"},
            ) as hc:
                stream_id = "strm_cancel_test_01"

                async def _consume() -> httpx.Response:
                    return await hc.post(
                        "/api/chat/stream",
                        json={"message": "Slow request", "stream_id": stream_id},
                    )

                stream_task = asyncio.create_task(_consume())
                for _ in range(30):
                    await asyncio.sleep(0.05)
                    if stream_id in registry._sessions:
                        break

                cancel_resp = await hc.post(f"/api/chat/streams/{stream_id}/cancel")
                assert cancel_resp.status_code == 200
                assert cancel_resp.json()["cancelled"] is True

                stream_resp = await stream_task
                assert stream_resp.status_code == 200
                ev_names = [e["event"] for e in _parse_sse(stream_resp.text)]
                assert "cancelled" in ev_names

    asyncio.run(_run())
