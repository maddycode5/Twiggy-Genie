"""Structured logging setup with request IDs and automatic secret redaction."""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings

request_id_ctx: ContextVar[str] = ContextVar("twiggy_request_id", default="-")

_REDACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?bearer\s+)[^\s\"',;]+"),
    re.compile(r"(?i)(bearer\s+)[^\s\"',;]+"),
    re.compile(r"\btwg_eval_[A-Za-z0-9_-]+\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bAQ\.[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgsk_[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"(?i)(postgres(?:ql)?(?:\+psycopg)?://[^:/\s]+:)[^@\s]+(@)"),
)


def redact_sensitive_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub bearer tokens, API keys, and database credentials from log messages."""
    cleaned = text
    for secret in extra_secrets:
        if secret and len(secret) >= 8 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for idx, pattern in enumerate(_REDACTION_PATTERNS):
        if idx in (0, 1):
            cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
        elif idx == len(_REDACTION_PATTERNS) - 1:
            cleaned = pattern.sub(r"\1[REDACTED]\2", cleaned)
        else:
            cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


class _RequestContextAndRedactionFilter(logging.Filter):
    """Inject request_id and redact secrets on every emitted log record."""

    def __init__(self, extra_secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = extra_secrets

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get()
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        safe_message = redact_sensitive_text(rendered, self._extra_secrets)
        if safe_message != rendered:
            record.msg = safe_message
            record.args = ()
        if record.exc_info and record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text, self._extra_secrets)
        return True


class _JsonLogFormatter(logging.Formatter):
    """Compact single-line JSON log formatter for container stdout/log drains."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        for key in ("method", "path", "status_code", "latency_ms"):
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val
        if record.exc_info:
            payload["exc"] = redact_sensitive_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def resolve_log_format(settings: Settings) -> str:
    """Resolve effective log format: JSON in production when set to 'auto'."""
    raw = (settings.log_format or "auto").strip().lower()
    if raw in {"json", "text"}:
        return raw
    return "json" if settings.is_production else "text"


def configure_logging(settings: Settings) -> None:
    """Configure root and noisy library loggers idempotently."""
    level_name = (settings.log_level or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    extra_secrets = tuple(
        s
        for s in (
            settings.gemini_api_key,
            settings.groq_api_key,
            settings.supabase_jwt_secret,
            settings.supabase_service_role_key,
        )
        if s
    )

    handler = logging.StreamHandler()
    handler.addFilter(_RequestContextAndRedactionFilter(extra_secrets=extra_secrets))
    if resolve_log_format(settings) == "json":
        handler.setFormatter(_JsonLogFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-5s [%(name)s] [req=%(request_id)s] %(message)s"
            )
        )

    app_logger = logging.getLogger("twiggy")
    app_logger.handlers.clear()
    app_logger.addHandler(handler)
    app_logger.setLevel(level)
    app_logger.propagate = False

    # Prevent httpx/httpcore from logging Authorization headers at DEBUG/INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(max(level, logging.WARNING))
