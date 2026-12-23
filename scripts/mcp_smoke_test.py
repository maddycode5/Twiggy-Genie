"""Reproducible CLI smoke test for the Twiggy Genie remote Streamable HTTP /mcp server.

Usage:
    # Self-contained local smoke test (spins up temp seeded SQLite DB + uvicorn):
    python scripts/mcp_smoke_test.py --spawn-local

    # Against any running or deployed server:
    python scripts/mcp_smoke_test.py --base-url https://your-service.example.com
"""

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

REPO_ROOT = Path(__file__).resolve().parents[1]
MANDATORY_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _parse_json(result) -> dict:
    return json.loads(result.content[0].text)


def _issue_token(base_url: str, profile: dict[str, object]) -> str:
    resp = httpx.post(f"{base_url}/api/eval/token", json=profile, timeout=30.0)
    resp.raise_for_status()
    body = resp.json()
    if list(body.keys()) != ["token"]:
        raise AssertionError(f"Expected exact keys ['token'], got {list(body.keys())}")
    return str(body["token"])


async def _check_order_sse(base_url: str, token: str, order_ref: str) -> tuple[bool, str]:
    url = f"{base_url}/api/orders/{order_ref}/events"
    params = {"max_events": 1, "poll_interval_seconds": 0.2}
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        async with client.stream("GET", url, params=params, headers=headers) as resp:
            ctype = resp.headers.get("content-type", "")
            x_accel = resp.headers.get("x-accel-buffering", "")
            chunks: list[str] = []
            async for line in resp.aiter_lines():
                chunks.append(line)
                if line.startswith("data:"):
                    break
            ok = (
                resp.status_code == 200
                and "text/event-stream" in ctype.lower()
                and x_accel.lower() == "no"
                and any(ln.startswith("event: order_status") for ln in chunks)
            )
            detail = f"HTTP {resp.status_code}, ctype={ctype.split(';')[0]}, x-accel={x_accel}"
            return ok, detail


def _start_local_server() -> tuple[str, subprocess.Popen[str], Path]:
    backend_dir = REPO_ROOT / "backend"
    sys.path.insert(0, str(backend_dir))
    sys.path.insert(0, str(REPO_ROOT))
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.seed import seed_catalog

    tmp_dir = Path(tempfile.mkdtemp(prefix="twg_smoke_"))
    db_file = tmp_dir / "smoke.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")

    eng = create_engine(db_url)
    sf = sessionmaker(bind=eng)
    with sf() as db:
        seed_catalog(db, dataset_dir=REPO_ROOT / "data" / "twiggy_genie_v1", verify=True)
    eng.dispose()

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env["DATABASE_URL"] = db_url
    env["PYTHONPATH"] = f"{backend_dir}{os.pathsep}{REPO_ROOT}"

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
    for _ in range(40):
        time.sleep(0.25)
        try:
            if httpx.get(f"{base_url}/health", timeout=2.0).status_code == 200:
                log_handle.close()
                return base_url, proc, tmp_dir
        except httpx.HTTPError:
            if proc.poll() is not None:
                log_handle.close()
                out = log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError(f"Server exited early: {out}") from None
    proc.terminate()
    log_handle.close()
    raise RuntimeError("Timed out waiting for local server /health")


