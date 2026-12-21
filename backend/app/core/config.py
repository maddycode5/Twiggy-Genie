"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


def normalize_database_url(raw_url: str) -> str:
    """Normalise postgres:// and postgresql:// URLs to SQLAlchemy psycopg v3 dialect."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def normalize_origin_url(raw_url: str) -> str:
    """Return scheme://netloc origin without trailing paths (e.g. pasted /rest/v1/)."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return cleaned


class Settings(BaseSettings):
    """Typed environment settings for the Twiggy Genie backend."""

    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Twiggy Genie"
    app_env: str = "development"
    app_version: str = "0.1.0"
    debug: bool = True
    log_level: str = "INFO"
    log_format: str = "auto"

    backend_host: str = "0.0.0.0"
    backend_port: int = 8000
    port: int | None = None
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    cors_origin_regex: str = ""

    database_url: str = Field(
        default="postgresql+psycopg://twiggy:change_me_local_only@localhost:5432/twiggy_genie"
    )
    db_connect_timeout_seconds: int = 10
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 300
    db_disable_prepared_statements: bool = False

    # Authentication & Supabase Auth (Phase 3)
    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""
    supabase_jwt_secret: str = ""
    supabase_jwt_audience: str = "authenticated"
    supabase_jwks_url: str = ""
    eval_token_expire_minutes: int = 60

    # Commerce, ETA & Guardrails
    delivery_speed_kmh: float = 25.0
    confirmation_expiry_minutes: int = 5
    high_value_order_threshold_inr: int = 2000
    order_simulator_step_seconds: int = 15

    # Internal / external API & MCP URLs (blank defaults resolve to dynamic $PORT loopback)
    api_base_url: str = ""
    mcp_server_path: str = "/mcp"
    mcp_server_url: str = ""
    mcp_allowed_hosts: str = ""

    # LangGraph Agent & LLM Providers
    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    agent_max_tool_steps: int = 8
    gemini_max_rpm: int = 12
    gemini_max_tpm: int = 200_000
    gemini_min_request_interval: float = 5.0
    llm_max_retries: int = 3
    llm_fallback_enabled: bool = True
    llm_fallback_provider: str = "groq"
    llm_fallback_cooldown_seconds: float = 90.0
    eval_allow_fallback: bool = False
    dataset_dir: str = "./data/twiggy_genie_v1"

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def effective_port(self) -> int:
        return self.port if self.port is not None and self.port > 0 else self.backend_port

    @property
    def normalized_database_url(self) -> str:
        """Database URL guaranteed to use psycopg v3 dialect for PostgreSQL."""
        return normalize_database_url(self.database_url)

    @property
    def normalized_supabase_url(self) -> str:
        """Supabase project origin URL (strips pasted /rest/v1/ or trailing slash)."""
        return normalize_origin_url(self.supabase_url)

    @property
    def effective_api_base_url(self) -> str:
        """Configured API_BASE_URL or co-located dynamic-PORT loopback URL."""
        cleaned = self.api_base_url.strip().rstrip("/")
        if cleaned:
            return cleaned
        return f"http://127.0.0.1:{self.effective_port}"

    @property
    def effective_mcp_server_url(self) -> str:
        """Configured MCP_SERVER_URL or co-located dynamic-PORT /mcp URL."""
        cleaned = self.mcp_server_url.strip()
        if cleaned:
            return cleaned
        path = self.mcp_server_path if self.mcp_server_path.startswith("/") else (
            f"/{self.mcp_server_path}"
        )
        return f"http://127.0.0.1:{self.effective_port}{path}"

    @property
    def mcp_allowed_hosts_list(self) -> list[str]:
        """Parse optional comma-separated allowed Host headers for MCP DNS-rebinding checks."""
        return [host.strip() for host in self.mcp_allowed_hosts.split(",") if host.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins without trailing slashes."""
        return [
            origin.strip().rstrip("/")
            for origin in self.cors_origins.split(",")
            if origin.strip()
        ]

    @property
    def resolved_supabase_jwks_url(self) -> str:
        """Return explicit JWKS URL or default derived from normalized supabase_url origin."""
        if self.supabase_jwks_url:
            return self.supabase_jwks_url.strip()
        origin = self.normalized_supabase_url
        if origin:
            return f"{origin}/auth/v1/.well-known/jwks.json"
        return ""


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
