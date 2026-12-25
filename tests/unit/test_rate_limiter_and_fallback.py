"""Regression tests for Gemini rate limiting, 429 retries, Groq fallback & eval resume.

Uses mocked httpx transports and virtual clocks exclusively — ZERO live API quota consumed.
"""

from __future__ import annotations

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
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from agent.config import GenieAgentConfig
from agent.llm import (
    FallbackLLMClient,
    GeminiToolCallingClient,
    GroqToolCallingClient,
    LLMError,
    compute_backoff_seconds,
    create_llm_client,
    is_daily_quota_error,
    parse_retry_after_seconds,
)
from agent.rate_limiter import AsyncRateLimiter, ProviderCooldown
from agent.runner import run_genie_turn
from agent.schemas import LLMMessage, LLMResponse, LLMToolSpec
from app.core.config import REPO_ROOT, Settings, get_settings
from app.db.seed import seed_catalog
from app.db.session import get_db, get_db_session_factory
from app.main import create_app
from evals.runner import run_evaluation

DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


class _FakeClock:
    """Deterministic virtual clock for instant rate-limiter and cooldown testing."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def wall(self) -> float:
        return self.now

    def mono(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 3))
        self.now += seconds


def _gemini_ok(text: str = "OK", prompt_tokens: int = 100) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {
                "promptTokenCount": prompt_tokens,
                "candidatesTokenCount": 10,
                "totalTokenCount": prompt_tokens + 10,
            },
        },
    )


def _gemini_tool_call(name: str, args: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {"name": name, "args": args},
                            }
                        ]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 20,
                "totalTokenCount": 140,
            },
        },
    )


def _groq_ok(text: str = "Groq OK", prompt_tokens: int = 80) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text, "tool_calls": []}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 10,
                "total_tokens": prompt_tokens + 10,
            },
        },
    )


# ---------------------------------------------------------------------------
# 1 & 2: 12 RPM cap, 5-second spacing, and concurrent async synchronization
# ---------------------------------------------------------------------------
def test_min_interval_12_rpm_and_concurrent_staggering(tmp_path: Path) -> None:
    async def _run() -> None:
        clock = _FakeClock()
        limiter = AsyncRateLimiter(
            max_rpm=12,
            max_tpm=200_000,
            min_interval_seconds=5.0,
            state_path=tmp_path / "rl1.json",
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )

        # Acquire 5 concurrent requests: slots must stagger strictly by >= 5.0 s.
        reservations = await asyncio.gather(*[limiter.acquire(100) for _ in range(5)])
        times = sorted(r.scheduled_mono for r in reservations)
        assert times == [1_000.0, 1_005.0, 1_010.0, 1_015.0, 1_020.0]

        # Acquire 7 more to hit 12/min, then 13th must wait for slot #1 (1000+60=1060).
        for _ in range(7):
            await limiter.acquire(100)
        r13 = await limiter.acquire(100)
        assert r13.scheduled_mono >= 1_060.0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3: Cross-process file-locked quota coordination
# ---------------------------------------------------------------------------
def test_cross_process_limiter_shares_quota_state(tmp_path: Path) -> None:
    async def _run() -> None:
        shared = tmp_path / "shared_rl.json"
        clock = _FakeClock(start=2_000.0)
        proc_a = AsyncRateLimiter(
            max_rpm=12,
            max_tpm=200_000,
            min_interval_seconds=5.0,
            state_path=shared,
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )
        proc_b = AsyncRateLimiter(
            max_rpm=12,
            max_tpm=200_000,
            min_interval_seconds=5.0,
            state_path=shared,
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )
        ra = await proc_a.acquire(500)
        rb = await proc_b.acquire(500)
        assert rb.scheduled_wall - ra.scheduled_wall >= 5.0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4: Token-aware TPM throttling & actual token reconciliation
# ---------------------------------------------------------------------------
def test_token_aware_tpm_throttling_and_reconciliation(tmp_path: Path) -> None:
    async def _run() -> None:
        clock = _FakeClock(start=3_000.0)
        limiter = AsyncRateLimiter(
            max_rpm=100,
            max_tpm=1_000,
            min_interval_seconds=0.0,
            state_path=tmp_path / "tpm_rl.json",
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )
        r1 = await limiter.acquire(900)
        # Reconcile down to 600 actual prompt tokens -> 400 remaining budget in window.
        await limiter.record_actual_tokens(r1, 600)
        r2 = await limiter.acquire(350)
        assert r2.scheduled_mono == 3_000.0  # fits inside remaining 400 tokens!
        r3 = await limiter.acquire(200)
        # 600 + 350 + 200 = 1150 > 1000 -> must wait until r1 expires (+60 s)!
        assert r3.scheduled_mono >= 3_060.0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5 & 6: HTTP 429 Retry-After, RetryInfo, max 3 retries, daily quota no-retry
# ---------------------------------------------------------------------------
def test_retry_after_parsing_and_backoff_helpers() -> None:
    r_hdr = httpx.Response(429, headers={"Retry-After": "12"})
    assert parse_retry_after_seconds(r_hdr) == 12.0

    r_info = httpx.Response(
        429,
        json={
            "error": {
                "code": 429,
                "message": "Resource exhausted",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "17.5s",
                    }
                ],
            }
        },
    )
    assert parse_retry_after_seconds(r_info) == 17.5
    assert compute_backoff_seconds(0, retry_after=17.5, jitter_fn=lambda _a, _b: 0.0) == 17.5
    assert compute_backoff_seconds(2, retry_after=None, base_seconds=1.0, jitter_fn=lambda _a, _b: 0.25) == 4.25  # noqa: E501

    daily = httpx.Response(
        429,
        json={
            "error": {
                "message": "Quota exceeded for quota metric PerDay requests.",
                "details": [
                    {
                        "violations": [
                            {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}
                        ]
                    }
                ],
            }
        },
    )
    assert is_daily_quota_error(daily) is True
    rpm = httpx.Response(
        429,
        json={"error": {"message": "Rate limit exceeded: Requests per minute (RPM)."}},
    )
    assert is_daily_quota_error(rpm) is False


def test_http_429_transient_retries_respect_limiter_and_daily_quota_stops(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        clock = _FakeClock(start=4_000.0)
        limiter = AsyncRateLimiter(
            max_rpm=12,
            max_tpm=200_000,
            min_interval_seconds=5.0,
            state_path=tmp_path / "retry_rl.json",
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )
        attempts: list[float] = []

        def _transient_handler(request: httpx.Request) -> httpx.Response:
            attempts.append(clock.now)
            if len(attempts) < 3:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "9"},
                    json={"error": {"message": "Per minute limit hit."}},
                )
            return _gemini_ok("recovered", prompt_tokens=150)

        client = GeminiToolCallingClient(
            api_key="fake-gemini",
            model="gemini-3.5-flash-lite",
            max_retries=3,
            transport=httpx.MockTransport(_transient_handler),
            rate_limiter=limiter,
            jitter_fn=lambda _a, _b: 0.0,
        )
        resp = await client.complete([LLMMessage(role="user", content="hi")])
        assert resp.text == "recovered"
        assert len(attempts) == 3
        assert attempts[1] - attempts[0] >= 9.0
        assert attempts[2] - attempts[1] >= 9.0

        # Max 3 retries => 4 total attempts on persistent transient 429.
        fail_count = 0

        def _always_429(_request: httpx.Request) -> httpx.Response:
            nonlocal fail_count
            fail_count += 1
            return httpx.Response(429, json={"error": {"message": "Per minute limit."}})

        client_max = GeminiToolCallingClient(
            api_key="fake-gemini",
            model="gemini-3.5-flash-lite",
            max_retries=3,
            transport=httpx.MockTransport(_always_429),
            rate_limiter=AsyncRateLimiter(
                max_rpm=12,
                max_tpm=200_000,
                min_interval_seconds=0.0,
                state_path=tmp_path / "max_rl.json",
                wall_clock=clock.wall,
                mono_clock=clock.mono,
                sleep_fn=clock.sleep,
            ),
            base_backoff_seconds=0.1,
            jitter_fn=lambda _a, _b: 0.0,
        )
        with pytest.raises(LLMError) as exc_info:
            await client_max.complete([LLMMessage(role="user", content="hi")])
        assert fail_count == 4
        assert exc_info.value.is_rate_limit is True
        assert exc_info.value.is_daily_quota is False

        # Exhausted daily quota => ZERO retries (exactly 1 attempt)!
        daily_count = 0

        def _daily_429(_request: httpx.Request) -> httpx.Response:
            nonlocal daily_count
            daily_count += 1
            return httpx.Response(
                429,
                json={"error": {"message": "GenerateRequestsPerDay quota exhausted."}},
            )

        client_daily = GeminiToolCallingClient(
            api_key="fake-gemini",
            model="gemini-3.5-flash-lite",
            max_retries=3,
            transport=httpx.MockTransport(_daily_429),
            rate_limiter=AsyncRateLimiter(
                max_rpm=12,
                max_tpm=200_000,
                min_interval_seconds=0.0,
                state_path=tmp_path / "daily_rl.json",
                wall_clock=clock.wall,
                mono_clock=clock.mono,
                sleep_fn=clock.sleep,
            ),
        )
        with pytest.raises(LLMError) as d_exc:
            await client_daily.complete([LLMMessage(role="user", content="hi")])
        assert daily_count == 1
        assert d_exc.value.is_daily_quota is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7 & 8: Automatic Groq fallback, 90s cooldown, and eval fallback disable
# ---------------------------------------------------------------------------
def test_groq_fallback_cooldown_and_eval_disable(tmp_path: Path) -> None:
    async def _run() -> None:
        clock = _FakeClock(start=5_000.0)
        seen_gemini = 0
        seen_groq_payloads: list[dict[str, Any]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal seen_gemini
            if "generativelanguage.googleapis.com" in str(request.url):
                seen_gemini += 1
                return httpx.Response(
                    429,
                    json={"error": {"message": "Rate limit exceeded (RPM)."}},
                )
            seen_groq_payloads.append(json.loads(request.content.decode("utf-8")))
            return _groq_ok('{"primary_intent":"recommend"}')

        transport = httpx.MockTransport(_handler)
        limiter = AsyncRateLimiter(
            max_rpm=12,
            max_tpm=200_000,
            min_interval_seconds=0.0,
            state_path=tmp_path / "fb_rl.json",
            wall_clock=clock.wall,
            mono_clock=clock.mono,
            sleep_fn=clock.sleep,
        )
        cooldown = ProviderCooldown(
            provider_name="gemini",
            cooldown_seconds=90.0,
            state_path=tmp_path / "fb_cd.json",
            wall_clock=clock.wall,
            mono_clock=clock.mono,
        )
        primary = GeminiToolCallingClient(
            api_key="fake-gemini",
            model="gemini-3.5-flash-lite",
            max_retries=0,
            transport=transport,
            rate_limiter=limiter,
        )
        fallback = GroqToolCallingClient(
            api_key="fake-groq",
            model="llama-3.3-70b-versatile",
            max_retries=1,
            transport=transport,
        )
        wrapper = FallbackLLMClient(
            primary=primary,
            fallback=fallback,
            primary_name="gemini",
            fallback_name="groq",
            cooldown=cooldown,
        )

        msgs = [
            LLMMessage(role="system", content="Be safe."),
            LLMMessage(role="user", content="Find veg dosa"),
        ]
        tools = [LLMToolSpec(name="search_restaurants", description="Search", input_schema={})]

        # Call 1: Gemini transient 429 -> trips 90s cooldown -> falls back to Groq.
        r1 = await wrapper.complete(msgs, tools=tools, response_json=True)
        assert r1.provider == "groq"
        assert r1.fallback_used is True
        assert seen_gemini == 1
        assert seen_groq_payloads[0]["response_format"] == {"type": "json_object"}
        assert seen_groq_payloads[0]["tools"][0]["function"]["name"] == "search_restaurants"
        assert seen_groq_payloads[0]["messages"][1]["content"] == "Find veg dosa"

        # Call 2 (30s later): still in 90s cooldown -> skips Gemini completely!
        clock.now += 30.0
        r2 = await wrapper.complete(msgs, tools=tools, response_json=True)
        assert r2.provider == "groq"
        assert r2.fallback_used is True
        assert seen_gemini == 1

        # Call 3 (after 90s cooldown expires): tries Gemini again!
        clock.now += 65.0
        await wrapper.complete(msgs, tools=tools, response_json=True)
        assert seen_gemini == 2

        # Eval mode with allow_fallback=False NEVER instantiates fallback wrapper.
        cfg = GenieAgentConfig(
            provider="gemini",
            gemini_api_key="fake-gemini",
            groq_api_key="fake-groq",
            fallback_enabled=True,
            eval_allow_fallback=False,
        )
        pure = create_llm_client(
            cfg,
            transport=transport,
            allow_fallback=False,
            rate_limiter=limiter,
        )
        assert isinstance(pure, GeminiToolCallingClient)
        mixed = create_llm_client(
            cfg,
            transport=transport,
            allow_fallback=True,
            rate_limiter=limiter,
            cooldown=cooldown,
        )
        assert isinstance(mixed, FallbackLLMClient)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9: Zero duplicate state-changing MCP calls during 429 retry / fallback
# ---------------------------------------------------------------------------
def test_no_duplicate_cart_mutation_on_429_retry_and_fallback(tmp_path: Path) -> None:
    db_file = tmp_path / "nodup.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = REPO_ROOT / "backend"
    cfg_al = Config(str(backend_dir / "alembic.ini"))
    cfg_al.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg_al.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg_al, "head")

    engine: Engine = create_engine(db_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_connection, _record) -> None:
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with sf() as db:
        seed_catalog(db, dataset_dir=DATASET_DIR, verify=True)

    settings = Settings(high_value_order_threshold_inr=2000, delivery_speed_kmh=25.0)
    app: FastAPI = create_app()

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
        with TestClient(app) as client:
            tok = client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru", "allergens": []},
            ).json()["token"]

        async def _run() -> None:
            clock = _FakeClock(start=6_000.0)
            gemini_step = 0

            def _llm_handler(request: httpx.Request) -> httpx.Response:
                nonlocal gemini_step
                if "generativelanguage.googleapis.com" in str(request.url):
                    gemini_step += 1
                    # Call 1 (intent): JSON response
                    if gemini_step == 1:
                        return _gemini_ok(
                            json.dumps(
                                {
                                    "primary_intent": "order",
                                    "action_intent": "ADD_TO_CART",
                                    "dish_id": "D2718",
                                }
                            )
                        )
                    # Call 2 (tool select): transient 429 -> retried cleanly -> add_to_cart D2718
                    if gemini_step == 2:
                        return httpx.Response(
                            429,
                            headers={"Retry-After": "1"},
                            json={"error": {"message": "Per minute limit."}},
                        )
                    if gemini_step == 3:
                        return _gemini_tool_call("add_to_cart", {"dish_id": "D2718", "quantity": 1})
                    # Call 4 (post-tool summary): daily 429 -> Groq fallback, no re-mutation!
                    return httpx.Response(
                        429,
                        json={"error": {"message": "PerDay quota exhausted."}},
                    )
                return _groq_ok("Added 1 x Dabeli (Large) to your cart for ₹92.")

            llm_transport = httpx.MockTransport(_llm_handler)
            limiter = AsyncRateLimiter(
                max_rpm=12,
                max_tpm=200_000,
                min_interval_seconds=0.0,
                state_path=tmp_path / "nd_rl.json",
                wall_clock=clock.wall,
                mono_clock=clock.mono,
                sleep_fn=clock.sleep,
            )
            cooldown = ProviderCooldown(
                provider_name="gemini",
                cooldown_seconds=90.0,
                state_path=tmp_path / "nd_cd.json",
                wall_clock=clock.wall,
                mono_clock=clock.mono,
            )
            llm = FallbackLLMClient(
                primary=GeminiToolCallingClient(
                    api_key="fake-g",
                    model="gemini-3.5-flash-lite",
                    max_retries=2,
                    transport=llm_transport,
                    rate_limiter=limiter,
                    base_backoff_seconds=0.1,
                    jitter_fn=lambda _a, _b: 0.0,
                ),
                fallback=GroqToolCallingClient(
                    api_key="fake-q",
                    model="llama-3.3-70b-versatile",
                    max_retries=1,
                    transport=llm_transport,
                ),
                cooldown=cooldown,
            )

            transport = httpx.ASGITransport(app=app)
            async with app.router.lifespan_context(app):
                res = await run_genie_turn(
                    "Please put D2718 in my basket",
                    bearer_token=tok,
                    config=GenieAgentConfig(
                        provider="gemini",
                        api_base_url="http://testserver",
                        mcp_server_url="http://testserver/mcp",
                    ),
                    llm_client=llm,
                    http_transport=transport,
                )
            add_calls = [t for t in res.tool_traces if t.tool_name == "add_to_cart"]
            assert len(add_calls) == 1
            assert res.cart is not None
            assert res.cart["items"][0]["quantity"] == 1
            assert res.provider == "groq"

        asyncio.run(_run())
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ---------------------------------------------------------------------------
# 10: Incremental eval checkpointing, daily-quota stop, and resume support
# ---------------------------------------------------------------------------
def test_eval_checkpoint_daily_quota_stop_and_resume(tmp_path: Path) -> None:
    ckpt = tmp_path / "eval_ckpt.jsonl"
    reports_dir = tmp_path / "reports"
    seen_calls = 0

    class _QuotaThenOkLLM:
        def __init__(self, fail_on_call: int | None) -> None:
            self._fail_on_call = fail_on_call

        async def complete(
            self,
            messages: list[LLMMessage],
            tools: list[LLMToolSpec] | None = None,
            *,
            response_json: bool = False,
        ) -> LLMResponse:
            nonlocal seen_calls
            seen_calls += 1
            if self._fail_on_call is not None and seen_calls == self._fail_on_call:
                raise LLMError(
                    "Daily quota exhausted.",
                    code="DAILY_QUOTA_EXHAUSTED",
                    status_code=429,
                    is_rate_limit=True,
                    is_daily_quota=True,
                    provider="gemini",
                )
            if response_json:
                return LLMResponse(
                    text=(
                        '{"primary_intent":"clarify","is_ambiguous":true,'
                        '"clarifying_question":"Which dish would you like?"}'
                    ),
                    provider="gemini",
                    model="gemini-3.5-flash-lite",
                )
            return LLMResponse(
                text="Which dish would you like?",
                provider="gemini",
                model="gemini-3.5-flash-lite",
            )

    async def _run() -> None:
        # Run 1 on LLM-driven intents [1, 2]: #1 succeeds & checkpoints; #2 hits daily quota.
        rep1, _paths1 = await run_evaluation(
            dataset_dir=DATASET_DIR,
            reports_dir=reports_dir,
            mode="live",
            intent_ids=[1, 2],
            output_prefix="ckpt_test",
            allow_fallback=False,
            checkpoint_file=ckpt,
            resume=False,
            stop_on_daily_quota=True,
            llm_client_override=_QuotaThenOkLLM(fail_on_call=2),
        )
        assert rep1["metadata"]["interrupted_by_quota"] is True
        assert rep1["metadata"]["execution_mode"] == "live_llm"
        assert ckpt.exists()
        assert len(ckpt.read_text(encoding="utf-8").splitlines()) == 2

        # Run 2 with resume=True on [1, 2, 7]: skips already-checkpointed #1 and #2!
        calls_before = seen_calls
        rep2, _paths2 = await run_evaluation(
            dataset_dir=DATASET_DIR,
            reports_dir=reports_dir,
            mode="live",
            intent_ids=[1, 2, 7],
            output_prefix="ckpt_test",
            allow_fallback=True,
            checkpoint_file=ckpt,
            resume=True,
            stop_on_daily_quota=True,
            llm_client_override=_QuotaThenOkLLM(fail_on_call=None),
        )
        assert rep2["metadata"]["execution_mode"] == "live_llm_mixed_provider"
        assert rep2["summary"]["total_intents"] == 3
        assert seen_calls == calls_before + 1  # only intent #7 ran!

    asyncio.run(_run())
