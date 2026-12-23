"""Per-request execution context shared between MCP auth middleware and tool handlers."""

from contextvars import ContextVar, Token
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.db.session import get_session_factory


@dataclass(frozen=True)
class MCPRequestContext:
    """Verified caller identity and runtime providers bound to a single MCP HTTP request."""

    user_id: UUID
    auth_method: str
    session_factory: sessionmaker[Session]
    settings: Settings
    token_id: UUID | None = None


_current_mcp_context: ContextVar[MCPRequestContext | None] = ContextVar(
    "twiggy_mcp_request_context",
    default=None,
)


def set_mcp_request_context(ctx: MCPRequestContext) -> Token[MCPRequestContext | None]:
    """Bind verified identity and runtime dependencies for the current async request."""
    return _current_mcp_context.set(ctx)


def reset_mcp_request_context(token: Token[MCPRequestContext | None]) -> None:
    """Restore previous request context when the request completes."""
    _current_mcp_context.reset(token)


def get_mcp_request_context() -> MCPRequestContext:
    """Return the authenticated MCP request context or fail closed if missing."""
    ctx = _current_mcp_context.get()
    if ctx is None:
        raise RuntimeError("Authenticated MCP request context is missing.")
    return ctx


def default_session_factory_provider() -> sessionmaker[Session]:
    return get_session_factory()


def default_settings_provider() -> Settings:
    return get_settings()
