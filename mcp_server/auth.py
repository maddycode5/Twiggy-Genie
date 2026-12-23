"""Per-request Bearer authentication ASGI wrapper for the remote /mcp endpoint."""

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.auth.security import AuthError, resolve_authenticated_user
from app.core.config import Settings
from mcp_server.context import (
    MCPRequestContext,
    reset_mcp_request_context,
    set_mcp_request_context,
)


def _extract_bearer_token(headers: list[tuple[bytes, bytes]]) -> str | None:
    auth_value: str | None = None
    for raw_name, raw_val in headers:
        if raw_name.lower() == b"authorization":
            auth_value = raw_val.decode("latin-1").strip()
            break
    if not auth_value:
        return None
    parts = auth_value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


async def _send_json_error(
    send: Callable[..., Any],
    *,
    status_code: int,
    code: str,
    message: str,
) -> None:
    body = json.dumps({"error": code, "message": message}).encode("utf-8")
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
    ]
    if status_code == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class MCPAuthASGIApp:
    """ASGI wrapper authenticating every /mcp HTTP request with a Bearer token.

    Derives user identity exclusively from the verified token and stores it in a
    per-request ContextVar so concurrent callers can never leak state across users.
    """

    def __init__(
        self,
        inner_app: Any,
        *,
        session_factory_getter: Callable[[], sessionmaker[Session]],
        settings_getter: Callable[[], Settings],
    ) -> None:
        self._inner_app = inner_app
        self._session_factory_getter = session_factory_getter
        self._settings_getter = settings_getter

    def set_inner_app(self, inner_app: Any) -> None:
        """Swap the inner Streamable HTTP ASGI handler on fresh lifespan startup."""
        self._inner_app = inner_app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Any],
        send: Callable[..., Any],
    ) -> None:
        if scope.get("type") != "http":
            await self._inner_app(scope, receive, send)
            return

        token = _extract_bearer_token(scope.get("headers") or [])
        if token is None:
            await _send_json_error(
                send,
                status_code=401,
                code="missing_token",
                message="Authorization: Bearer <token> header is required for /mcp.",
            )
            return

        session_factory = self._session_factory_getter()
        settings = self._settings_getter()

        with session_factory() as db:
            try:
                identity = resolve_authenticated_user(token, db, settings)
            except AuthError as exc:
                await _send_json_error(
                    send,
                    status_code=exc.status_code,
                    code=exc.code,
                    message=exc.message,
                )
                return
            user_id = identity.user.id
            auth_method = identity.auth_method
            token_id = identity.token_id

        ctx_token = set_mcp_request_context(
            MCPRequestContext(
                user_id=user_id,
                auth_method=auth_method,
                session_factory=session_factory,
                settings=settings,
                token_id=token_id,
            )
        )
        try:
            await self._inner_app(scope, receive, send)
        finally:
            reset_mcp_request_context(ctx_token)
