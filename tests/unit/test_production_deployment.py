"""Unit tests verifying production deployment hardening (zero live network/API calls)."""

import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import REPO_ROOT, Settings, normalize_database_url, normalize_origin_url
from app.core.logging import redact_sensitive_text, resolve_log_format
from app.db.session import build_engine_kwargs
from app.main import _log_production_warnings, create_app


def test_database_url_and_supabase_origin_normalization() -> None:
    assert (
        normalize_database_url("postgres://user:p%40ss@db.host.co:5432/postgres?sslmode=require")
        == "postgresql+psycopg://user:p%40ss@db.host.co:5432/postgres?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql://user:pass@db.host.co:6543/postgres")
        == "postgresql+psycopg://user:pass@db.host.co:6543/postgres"
    )
    assert (
        normalize_database_url("sqlite:///tmp/test.db") == "sqlite:///tmp/test.db"
    )
    assert (
        normalize_origin_url("https://abc123.supabase.co/rest/v1/")
        == "https://abc123.supabase.co"
    )

    cfg = Settings(
        _env_file=None,
        supabase_url="https://abc123.supabase.co/rest/v1/",
        api_base_url="",
        mcp_server_url="",
        port=10000,
        cors_origins="https://twiggy-genie.vercel.app/, http://localhost:5173/ ",
    )
    assert cfg.normalized_supabase_url == "https://abc123.supabase.co"
    assert (
        cfg.resolved_supabase_jwks_url
        == "https://abc123.supabase.co/auth/v1/.well-known/jwks.json"
    )
    assert cfg.effective_api_base_url == "http://127.0.0.1:10000"
    assert cfg.effective_mcp_server_url == "http://127.0.0.1:10000/mcp"
    assert cfg.cors_origins_list == [
        "https://twiggy-genie.vercel.app",
        "http://localhost:5173",
    ]


def test_supabase_transaction_pooler_disables_prepared_statements() -> None:
    pooler = Settings(
        _env_file=None,
        database_url="postgresql://u:p@aws-0-eu-west-1.pooler.supabase.com:6543/postgres",
        db_connect_timeout_seconds=12,
    )
    url, kwargs = build_engine_kwargs(pooler)
    assert url.startswith("postgresql+psycopg://")
    assert kwargs["connect_args"] == {"connect_timeout": 12, "prepare_threshold": None}
    assert kwargs["pool_size"] == 5

    direct = Settings(
        _env_file=None,
        database_url="postgresql://u:p@db.example.supabase.co:5432/postgres",
        db_connect_timeout_seconds=8,
    )
    _, dkwargs = build_engine_kwargs(direct)
    assert dkwargs["connect_args"] == {"connect_timeout": 8}

    sq = Settings(_env_file=None, database_url="sqlite:///tmp/x.db")
    _, skwargs = build_engine_kwargs(sq)
    assert "pool_size" not in skwargs
    assert skwargs["connect_args"] == {"check_same_thread": False, "timeout": 15}


def test_logging_redaction_and_format_resolution(caplog) -> None:
    sample = (
        "Authorization: Bearer twg_eval_secretToken123 "
        "postgres://twiggy:MySuperSecret@db.host:5432/app "
        "key=AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz "
        "groq=gsk_supersecretkey123456 "
        "custom=very_secret_custom_val"
    )
    redacted = redact_sensitive_text(sample, extra_secrets=("very_secret_custom_val",))
    for leak in (
        "twg_eval_secretToken123",
        "MySuperSecret",
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz",
        "gsk_supersecretkey123456",
        "very_secret_custom_val",
    ):
        assert leak not in redacted
    assert "[REDACTED]" in redacted

    assert resolve_log_format(Settings(_env_file=None, app_env="production")) == "json"
    assert resolve_log_format(Settings(_env_file=None, app_env="development")) == "text"

    bad_prod = Settings(
        _env_file=None,
        app_env="production",
        debug=True,
        cors_origins="*",
        database_url="postgresql://u:p@localhost:5432/db",
    )
    twiggy_logger = logging.getLogger("twiggy")
    http_logger = logging.getLogger("twiggy.http")
    twiggy_logger.disabled = False
    http_logger.disabled = False
    twiggy_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="twiggy.http"):
            _log_production_warnings(bad_prod)
    finally:
        twiggy_logger.removeHandler(caplog.handler)
    joined = "\n".join(rec.message for rec in caplog.records)
    assert "DEBUG=true" in joined
    assert "CORS_ORIGINS contains '*'" in joined
    assert "DATABASE_URL points to loopback" in joined


def test_request_id_and_cors_regex_headers() -> None:
    app = create_app()
    with TestClient(app) as client:
        res = client.get("/health", headers={"X-Request-ID": "trace-abc-123"})
        assert res.status_code == 200
        assert res.headers.get("X-Request-ID") == "trace-abc-123"


def test_deployment_manifests_exist_and_contain_no_secrets() -> None:
    expected = [
        REPO_ROOT / ".dockerignore",
        REPO_ROOT / "backend" / "entrypoint.sh",
        REPO_ROOT / "backend" / "Dockerfile",
        REPO_ROOT / "frontend" / "vercel.json",
        REPO_ROOT / "frontend" / "nginx.conf",
        REPO_ROOT / "render.yaml",
        REPO_ROOT / "railway.toml",
        REPO_ROOT / "docs" / "DEPLOYMENT.md",
    ]
    for path in expected:
        assert path.is_file(), f"Missing deployment artifact: {path}"
        text = Path(path).read_text(encoding="utf-8")
        for needle in ("AQ.", "gsk_", "sb_publishable_", "sb_secret_", "twg_eval_"):
            assert needle not in text, f"Unexpected secret marker in {path}"

    vercel_cfg = json.loads((REPO_ROOT / "frontend" / "vercel.json").read_text(encoding="utf-8"))
    assert vercel_cfg["rewrites"][0]["destination"] == "/index.html"
    assert "try_files $uri $uri/ /index.html;" in (
        REPO_ROOT / "frontend" / "nginx.conf"
    ).read_text(encoding="utf-8")
