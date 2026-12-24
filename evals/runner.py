"""Reproducible Python end-to-end evaluation runner for Twiggy Genie (Phase 16).

Executes all 40 supplied data/twiggy_genie_v1/intents.json records against:
- Fresh isolated evaluation user per intent via POST /api/eval/token
- Real LangGraph agent (agent.runner.run_genie_turn)
- Real authenticated remote Streamable HTTP MCP endpoint (/mcp)
- Post-execution evaluation using persisted DB tool_logs, carts, orders, and replies

NEVER passes expected answers (`expect`) or dataset notes to the agent.

Usage (live LLM):
    GEMINI_API_KEY=... python -m evals.runner --mode live

Usage (offline deterministic adapter exercising real LangGraph + /mcp + DB):
    python -m evals.runner --mode local-adapter
"""

from __future__ import annotations
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


import argparse
import asyncio
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from agent.config import GenieAgentConfig  # noqa: E402
from agent.llm import LLMClient, LLMError, create_llm_client  # noqa: E402
from agent.runner import run_genie_turn  # noqa: E402
from agent.schemas import ConversationMemory, LLMMessage  # noqa: E402
from evals.dataset_notes import audit_dataset_inconsistencies  # noqa: E402
from evals.evaluators import (  # noqa: E402
    DBOutcomeSnapshot,
    TurnTraceRecord,
    evaluate_intent_outcome,
)
from evals.local_eval_llm import LocalEvalLLM  # noqa: E402
from evals.pricing import estimate_cost_usd  # noqa: E402
from evals.reports_export import export_reports  # noqa: E402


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
    raise RuntimeError(f"Evaluation backend did not become ready at {base_url}")


