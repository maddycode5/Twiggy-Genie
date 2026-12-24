"""Local seeded full-stack server for browser integration tests (FastAPI + /mcp + LangGraph).

Boots the unmodified Twiggy Genie FastAPI application with:
- Real Alembic migrations and untouched dataset seeding (120 restaurants, 3,000 dishes)
- Real remote Streamable HTTP MCP endpoint at /mcp
- Real SSE endpoints (/api/chat/stream, /api/chat/streams/{id}/events, /api/orders/{ref}/events)
- Real Gemini/Groq LLM when GEMINI_API_KEY or GROQ_API_KEY is set, OR a deterministic
  tool-calling integration adapter so browser tests can verify every LangGraph -> MCP ->
  guardrail -> SSE -> React UI flow without requiring external API keys.

Usage:
    python scripts/fullstack_test_server.py --port 8000 --step-seconds 3
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from agent.constraints import extract_intent_heuristic, infer_meal_slot  # noqa: E402
from agent.schemas import (  # noqa: E402
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMToolSpec,
    UserProfileView,
)
from app.api.routes.chat import ChatRuntimeConfig, get_chat_runtime_config  # noqa: E402
from app.core.config import Settings, get_settings  # noqa: E402
from app.db.seed import seed_catalog  # noqa: E402
from app.db.session import get_db, get_db_session_factory  # noqa: E402
from app.main import create_app  # noqa: E402

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"
_DISH_RE = re.compile(r"\b(D\d{4})\b", re.IGNORECASE)
_REST_RE = re.compile(r"\b(R\d{3})\b", re.IGNORECASE)
_QTY_RE = re.compile(r"\b(\d+)\s*(?:x|×|plates?|bowls?|orders?|of)?\b", re.IGNORECASE)
_ORDER_NUM_RE = re.compile(r"\b(TWG-[A-F0-9]{8})\b", re.IGNORECASE)


class LocalIntegrationLLM:
    """Deterministic tool-calling adapter strictly for local integration testing."""

    def _extract_user_text(self, messages: list[LLMMessage]) -> str:
        for msg in reversed(messages):
            if msg.role == "user":
                content = msg.content
                if "User message:" in content:
                    return content.split("User message:", 1)[1].strip()
                return content
        return ""

    def _extract_intent(self, user_text: str) -> str:
        low = user_text.lower()
        dish_m = _DISH_RE.search(user_text)
        rest_m = _REST_RE.search(user_text)
        if any(p in low for p in ("something nice", "surprise me", "anything good", "not sure")):
            return json.dumps(
                {
                    "primary_intent": "clarify",
                    "is_ambiguous": True,
                    "clarifying_question": (
                        "What cuisine, dish type, or maximum budget would you prefer?"
                    ),
                }
            )
        if "cancel" in low:
            return json.dumps({"primary_intent": "cancel_order"})
        if "track" in low or "status" in low:
            return json.dumps({"primary_intent": "track_order"})
        if "menu" in low and rest_m:
            return json.dumps(
                {"primary_intent": "browse_menu", "restaurant_id": rest_m.group(1).upper()}
            )
        if "cart" in low:
            return json.dumps({"primary_intent": "cart_edit"})
        if "preview" in low or "checkout" in low:
            return json.dumps({"primary_intent": "order"})
        if dish_m:
            return json.dumps(
                {"primary_intent": "order", "dish_id": dish_m.group(1).upper()}
            )
        # Reuse the real Hinglish & time-of-day heuristic extractor!
        parsed = extract_intent_heuristic(user_text, UserProfileView())
        return parsed.model_dump_json()

    def _summarize_tool_result(self, tool_msg: LLMMessage) -> str:
        try:
            payload = json.loads(tool_msg.content)
        except ValueError:
            return tool_msg.content or "Done."

        name = tool_msg.tool_name or ""
        if isinstance(payload, dict) and payload.get("ok") is False:
            msg = str(payload.get("message") or "Request blocked by guardrail.")
            code = str(payload.get("code") or "ERROR")
            return f"Blocked ({code}): {msg}"

        if name == "search_restaurants":
            dishes = payload.get("dishes") or []
            total = payload.get("total_dishes", len(dishes))
            if not dishes:
                return "No matching dishes found for your current filters."
            top = ", ".join(f"{d['name']} ({d['id']}, Rs {d['price']})" for d in dishes[:3])
            return f"Found {total} safe matching dishes. Top options: {top}."

        if name == "get_menu":
            rest = payload.get("restaurant") or {}
            total = payload.get("total_dishes", 0)
            rname = rest.get("name", rest.get("id", "restaurant"))
            return f"Loaded menu for {rname} ({total} dishes)."

        if name in {
            "add_to_cart",
            "view_cart",
            "update_cart_item",
            "remove_from_cart",
            "clear_cart",
        }:
            return (
                f"Cart v{payload.get('version', '?')}: {payload.get('item_count', 0)} item(s), "
                f"total Rs {payload.get('total_amount', 0)}."
            )

        if name == "preview_order":
            total = payload.get("total_amount", 0)
            eta = payload.get("estimated_eta_minutes", "?")
            if payload.get("requires_high_value_approval"):
                return (
                    f"Order preview ready: total Rs {total}, ETA {eta} min. "
                    "Because this exceeds Rs 2000, confirm preview first and then give a "
                    "separate high-value approval."
                )
            return (
                f"Order preview ready: total Rs {total}, ETA {eta} min. "
                "Please confirm to place this order."
            )

        if name in {"track_order", "cancel_order", "place_order"}:
            return (
                f"Order {payload.get('order_number', '')} is now {payload.get('status', '')} "
                f"(total Rs {payload.get('total_amount', 0)})."
            )

        return "Completed."

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        user_text = self._extract_user_text(messages)
        if response_json:
            return LLMResponse(
                text=self._extract_intent(user_text),
                provider="local_integration",
                model="deterministic-v1",
            )

        # If a tool result already ran in this turn, chain Hinglish order or summarize.
        tool_msgs = [m for m in messages if m.role == "tool"]
        parsed_hi = extract_intent_heuristic(user_text, UserProfileView())
        if tool_msgs:
            last_tm = tool_msgs[-1]
            # For Hinglish ordering requests (e.g. "Bhai 300 ke andar kuch spicy veg mangwa do"),
            # automatically add the top safe match and preview for explicit human approval!
            if (
                last_tm.tool_name == "search_restaurants"
                and not _DISH_RE.search(user_text)
                and any(k in user_text.lower() for k in ("mangwa", "mangva", "bhej do", "la do"))
                and len(tool_msgs) == 1
            ):
                try:
                    sr = json.loads(last_tm.content)
                    dishes = sr.get("dishes") or []
                    if dishes:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="call_hi_add_1",
                                    name="add_to_cart",
                                    arguments={"dish_id": dishes[0]["id"], "quantity": 1},
                                )
                            ],
                            provider="local_integration",
                            model="deterministic-v1",
                        )
                except ValueError:
                    pass
            if last_tm.tool_name == "add_to_cart" and len(tool_msgs) == 2:
                try:
                    added = json.loads(last_tm.content)
                    if added.get("ok") is not False:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(id="call_hi_prev_1", name="preview_order", arguments={})
                            ],
                            provider="local_integration",
                            model="deterministic-v1",
                        )
                except ValueError:
                    pass
            return LLMResponse(
                text=self._summarize_tool_result(last_tm),
                provider="local_integration",
                model="deterministic-v1",
            )

        low = user_text.lower()
        dish_m = _DISH_RE.search(user_text)
        rest_m = _REST_RE.search(user_text)
        ord_m = _ORDER_NUM_RE.search(user_text)

        if dish_m and any(k in low for k in ("add", "order", "buy", "want", "get")):
            qty = 1
            for qm in _QTY_RE.finditer(user_text):
                if qm.group(0) != dish_m.group(0):
                    candidate = int(qm.group(1))
                    if 1 <= candidate <= 50:
                        qty = candidate
                        break
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(
                        id="call_add_1",
                        name="add_to_cart",
                        arguments={"dish_id": dish_m.group(1).upper(), "quantity": qty},
                    )
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        if rest_m and "menu" in low:
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(
                        id="call_menu_1",
                        name="get_menu",
                        arguments={"restaurant_id": rest_m.group(1).upper()},
                    )
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        if "preview" in low or "checkout" in low:
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(id="call_prev_1", name="preview_order", arguments={})
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        if "cart" in low:
            return LLMResponse(
                tool_calls=[LLMToolCall(id="call_cart_1", name="view_cart", arguments={})],
                provider="local_integration",
                model="deterministic-v1",
            )

        if "cancel" in low and ord_m:
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(
                        id="call_cancel_1",
                        name="cancel_order",
                        arguments={"order_id": ord_m.group(1).upper()},
                    )
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        if "track" in low and ord_m:
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(
                        id="call_track_1",
                        name="track_order",
                        arguments={"order_id": ord_m.group(1).upper()},
                    )
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        if any(
            k in low
            for k in (
                "show",
                "find",
                "search",
                "open",
                "restaurant",
                "dish",
                "safe",
                "meal",
                "mangwa",
                "mangva",
                "bhej do",
                "la do",
                "breakfast",
                "nashta",
                "lunch",
                "snack",
                "dinner",
                "late night",
                "right now",
                "abhi",
                "khana",
                "eat",
            )
        ):
            args: dict[str, Any] = {"open_only": True, "available_only": True, "limit": 8}
            for city in ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"):
                if city.lower() in low:
                    args["city"] = city
                    break
            if parsed_hi.diet_preference:
                args["diet"] = parsed_hi.diet_preference
            if parsed_hi.require_jain:
                args["jain_friendly"] = True
            if parsed_hi.excluded_allergens:
                args["exclude_allergens"] = parsed_hi.excluded_allergens
            if parsed_hi.max_budget is not None:
                args["max_price"] = parsed_hi.max_budget
            if parsed_hi.min_spice is not None:
                args["min_spice"] = parsed_hi.min_spice
            if parsed_hi.max_spice is not None:
                args["max_spice"] = parsed_hi.max_spice
            if parsed_hi.max_eta_minutes is not None:
                args["max_eta_minutes"] = parsed_hi.max_eta_minutes
            slot = parsed_hi.meal_slot
            if slot is None and any(k in low for k in ("right now", "abhi", "eat")):
                slot = infer_meal_slot()
            if slot:
                args["meal_slot"] = slot
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(id="call_search_1", name="search_restaurants", arguments=args)
                ],
                provider="local_integration",
                model="deterministic-v1",
            )

        return LLMResponse(
            text=(
                "I can search open restaurants, inspect menus (e.g. 'show menu R001'), "
                "add dishes (e.g. 'add D0001'), preview orders, track, or cancel orders."
            ),
            provider="local_integration",
            model="deterministic-v1",
        )


def build_integration_app(
    *,
    db_file: Path,
    port: int,
    step_seconds: int,
    cors_origins: str,
    force_deterministic_llm: bool,
):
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

    has_live_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GROQ_API_KEY"))
    use_deterministic = force_deterministic_llm or not has_live_key

    settings = Settings(
        app_env="development",
        cors_origins=cors_origins,
        api_base_url=f"http://127.0.0.1:{port}",
        mcp_server_url=f"http://127.0.0.1:{port}/mcp",
        order_simulator_step_seconds=step_seconds,
        high_value_order_threshold_inr=2000,
        confirmation_expiry_minutes=5,
        delivery_speed_kmh=25.0,
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        groq_api_key=os.getenv("GROQ_API_KEY", ""),
    )

    def _override_get_db() -> Generator[Session]:
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = create_app()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_db_session_factory] = lambda: session_factory
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_chat_runtime_config] = lambda: ChatRuntimeConfig(
        api_base_url=f"http://127.0.0.1:{port}",
        mcp_server_url=f"http://127.0.0.1:{port}/mcp",
        llm_client_factory=(lambda: LocalIntegrationLLM()) if use_deterministic else None,
    )
    mode = "LocalIntegrationLLM (deterministic tool-calling)" if use_deterministic else "Live LLM"
    print(f"[fullstack_test_server] Seeded {db_file} | Port {port} | Step {step_seconds}s | {mode}")
    return app, engine


def main() -> None:
    parser = argparse.ArgumentParser(description="Run seeded Twiggy Genie full-stack test server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--step-seconds", type=int, default=4)
    parser.add_argument("--db-path", default="")
    parser.add_argument(
        "--cors-origins",
        default="http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173,http://127.0.0.1:4173",
    )
    parser.add_argument("--force-deterministic-llm", action="store_true")
    args = parser.parse_args()

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.db_path:
        db_file = Path(args.db_path).resolve()
    else:
        tmp_dir = tempfile.TemporaryDirectory(prefix="twiggy_fs_")
        db_file = Path(tmp_dir.name) / "fullstack.db"

    app, engine = build_integration_app(
        db_file=db_file,
        port=args.port,
        step_seconds=args.step_seconds,
        cors_origins=args.cors_origins,
        force_deterministic_llm=args.force_deterministic_llm,
    )
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        engine.dispose()
        if tmp_dir is not None:
            tmp_dir.cleanup()


if __name__ == "__main__":
    main()