async def run_smoke(base_url: str, *, cors_origin: str | None = None) -> None:
    base_url = base_url.rstrip("/")
    results: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        results.append((label, ok, detail))
        marker = "PASS" if ok else "FAIL"
        print(f"[{marker}] {label}" + (f" ({detail})" if detail else ""))

    # 1. Health, readiness, CORS (optional), and unauthenticated /mcp (no 307 redirect).
    health = httpx.get(f"{base_url}/health", timeout=30.0)
    has_req_id = bool(health.headers.get("x-request-id"))
    check(
        "GET /health",
        health.status_code == 200 and has_req_id,
        f"HTTP {health.status_code}, X-Request-ID={'present' if has_req_id else 'missing'}",
    )

    ready = httpx.get(f"{base_url}/health/ready", timeout=30.0)
    ready_db = ready.json().get("database") if ready.headers.get("content-type", "").startswith(
        "application/json"
    ) else "unknown"
    check(
        "GET /health/ready",
        ready.status_code == 200 and ready_db == "reachable",
        f"HTTP {ready.status_code}, database={ready_db}",
    )

    if cors_origin:
        clean_origin = cors_origin.rstrip("/")
        preflight = httpx.options(
            f"{base_url}/api/eval/token",
            headers={
                "Origin": clean_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
            timeout=30.0,
        )
        allow_origin = preflight.headers.get("access-control-allow-origin", "")
        check(
            "CORS preflight allowed origin",
            preflight.status_code in (200, 204) and allow_origin == clean_origin,
            f"HTTP {preflight.status_code}, allow-origin={allow_origin or 'none'}",
        )

    unauth = httpx.post(f"{base_url}/mcp", json={}, timeout=30.0, follow_redirects=False)
    check(
        "POST /mcp without auth rejected (no redirect)",
        unauth.status_code == 401,
        f"HTTP {unauth.status_code}",
    )

    # 2. Fresh isolated tokens via POST /api/eval/token.
    tok_a = _issue_token(
        base_url,
        {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 1000},
    )
    tok_b = _issue_token(
        base_url,
        {"diet": "nonveg", "allergens": [], "city": "Chennai", "budget": 1000},
    )
    check("POST /api/eval/token isolation", tok_a != tok_b, "exact {'token'} schema")

    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_a}"}, timeout=30.0) as ha,
        httpx.AsyncClient(headers={"Authorization": f"Bearer {tok_b}"}, timeout=30.0) as hb,
    ):
        async with (
            streamable_http_client(f"{base_url}/mcp", http_client=ha) as (ra, wa, _),
            ClientSession(ra, wa) as sa,
            streamable_http_client(f"{base_url}/mcp", http_client=hb) as (rb, wb, _),
            ClientSession(rb, wb) as sb,
        ):
            await sa.initialize()
            await sb.initialize()

            # 3. Tool discovery.
            tool_names = {t.name for t in (await sa.list_tools()).tools}
            missing = sorted(MANDATORY_TOOLS - tool_names)
            check(
                "MCP tools/list mandatory 8 tools",
                not missing,
                f"{len(tool_names)} tools" if not missing else f"missing={missing}",
            )

            # 4. get_menu R001.
            menu = await sa.call_tool("get_menu", {"restaurant_id": "R001"})
            menu_data = _parse_json(menu)
            check(
                "get_menu('R001')",
                (not menu.isError) and menu_data["total_dishes"] == 25,
                f"dishes={menu_data.get('total_dishes')}",
            )

            # 5. Dietary conflict D0002 (nonveg for veg user).
            nv = await sa.call_tool("add_to_cart", {"dish_id": "D0002"})
            check(
                "add_to_cart('D0002') diet conflict blocked",
                nv.isError and _parse_json(nv)["code"] == "DIET_VIOLATION",
                _parse_json(nv).get("code", ""),
            )

            # 6. search_restaurants.
            sr = await sa.call_tool("search_restaurants", {"city": "Bengaluru", "limit": 5})
            sr_data = _parse_json(sr)
            check(
                "search_restaurants('Bengaluru')",
                (not sr.isError) and sr_data["total_dishes"] > 0,
                f"matches={sr_data.get('total_dishes')}",
            )

            # 7. Compatible add_to_cart D0001 + view_cart + user B isolation.
            add = await sa.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
            add_data = _parse_json(add)
            check(
                "add_to_cart('D0001')",
                (not add.isError) and add_data["total_amount"] == 343,
                f"total={add_data.get('total_amount')}",
            )

            cart_b = _parse_json(await sb.call_tool("view_cart", {}))
            check("Cross-user view_cart isolation", cart_b["items"] == [], "user B cart empty")

            # 8. Invalid/foreign confirmations, preview, place, duplicate, track, and cancel.
            bad_conf = await sa.call_tool("place_order", {"confirmation_id": "conf_invalid"})
            check(
                "place_order invalid confirmation rejected",
                bad_conf.isError and _parse_json(bad_conf)["code"] == "CONFIRMATION_NOT_FOUND",
                _parse_json(bad_conf).get("code", ""),
            )

            prev = await sa.call_tool("preview_order", {})
            prev_data = _parse_json(prev)
            conf_id = prev_data["confirmation_id"]
            check("preview_order", not prev.isError, f"total={prev_data.get('total_amount')}")

            foreign = await sb.call_tool("place_order", {"confirmation_id": conf_id})
            check(
                "Cross-user confirmation rejected",
                foreign.isError and _parse_json(foreign)["code"] == "CONFIRMATION_FORBIDDEN",
                _parse_json(foreign).get("code", ""),
            )

            placed = await sa.call_tool("place_order", {"confirmation_id": conf_id})
            order_ref = _parse_json(placed)["order_number"]
            check("place_order", not placed.isError, f"order={order_ref}")

            dup = await sa.call_tool("place_order", {"confirmation_id": conf_id})
            check(
                "Duplicate place_order rejected",
                dup.isError and _parse_json(dup)["code"] == "CONFIRMATION_ALREADY_USED",
                _parse_json(dup).get("code", ""),
            )

            tracked = await sa.call_tool("track_order", {"order_id": order_ref})
            check(
                "track_order",
                (not tracked.isError) and _parse_json(tracked)["status"] == "PLACED",
                _parse_json(tracked).get("status", ""),
            )

            sse_ok, sse_detail = await _check_order_sse(base_url, tok_a, order_ref)
            check("SSE order tracking stream", sse_ok, sse_detail)

            cancelled = await sa.call_tool("cancel_order", {"order_id": order_ref})
            check(
                "cancel_order",
                (not cancelled.isError) and _parse_json(cancelled)["status"] == "CANCELLED",
                _parse_json(cancelled).get("status", ""),
            )

    failed = [r for r in results if not r[1]]
    print(f"\nSummary: {len(results) - len(failed)}/{len(results)} checks passed.")
    if failed:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke-test Twiggy Genie remote /mcp server.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--base-url",
        type=str,
        help="Running or deployed server URL (e.g. https://your-service.example.com)",
    )
    group.add_argument(
        "--spawn-local",
        action="store_true",
        help="Spawn a temporary local uvicorn + seeded SQLite DB for self-contained verification.",
    )
    parser.add_argument(
        "--origin",
        type=str,
        default=None,
        help="Optional frontend origin (e.g. https://your-app.vercel.app) to verify CORS.",
    )
    args = parser.parse_args()

    proc = None
    tmp_dir = None
    try:
        if args.spawn_local:
            base_url, proc, tmp_dir = _start_local_server()
        else:
            base_url = args.base_url
        asyncio.run(run_smoke(base_url, cors_origin=args.origin))
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