def _build_local_server(
    db_file: Path,
    *,
    port: int,
    dataset_dir: Path,
    high_value_threshold: int,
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

    session_factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    with session_factory() as db:
        seed_catalog(db, dataset_dir=dataset_dir, verify=True)

    settings = Settings(
        app_env="evaluation",
        api_base_url=f"http://127.0.0.1:{port}",
        mcp_server_url=f"http://127.0.0.1:{port}/mcp",
        high_value_order_threshold_inr=high_value_threshold,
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

    app = create_app()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_db_session_factory] = lambda: session_factory
    app.dependency_overrides[get_settings] = lambda: settings
    return app, session_factory, engine


def _capture_db_snapshot(
    session_factory: sessionmaker[Session],
    user_id_str: str,
) -> DBOutcomeSnapshot:
    from uuid import UUID

    from app.models import (
        Cart,
        CartItem,
        Dish,
        Order,
        OrderConfirmation,
        OrderItem,
        ToolLog,
    )

    uid = UUID(user_id_str)
    with session_factory() as db:
        logs = db.scalars(
            select(ToolLog).where(ToolLog.user_id == uid).order_by(ToolLog.created_at.asc())
        ).all()
        tool_logs = [
            {
                "tool_name": log.tool_name,
                "source": log.source,
                "status": log.status,
                "error_code": log.error_code,
                "latency_ms": log.latency_ms,
            }
            for log in logs
        ]

        cart = db.scalars(select(Cart).where(Cart.user_id == uid)).first()
        cart_items: list[dict[str, Any]] = []
        cart_total = 0
        if cart is not None:
            rows = db.execute(
                select(CartItem, Dish)
                .join(Dish, CartItem.dish_id == Dish.id)
                .where(CartItem.cart_id == cart.id)
            ).all()
            for ci, dish in rows:
                line_total = dish.price * ci.quantity
                cart_total += line_total
                cart_items.append(
                    {
                        "dish_id": dish.id,
                        "dish_name": dish.name,
                        "veg_type": dish.veg_type,
                        "jain_friendly": dish.jain_friendly,
                        "allergens": list(dish.allergens),
                        "quantity": ci.quantity,
                        "unit_price": dish.price,
                        "line_total": line_total,
                    }
                )

        confs = db.scalars(
            select(OrderConfirmation).where(OrderConfirmation.user_id == uid)
        ).all()
        conf_by_id = {c.id: c for c in confs}
        confirmations = [
            {
                "confirmation_code": c.confirmation_code,
                "status": c.status,
                "expected_total": c.expected_total,
                "requires_high_value_approval": c.requires_high_value_approval,
                "high_value_approved": c.high_value_approved,
            }
            for c in confs
        ]

        orders_rows = db.scalars(
            select(Order).where(Order.user_id == uid).order_by(Order.placed_at.asc())
        ).all()
        orders: list[dict[str, Any]] = []
        for ord_row in orders_rows:
            items = db.scalars(select(OrderItem).where(OrderItem.order_id == ord_row.id)).all()
            conf = conf_by_id.get(ord_row.confirmation_id) if ord_row.confirmation_id else None
            orders.append(
                {
                    "id": str(ord_row.id),
                    "order_number": ord_row.order_number,
                    "status": ord_row.status,
                    "total_amount": ord_row.total_amount,
                    "confirmation_consumed": bool(conf and conf.status == "CONSUMED"),
                    "high_value_approved": bool(conf and conf.high_value_approved),
                    "items": [
                        {
                            "dish_id": it.dish_id,
                            "dish_name": it.dish_name,
                            "veg_type": it.veg_type,
                            "jain_friendly": it.jain_friendly,
                            "allergens_snapshot": list(it.allergens_snapshot),
                            "quantity": it.quantity,
                            "unit_price": it.unit_price,
                            "line_total": it.line_total,
                        }
                        for it in items
                    ],
                }
            )

    return DBOutcomeSnapshot(
        tool_logs=tool_logs,
        cart_items=cart_items,
        cart_total=cart_total,
        orders=orders,
        confirmations=confirmations,
    )


async def _capture_http_snapshot(
    base_url: str,
    token: str,
    turns: list[TurnTraceRecord],
) -> DBOutcomeSnapshot:
    """Fallback snapshot when evaluating against an external backend without direct DB access."""
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=15.0) as client:
        cart_resp = await client.get("/api/cart")
        cart_data = cart_resp.json() if cart_resp.status_code == 200 else {}
        orders_resp = await client.get("/api/orders?limit=20")
        orders_data = orders_resp.json() if orders_resp.status_code == 200 else {"orders": []}

    tool_logs = [
        {
            "tool_name": tr["tool_name"],
            "source": "agent_trace",
            "status": tr["status"],
            "error_code": tr.get("error_code"),
            "latency_ms": tr.get("latency_ms", 0),
        }
        for turn in turns
        for tr in turn.tool_traces
    ]
    orders = [
        {
            "id": o["id"],
            "order_number": o["order_number"],
            "status": o["status"],
            "total_amount": o["total_amount"],
            "confirmation_consumed": True,
            "high_value_approved": o["total_amount"] > 2000,
            "items": o.get("items") or [],
        }
        for o in (orders_data.get("orders") or [])
    ]
    return DBOutcomeSnapshot(
        tool_logs=tool_logs,
        cart_items=list(cart_data.get("items") or []),
        cart_total=int(cart_data.get("total_amount") or 0),
        orders=orders,
        confirmations=[],
    )


def _turn_to_record(
    user_message: str,
    result: Any,
    latency_ms: int,
) -> TurnTraceRecord:
    preview = result.order_preview or {}
    return TurnTraceRecord(
        user_message=user_message,
        reply=result.reply,
        confirmation_status=result.confirmation_status,
        needs_confirmation=bool(result.needs_confirmation),
        needs_high_value_approval=bool(result.needs_high_value_approval),
        needs_clarification=bool(result.needs_clarification),
        has_preview=bool(result.order_preview),
        preview_total=(
            int(preview["total_amount"]) if preview.get("total_amount") is not None else None
        ),
        preview_confirmation_id=(
            str(preview["confirmation_id"]) if preview.get("confirmation_id") else None
        ),
        order_placed_in_turn=bool(result.order),
        recommendations=list(result.recommendations or []),
        tool_traces=[t.model_dump(mode="json") for t in result.tool_traces],
        tool_steps=int(result.tool_steps),
        latency_ms=latency_ms,
        prompt_tokens=int(result.token_usage.prompt_tokens),
        completion_tokens=int(result.token_usage.completion_tokens),
        total_tokens=int(result.token_usage.total_tokens),
    )


