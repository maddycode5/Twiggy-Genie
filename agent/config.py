"""Configuration for the Twiggy Genie LangGraph agent (strictly DB-free)."""

import os
from dataclasses import dataclass
from typing import Literal

LLMProvider = Literal["gemini", "groq"]


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class GenieAgentConfig:
    """Runtime settings for connecting the LangGraph agent to LLM and remote /mcp."""

    provider: LLMProvider = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    api_base_url: str = "http://localhost:8000"
    mcp_server_url: str = "http://localhost:8000/mcp"
    max_tool_steps: int = 8
    max_llm_retries: int = 3
    max_mcp_read_retries: int = 2
    request_timeout_seconds: float = 30.0
    high_value_threshold_inr: int = 2000
    # Gemini rate limiting & provider fallback settings
    gemini_max_rpm: int = 12
    gemini_max_tpm: int = 200_000
    gemini_min_request_interval: float = 5.0
    fallback_enabled: bool = True
    fallback_provider: LLMProvider = "groq"
    fallback_cooldown_seconds: float = 90.0
    eval_allow_fallback: bool = False

    @classmethod
    def from_env(cls) -> "GenieAgentConfig":
        """Build agent configuration from environment variables."""
        raw_provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
        provider: LLMProvider = "groq" if raw_provider == "groq" else "gemini"
        raw_fb_provider = os.getenv("LLM_FALLBACK_PROVIDER", "groq").strip().lower()
        fb_provider: LLMProvider = "gemini" if raw_fb_provider == "gemini" else "groq"
        return cls(
            provider=provider,
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
            groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
            groq_model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip(),
            api_base_url=os.getenv("API_BASE_URL", "http://localhost:8000").strip().rstrip("/"),
            mcp_server_url=os.getenv("MCP_SERVER_URL", "http://localhost:8000/mcp").strip(),
            max_tool_steps=max(1, int(os.getenv("AGENT_MAX_TOOL_STEPS", "8"))),
            max_llm_retries=max(0, int(os.getenv("LLM_MAX_RETRIES", "3"))),
            high_value_threshold_inr=int(os.getenv("HIGH_VALUE_ORDER_THRESHOLD_INR", "2000")),
            gemini_max_rpm=max(1, int(os.getenv("GEMINI_MAX_RPM", "12"))),
            gemini_max_tpm=max(1, int(os.getenv("GEMINI_MAX_TPM", "200000"))),
            gemini_min_request_interval=max(
                0.0,
                float(os.getenv("GEMINI_MIN_REQUEST_INTERVAL", "5")),
            ),
            fallback_enabled=_parse_bool(os.getenv("LLM_FALLBACK_ENABLED"), True),
            fallback_provider=fb_provider,
            fallback_cooldown_seconds=max(
                0.0,
                float(os.getenv("LLM_FALLBACK_COOLDOWN_SECONDS", "90")),
            ),
            eval_allow_fallback=_parse_bool(os.getenv("EVAL_ALLOW_FALLBACK"), False),
        )

    @property
    def active_model(self) -> str:
        return self.gemini_model if self.provider == "gemini" else self.groq_model

    @property
    def active_api_key(self) -> str:
        return self.gemini_api_key if self.provider == "gemini" else self.groq_api_key
