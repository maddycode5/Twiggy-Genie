"""FastAPI application entrypoint for Twiggy Genie (REST API + remote /mcp server)."""

import logging
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.routing import Route

from app.api.routes.auth import router as auth_router
from app.api.routes.cart import router as cart_router
from app.api.routes.catalog import router as catalog_router
from app.api.routes.chat import router as chat_router
from app.api.routes.conversations import router as conversations_router
from app.api.routes.eval import router as eval_router
from app.api.routes.guardrails import router as guardrails_router
from app.api.routes.health import router as health_router
from app.api.routes.orders import router as orders_router
from app.api.routes.profiles import router as profiles_router
from app.core.config import REPO_ROOT, Settings, get_settings
from app.core.logging import configure_logging, request_id_ctx
from app.db.session import get_db_session_factory, get_session_factory

logger = logging.getLogger("twiggy.http")


def _ensure_repo_root_on_path() -> None:
    root_str = str(Path(REPO_ROOT))
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def _log_production_warnings(settings: Settings) -> None:
    if not settings.is_production:
        return
    if settings.debug:
        logger.warning("APP_ENV is production while DEBUG=true; set DEBUG=false.")
    if "*" in settings.cors_origins_list:
        logger.warning(
            "CORS_ORIGINS contains '*' with allow_credentials=True; "
            "specify explicit frontend origins (e.g. https://your-app.vercel.app)."
        )
    if (
        settings.normalized_supabase_url
        and not settings.supabase_jwt_secret
        and not settings.resolved_supabase_jwks_url
    ):
        logger.warning("Supabase URL set without JWT verification key or JWKS URL.")
    if "localhost" in settings.normalized_database_url or "127.0.0.1" in (
        settings.normalized_database_url
    ):
        logger.warning("DATABASE_URL points to loopback in production mode.")


def create_app() -> FastAPI:
    """Create and configure the Twiggy Genie FastAPI application with /mcp mounted."""
    _ensure_repo_root_on_path()
    from mcp_server.server import build_mcp_route_app

    settings = get_settings()
    configure_logging(settings)
    _log_production_warnings(settings)
    app_ref: dict[str, FastAPI] = {}

    def _resolve_settings() -> Settings:
        current = app_ref.get("app")
        if current is not None and get_settings in current.dependency_overrides:
            return current.dependency_overrides[get_settings]()
        return get_settings()

    def _resolve_session_factory():
        current = app_ref.get("app")
        if current is not None and get_db_session_factory in current.dependency_overrides:
            return current.dependency_overrides[get_db_session_factory]()
        return get_session_factory()

    _mcp, authed_mcp_app = build_mcp_route_app(
        settings,
        session_factory_getter=_resolve_session_factory,
        settings_getter=_resolve_settings,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        active = _resolve_settings()
        configure_logging(active)
        _log_production_warnings(active)
        fresh_mcp, fresh_authed = build_mcp_route_app(
            active,
            session_factory_getter=_resolve_session_factory,
            settings_getter=_resolve_settings,
        )
        authed_mcp_app.set_inner_app(fresh_authed._inner_app)
        async with fresh_mcp.session_manager.run():
            logger.info(
                "Twiggy Genie started (env=%s, port=%s, mcp_path=%s)",
                active.app_env,
                active.effective_port,
                active.mcp_server_path,
            )
            yield

    app = FastAPI(
        title=f"{settings.app_name} API",
        version=settings.app_version,
        description="Twiggy Genie Commerce API and remote Streamable HTTP MCP Server (/mcp).",
        lifespan=lifespan,
    )
    app_ref["app"] = app

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next) -> Response:
        req_id = request.headers.get("X-Request-ID") or uuid4().hex[:16]
        token = request_id_ctx.set(req_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            logger.exception(
                "Unhandled request error",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "latency_ms": latency_ms,
                },
            )
            raise
        else:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            response.headers["X-Request-ID"] = req_id
            if request.url.path != "/health":
                logger.info(
                    "%s %s -> %s (%.1fms)",
                    request.method,
                    request.url.path,
                    response.status_code,
                    latency_ms,
                    extra={
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "latency_ms": latency_ms,
                    },
                )
            return response
        finally:
            request_id_ctx.reset(token)

    cors_regex = settings.cors_origin_regex.strip() or None
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_origin_regex=cors_regex,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Stream-Id", "X-Conversation-Id"],
    )

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(profiles_router)
    app.include_router(eval_router)
    app.include_router(catalog_router)
    app.include_router(guardrails_router)
    app.include_router(cart_router)
    app.include_router(orders_router)
    app.include_router(conversations_router)
    app.include_router(chat_router)

    # Mount exactly at /mcp (no trailing-slash 307 redirect, no /mcp/mcp double prefix).
    app.router.routes.append(
        Route(
            settings.mcp_server_path,
            endpoint=authed_mcp_app,
            methods=["GET", "POST", "DELETE"],
        )
    )
    return app


app = create_app()