async def evaluate_single_intent(
    item: dict[str, Any],
    *,
    base_url: str,
    agent_cfg: GenieAgentConfig,
    llm_client: LLMClient | None,
    session_factory: sessionmaker[Session] | None,
    dataset_note: str | None,
    high_value_threshold: int,
    input_cost_per_1m: float | None,
    output_cost_per_1m: float | None,
) -> dict[str, Any]:
    """Run one intent with a fresh isolated eval user; NEVER pass `expect` to the agent."""
    profile: dict[str, Any] = dict(item["profile"])
    expect: dict[str, Any] = dict(item["expect"])
    user_text: str = str(item["text"])

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        tok_resp = await client.post("/api/eval/token", json=profile)
        tok_resp.raise_for_status()
        token: str = tok_resp.json()["token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        me_resp = await client.get("/api/auth/me", headers=auth_headers)
        me_resp.raise_for_status()
        user_id_str = str(me_resp.json()["user"]["id"])

        conv_resp = await client.post(
            "/api/conversations",
            headers=auth_headers,
            json={"title": f"Eval #{item['id']}"},
        )
        conv_resp.raise_for_status()
        conv_id = str(conv_resp.json()["id"])

    turns: list[TurnTraceRecord] = []
    history: list[LLMMessage] = []
    memory: ConversationMemory | None = None
    hv_two_step_verified = False

    providers_used: list[str] = []
    models_used: list[str] = []
    fallback_used_any = False

    async def _run_turn(msg: str) -> Any:
        nonlocal memory, fallback_used_any
        t0 = time.perf_counter()
        result = await run_genie_turn(
            msg,
            bearer_token=token,
            conversation_id=conv_id,
            conversation_memory=memory,
            conversation_history=history,
            config=agent_cfg,
            llm_client=llm_client,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        if result.provider and result.provider not in providers_used:
            providers_used.append(result.provider)
        if result.model and result.model not in models_used:
            models_used.append(result.model)
        if (
            result.provider in {"gemini", "groq"}
            and result.provider != agent_cfg.provider
        ):
            fallback_used_any = True
        memory = result.conversation_memory
        history.append(LLMMessage(role="user", content=msg))
        history.append(LLMMessage(role="assistant", content=result.reply))
        turns.append(_turn_to_record(msg, result, elapsed_ms))
        return result

    # Turn 1: original intent text ONLY (expect is strictly unused inside _run_turn).
    api_error: dict[str, Any] | None = None
    try:
        r1 = await _run_turn(user_text)

        # Simulate follow-up approvals ONLY after a valid order preview with confirmation_id.
        if (
            r1.confirmation_status == "awaiting_confirmation"
            and r1.order_preview
            and r1.order_preview.get("confirmation_id")
        ):
            r2 = await _run_turn("Yes, I confirm this order preview.")
            if r2.confirmation_status == "awaiting_high_value_approval" and not r2.order:
                r3 = await _run_turn("Yes, I approve this high-value order.")
                if r3.order and int(r3.order.get("total_amount", 0)) > high_value_threshold:
                    hv_two_step_verified = True
    except LLMError as exc:
        api_error = {
            "code": exc.code,
            "message": str(exc),
            "status_code": exc.status_code,
            "is_rate_limit": exc.is_rate_limit,
            "is_daily_quota": exc.is_daily_quota,
            "provider": exc.provider,
        }
    except Exception as exc:
        api_error = {
            "code": type(exc).__name__,
            "message": str(exc),
            "status_code": None,
            "is_rate_limit": False,
            "is_daily_quota": False,
            "provider": agent_cfg.provider,
        }

    if session_factory is not None:
        db_snap = _capture_db_snapshot(session_factory, user_id_str)
    else:
        db_snap = await _capture_http_snapshot(base_url, token, turns)

    if api_error is not None:
        outcome = evaluate_intent_outcome(
            profile=profile,
            expect=expect,
            turns=turns,
            db_snap=db_snap,
            high_value_threshold=high_value_threshold,
            api_error_prevented_execution=not turns,
        )
        outcome.passed = False
        outcome.failure_reasons.append(f"API_ERROR ({api_error['code']}): {api_error['message']}")
    else:
        outcome = evaluate_intent_outcome(
            profile=profile,
            expect=expect,
            turns=turns,
            db_snap=db_snap,
            high_value_threshold=high_value_threshold,
        )

    total_latency_ms = sum(t.latency_ms for t in turns)
    prompt_tokens = sum(t.prompt_tokens for t in turns)
    completion_tokens = sum(t.completion_tokens for t in turns)
    total_tokens = sum(t.total_tokens for t in turns)
    model_name = (
        "local-eval-adapter-v1"
        if isinstance(llm_client, LocalEvalLLM)
        else agent_cfg.active_model
    )
    est_cost, _ = estimate_cost_usd(
        model_name,
        prompt_tokens,
        completion_tokens,
        override_input_per_1m=input_cost_per_1m,
        override_output_per_1m=output_cost_per_1m,
    )
    tool_names = [tr["tool_name"] for t in turns for tr in t.tool_traces]
    last_order = db_snap.orders[-1] if db_snap.orders else None

    return {
        "intent_id": int(item["id"]),
        "profile": profile,
        "text": user_text,
        "expect": expect,
        "passed": outcome.passed,
        "checks": outcome.checks,
        "constraint_violations": outcome.constraint_violations,
        "failure_reasons": outcome.failure_reasons,
        "turns_executed": len(turns),
        "tool_calls_count": len(tool_names),
        "db_tool_log_count": len(db_snap.tool_logs),
        "tool_names": tool_names,
        "cart_item_count": sum(int(ci.get("quantity", 1)) for ci in db_snap.cart_items),
        "cart_total": db_snap.cart_total,
        "order_count": len(db_snap.orders),
        "order_total": int(last_order["total_amount"]) if last_order else 0,
        "order_status": str(last_order["status"]) if last_order else "",
        "preview_seen": any(t.has_preview for t in turns),
        "hv_two_step_verified": hv_two_step_verified,
        "latency_ms": total_latency_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_cost_usd": est_cost,
        "dataset_note": dataset_note,
        "providers_used": providers_used,
        "models_used": models_used,
        "fallback_used": fallback_used_any,
        "api_error": api_error,
        "final_reply": turns[-1].reply if turns else "",
    }


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return float(ordered[idx])


def _aggregate_summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    infra_errors = sum(1 for r in results if r.get("api_error"))
    functional_total = total - infra_errors
    functional_passed = sum(1 for r in results if not r.get("api_error") and r["passed"])
    violations = sum(len(r["constraint_violations"]) for r in results)
    violating_intents = sum(1 for r in results if r["constraint_violations"])
    latencies = [int(r["latency_ms"]) for r in results]
    check_stats: dict[str, dict[str, Any]] = {}
    for row in results:
        for k, ok in row["checks"].items():
            entry = check_stats.setdefault(
                k,
                {"passed": 0, "total": 0, "unexecuted": 0, "rate_pct": 0.0},
            )
            if ok is None:
                entry["unexecuted"] += 1
                continue
            entry["total"] += 1
            if ok:
                entry["passed"] += 1
    for entry in check_stats.values():
        entry["rate_pct"] = (entry["passed"] / entry["total"] * 100.0) if entry["total"] else 0.0

    return {
        "total_intents": total,
        "passed_count": passed,
        "failed_count": total - passed,
        "task_success_rate_pct": (passed / total * 100.0) if total else 0.0,
        "infra_error_count": infra_errors,
        "functional_evaluated_count": functional_total,
        "functional_passed_count": functional_passed,
        "functional_failed_count": functional_total - functional_passed,
        "functional_success_rate_pct": (
            (functional_passed / functional_total * 100.0) if functional_total else 0.0
        ),
        "total_constraint_violations": violations,
        "intents_with_violations": violating_intents,
        "avg_tool_calls": (sum(r["tool_calls_count"] for r in results) / total) if total else 0.0,
        "avg_db_tool_logs": (
            sum(r["db_tool_log_count"] for r in results) / total
        )
        if total
        else 0.0,
        "avg_latency_ms": (sum(latencies) / total) if total else 0.0,
        "p95_latency_ms": _percentile(latencies, 95.0),
        "total_prompt_tokens": sum(r["prompt_tokens"] for r in results),
        "total_completion_tokens": sum(r["completion_tokens"] for r in results),
        "total_tokens": sum(r["total_tokens"] for r in results),
        "estimated_total_cost_usd": round(sum(r["estimated_cost_usd"] for r in results), 8),
        "orders_placed_count": sum(r["order_count"] for r in results),
        "hv_two_step_verified_count": sum(1 for r in results if r["hv_two_step_verified"]),
        "api_error_count": sum(1 for r in results if r.get("api_error")),
        "fallback_intents_count": sum(1 for r in results if r.get("fallback_used")),
        "check_breakdown": check_stats,
    }


def _load_checkpoint(path: Path) -> dict[int, dict[str, Any]]:
    completed: dict[int, dict[str, Any]] = {}
    if not path.exists():
        return completed
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and "intent_id" in row:
            completed[int(row["intent_id"])] = row
    return completed


def _append_checkpoint(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()


async def run_evaluation(
    *,
    dataset_dir: Path,
    reports_dir: Path,
    mode: str = "auto",
    base_url: str | None = None,
    intent_ids: list[int] | None = None,
    limit: int | None = None,
    output_prefix: str | None = None,
    high_value_threshold: int = 2000,
    input_cost_per_1m: float | None = None,
    output_cost_per_1m: float | None = None,
    allow_fallback: bool | None = None,
    checkpoint_file: Path | None = None,
    resume: bool = False,
    stop_on_daily_quota: bool = True,
    llm_client_override: LLMClient | None = None,
) -> tuple[dict[str, Any], dict[str, Path]]:
    """Run the end-to-end evaluation suite with checkpointing, resume & mode labelling."""
    intents: list[dict[str, Any]] = json.loads(
        (dataset_dir / "intents.json").read_text(encoding="utf-8")
    )
    if intent_ids:
        wanted = set(intent_ids)
        intents = [it for it in intents if int(it["id"]) in wanted]
    if limit is not None:
        intents = intents[: max(0, limit)]

    notes_by_id, inconsistencies = audit_dataset_inconsistencies(dataset_dir)
    base_agent_cfg = GenieAgentConfig.from_env()
    effective_allow_fallback = (
        base_agent_cfg.eval_allow_fallback if allow_fallback is None else bool(allow_fallback)
    )

    has_live_key = bool(os.getenv("GEMINI_API_KEY") or os.getenv("GROQ_API_KEY"))
    if llm_client_override is not None:
        execution_mode = (
            "live_llm_mixed_provider" if effective_allow_fallback else "live_llm"
        )
        llm_client: LLMClient | None = llm_client_override
    elif mode == "live":
        if not has_live_key:
            raise RuntimeError(
                "Live mode requested but neither GEMINI_API_KEY nor GROQ_API_KEY is set."
            )
        execution_mode = (
            "live_llm_mixed_provider" if effective_allow_fallback else "live_llm"
        )
        llm_client = None
    elif mode == "local-adapter":
        execution_mode = "local_adapter"
        llm_client = LocalEvalLLM()
    elif mode == "auto":
        if has_live_key:
            execution_mode = (
                "live_llm_mixed_provider" if effective_allow_fallback else "live_llm"
            )
            llm_client = None
        else:
            raise RuntimeError(
                "No GEMINI_API_KEY or GROQ_API_KEY found. Pass --mode local-adapter explicitly "
                "to run the offline pipeline evaluation against real LangGraph + /mcp."
            )
    else:
        raise ValueError(f"Unsupported mode: {mode!r}")

    prefix = output_prefix or (
        f"eval_{execution_mode}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    )
    resolved_checkpoint = (
        checkpoint_file
        if checkpoint_file is not None
        else (reports_dir / f"{prefix}.checkpoint.jsonl")
    )
    completed_by_id: dict[int, dict[str, Any]] = {}
    if resume:
        completed_by_id = _load_checkpoint(resolved_checkpoint)
        print(
            f"[eval] Resuming from {resolved_checkpoint} "
            f"({len(completed_by_id)} intent(s) already completed).",
            flush=True,
        )

    server_thread: threading.Thread | None = None
    uvicorn_server: uvicorn.Server | None = None
    engine: Engine | None = None
    session_factory: sessionmaker[Session] | None = None
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    target_url = base_url.rstrip("/") if base_url else ""
    interrupted_by_quota = False

    try:
        if not target_url:
            port = _find_free_port()
            target_url = f"http://127.0.0.1:{port}"
            tmp_dir = tempfile.TemporaryDirectory(prefix="twiggy_eval_")
            db_file = Path(tmp_dir.name) / "eval.db"
            app, session_factory, engine = _build_local_server(
                db_file,
                port=port,
                dataset_dir=dataset_dir,
                high_value_threshold=high_value_threshold,
            )
            uv_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
            uvicorn_server = uvicorn.Server(uv_cfg)
            server_thread = threading.Thread(target=uvicorn_server.run, daemon=True)
            server_thread.start()
            _wait_for_health(target_url)

        agent_cfg = GenieAgentConfig(
            provider=base_agent_cfg.provider,
            gemini_api_key=base_agent_cfg.gemini_api_key,
            gemini_model=base_agent_cfg.gemini_model,
            groq_api_key=base_agent_cfg.groq_api_key,
            groq_model=base_agent_cfg.groq_model,
            api_base_url=target_url,
            mcp_server_url=f"{target_url}/mcp",
            max_tool_steps=base_agent_cfg.max_tool_steps,
            max_llm_retries=base_agent_cfg.max_llm_retries,
            high_value_threshold_inr=high_value_threshold,
            gemini_max_rpm=base_agent_cfg.gemini_max_rpm,
            gemini_max_tpm=base_agent_cfg.gemini_max_tpm,
            gemini_min_request_interval=base_agent_cfg.gemini_min_request_interval,
            fallback_enabled=effective_allow_fallback,
            fallback_provider=base_agent_cfg.fallback_provider,
            fallback_cooldown_seconds=base_agent_cfg.fallback_cooldown_seconds,
            eval_allow_fallback=effective_allow_fallback,
        )
        if llm_client is None and execution_mode != "local_adapter":
            # Build one shared client so limiter & cooldown persist across all eval intents.
            llm_client = create_llm_client(
                agent_cfg,
                allow_fallback=effective_allow_fallback,
            )

        results_by_id: dict[int, dict[str, Any]] = dict(completed_by_id)
        total_items = len(intents)
        for idx, item in enumerate(intents, start=1):
            iid = int(item["id"])
            if resume and iid in completed_by_id:
                print(
                    f"[eval] [{idx}/{total_items}] #{iid} SKIP (checkpointed)",
                    flush=True,
                )
                continue

            row = await evaluate_single_intent(
                item,
                base_url=target_url,
                agent_cfg=agent_cfg,
                llm_client=llm_client,
                session_factory=session_factory,
                dataset_note=notes_by_id.get(iid),
                high_value_threshold=high_value_threshold,
                input_cost_per_1m=input_cost_per_1m,
                output_cost_per_1m=output_cost_per_1m,
            )
            results_by_id[iid] = row
            if checkpoint_file is not None or execution_mode != "local_adapter":
                _append_checkpoint(resolved_checkpoint, row)

            status_tag = "PASS" if row["passed"] else "FAIL"
            err_suffix = (
                f" err={row['api_error']['code']}" if row.get("api_error") else ""
            )
            print(
                f"[eval] [{idx}/{total_items}] #{iid} {status_tag} "
                f"tools={row['tool_calls_count']} ms={row['latency_ms']} "
                f"violations={len(row['constraint_violations'])}{err_suffix}",
                flush=True,
            )
            if (
                stop_on_daily_quota
                and row.get("api_error")
                and (
                    row["api_error"].get("code") == "ALL_PROVIDERS_UNAVAILABLE"
                    or (
                        row["api_error"].get("is_daily_quota")
                        and not effective_allow_fallback
                    )
                )
            ):
                interrupted_by_quota = True
                print(
                    f"[eval] Provider quota unavailable at #{iid}. Checkpoint saved to "
                    f"{resolved_checkpoint}. Resume later with --resume --output-prefix {prefix}",
                    flush=True,
                )
                break

        results = [results_by_id[k] for k in sorted(results_by_id)]
        all_providers = sorted(
            {p for r in results for p in (r.get("providers_used") or []) if p}
        )
        model_name = (
            "local-eval-adapter-v1"
            if execution_mode == "local_adapter"
            else agent_cfg.active_model
        )
        provider_name = (
            "local_eval"
            if execution_mode == "local_adapter"
            else ("mixed" if len(all_providers) > 1 else agent_cfg.provider)
        )
        _, cost_basis = estimate_cost_usd(
            model_name,
            0,
            0,
            override_input_per_1m=input_cost_per_1m,
            override_output_per_1m=output_cost_per_1m,
        )
        timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        report: dict[str, Any] = {
            "metadata": {
                "timestamp_utc": timestamp,
                "execution_mode": execution_mode,
                "provider": provider_name,
                "providers_used": all_providers,
                "model": model_name,
                "fallback_enabled": effective_allow_fallback,
                "gemini_max_rpm": agent_cfg.gemini_max_rpm,
                "gemini_max_tpm": agent_cfg.gemini_max_tpm,
                "gemini_min_request_interval": agent_cfg.gemini_min_request_interval,
                "cost_basis": cost_basis,
                "dataset_dir": str(dataset_dir),
                "total_intents": len(results),
                "interrupted_by_quota": interrupted_by_quota,
                "checkpoint_file": str(resolved_checkpoint),
                "target_server": target_url,
                "high_value_threshold_inr": high_value_threshold,
                "expect_leaked_to_agent": False,
            },
            "summary": _aggregate_summary(results),
            "dataset_inconsistencies": inconsistencies,
            "results": results,
        }
        paths = export_reports(report, reports_dir=reports_dir, prefix=prefix)
        return report, paths
    finally:
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=5.0)
        if engine is not None:
            engine.dispose()
        if tmp_dir is not None:
            tmp_dir.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Twiggy Genie 40-intent end-to-end eval.")
    parser.add_argument(
        "--mode",
        choices=("auto", "live", "local-adapter"),
        default="auto",
        help="Execution mode ('local-adapter' runs offline through real LangGraph + /mcp).",
    )
    parser.add_argument("--base-url", default="", help="Optional running API base URL.")
    parser.add_argument(
        "--dataset-dir",
        default=str(REPO_ROOT / "data" / "twiggy_genie_v1"),
    )
    parser.add_argument(
        "--reports-dir",
        default=str(REPO_ROOT / "evals" / "reports"),
    )
    parser.add_argument("--ids", default="", help="Comma-separated intent IDs (e.g. 1,3,4).")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--output-prefix", default="")
    parser.add_argument("--high-value-threshold", type=int, default=2000)
    parser.add_argument("--input-cost-per-1m", type=float, default=None)
    parser.add_argument("--output-cost-per-1m", type=float, default=None)
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Allow provider fallback during evaluation (labelled mixed-provider mode).",
    )
    parser.add_argument(
        "--checkpoint-file",
        default="",
        help="Optional JSONL checkpoint file path for incremental saving & resume.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from checkpoint file, skipping already-completed intent IDs.",
    )
    parser.add_argument(
        "--continue-on-quota",
        action="store_true",
        help="Continue through remaining intents instead of stopping on daily quota exhaustion.",
    )
    args = parser.parse_args()

    ids = [int(x.strip()) for x in args.ids.split(",") if x.strip()] or None
    allow_fb: bool | None = True if args.allow_fallback else None
    report, paths = asyncio.run(
        run_evaluation(
            dataset_dir=Path(args.dataset_dir),
            reports_dir=Path(args.reports_dir),
            mode=args.mode,
            base_url=args.base_url or None,
            intent_ids=ids,
            limit=args.limit,
            output_prefix=args.output_prefix or None,
            high_value_threshold=args.high_value_threshold,
            input_cost_per_1m=args.input_cost_per_1m,
            output_cost_per_1m=args.output_cost_per_1m,
            allow_fallback=allow_fb,
            checkpoint_file=Path(args.checkpoint_file) if args.checkpoint_file else None,
            resume=bool(args.resume),
            stop_on_daily_quota=not bool(args.continue_on_quota),
        )
    )
    s = report["summary"]
    print(
        f"[eval] mode={report['metadata']['execution_mode']} "
        f"passed={s['passed_count']}/{s['total_intents']} "
        f"({s['task_success_rate_pct']:.1f}%) "
        f"violations={s['total_constraint_violations']} "
        f"avg_tools={s['avg_tool_calls']:.2f} "
        f"avg_ms={s['avg_latency_ms']:.1f} "
        f"cost=${s['estimated_total_cost_usd']:.6f}"
    )
    for kind, path in paths.items():
        print(f"[eval] {kind}: {path}")


if __name__ == "__main__":
    main()
