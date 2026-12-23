"""Authenticated remote Streamable HTTP MCP client and profile loader (DB-free)."""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agent.constraints import strip_untrusted_fields
from agent.schemas import LLMToolSpec, UserPreferenceSummary, UserProfileView

# Only idempotent read tools may be automatically retried on transient transport failures.
IDEMPOTENT_READ_TOOLS: frozenset[str] = frozenset(
    {"search_restaurants", "get_menu", "view_cart", "track_order"}
)

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})


class AgentRemoteError(RuntimeError):
    """Raised when the remote Commerce API or MCP endpoint cannot be reached or rejects auth."""

    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class MCPCallResult:
    """Structured result returned from a single remote MCP tool call."""

    tool_name: str
    is_error: bool
    payload: dict[str, Any]
    error_code: str | None
    latency_ms: int


def _sanitise_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Strip caller-supplied user_id before forwarding arguments to /mcp."""
    return {k: v for k, v in arguments.items() if k != "user_id"}


def _parse_mcp_content(raw_result: Any) -> dict[str, Any]:
    content = getattr(raw_result, "content", None) or []
    if not content:
        structured = getattr(raw_result, "structuredContent", None)
        if isinstance(structured, dict):
            return strip_untrusted_fields(structured)
        return {}

    text = getattr(content[0], "text", "")
    if not isinstance(text, str) or not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"raw_text": text}
    if isinstance(parsed, dict):
        return strip_untrusted_fields(parsed)
    return {"value": strip_untrusted_fields(parsed)}


class TwiggyRemoteClient:
    """HTTP-only client talking exclusively to /api/profile and Streamable HTTP /mcp."""

    def __init__(
        self,
        *,
        api_base_url: str,
        mcp_server_url: str,
        bearer_token: str,
        timeout_seconds: float = 15.0,
        max_read_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_base_url = api_base_url.rstrip("/")
        self._mcp_server_url = mcp_server_url
        self._headers = {"Authorization": f"Bearer {bearer_token}"}
        self._timeout = timeout_seconds
        self._max_read_retries = max(0, max_read_retries)
        self._transport = transport

    def _make_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=self._headers,
            timeout=self._timeout,
            transport=self._transport,
        )

    async def load_profile(self) -> UserProfileView:
        """Load the authenticated user's profile over HTTP GET /api/profile."""
        url = f"{self._api_base_url}/api/profile"
        last_exc: Exception | None = None
        for attempt in range(self._max_read_retries + 1):
            try:
                async with self._make_http_client() as client:
                    response = await client.get(url)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self._max_read_retries:
                    await asyncio.sleep(0.15 * (2**attempt))
                    continue
                raise AgentRemoteError(
                    "PROFILE_UNREACHABLE",
                    "Unable to reach /api/profile.",
                ) from exc

            if response.status_code == 200:
                return UserProfileView.model_validate(response.json())
            if response.status_code in (401, 403):
                raise AgentRemoteError(
                    "UNAUTHORIZED",
                    "Authentication failed when loading user profile.",
                    status_code=response.status_code,
                )
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_read_retries:
                await asyncio.sleep(0.15 * (2**attempt))
                continue
            raise AgentRemoteError(
                "PROFILE_ERROR",
                f"Failed to load user profile (HTTP {response.status_code}).",
                status_code=response.status_code,
            )

        raise AgentRemoteError("PROFILE_UNREACHABLE", str(last_exc or "Profile load failed."))

    async def list_tools(self) -> list[LLMToolSpec]:
        """Discover live tool definitions from the authenticated remote /mcp server."""
        last_exc: Exception | None = None
        for attempt in range(self._max_read_retries + 1):
            try:
                async with self._make_http_client() as hc:
                    async with streamable_http_client(
                        self._mcp_server_url,
                        http_client=hc,
                    ) as (read_stream, write_stream, _):
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            listed = await session.list_tools()
                            return [
                                LLMToolSpec(
                                    name=tool.name,
                                    description=tool.description or "",
                                    input_schema=dict(tool.inputSchema or {}),
                                )
                                for tool in listed.tools
                            ]
            except Exception as exc:
                last_exc = exc
                if attempt < self._max_read_retries:
                    await asyncio.sleep(0.15 * (2**attempt))
                    continue
                raise AgentRemoteError(
                    "MCP_DISCOVERY_FAILED",
                    f"Unable to discover tools from remote MCP server: {type(exc).__name__}",
                ) from exc

        raise AgentRemoteError("MCP_DISCOVERY_FAILED", str(last_exc or "Discovery failed."))

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> MCPCallResult:
        """Invoke a single tool on the remote /mcp server with bounded read-only retries."""
        clean_args = _sanitise_arguments(arguments)
        attempts = (self._max_read_retries + 1) if tool_name in IDEMPOTENT_READ_TOOLS else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                async with self._make_http_client() as hc:
                    async with streamable_http_client(
                        self._mcp_server_url,
                        http_client=hc,
                    ) as (read_stream, write_stream, _):
                        async with ClientSession(read_stream, write_stream) as session:
                            await session.initialize()
                            raw = await session.call_tool(tool_name, clean_args)
                            latency_ms = int((time.perf_counter() - started) * 1000)
                            payload = _parse_mcp_content(raw)
                            is_error = bool(getattr(raw, "isError", False))
                            error_code = (
                                str(payload.get("code", "TOOL_ERROR")) if is_error else None
                            )
                            return MCPCallResult(
                                tool_name=tool_name,
                                is_error=is_error,
                                payload=payload,
                                error_code=error_code,
                                latency_ms=latency_ms,
                            )
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.15 * (2**attempt))
                    continue
                latency_ms = int((time.perf_counter() - started) * 1000)
                return MCPCallResult(
                    tool_name=tool_name,
                    is_error=True,
                    payload={
                        "ok": False,
                        "code": "MCP_TRANSPORT_ERROR",
                        "message": f"Remote MCP call failed ({type(exc).__name__}).",
                    },
                    error_code="MCP_TRANSPORT_ERROR",
                    latency_ms=latency_ms,
                )

        return MCPCallResult(
            tool_name=tool_name,
            is_error=True,
            payload={
                "ok": False,
                "code": "MCP_TRANSPORT_ERROR",
                "message": str(last_exc or "Remote MCP call failed."),
            },
            error_code="MCP_TRANSPORT_ERROR",
            latency_ms=0,
        )

    async def create_conversation(self, title: str = "New conversation") -> str:
        """Create a persistent conversation via POST /api/conversations."""
        url = f"{self._api_base_url}/api/conversations"
        async with self._make_http_client() as client:
            response = await client.post(url, json={"title": title, "state_json": {}})
        if response.status_code != 201:
            raise AgentRemoteError(
                "CONVERSATION_ERROR",
                f"Failed to create conversation (HTTP {response.status_code}).",
                status_code=response.status_code,
            )
        return str(response.json()["id"])

    async def load_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Load persisted conversation state and messages via GET /api/conversations/{id}."""
        url = f"{self._api_base_url}/api/conversations/{conversation_id}"
        async with self._make_http_client() as client:
            response = await client.get(url)
        if response.status_code != 200:
            raise AgentRemoteError(
                "CONVERSATION_ERROR",
                f"Failed to load conversation (HTTP {response.status_code}).",
                status_code=response.status_code,
            )
        return dict(response.json())

    async def save_conversation_state(
        self,
        conversation_id: str,
        state_json: dict[str, Any],
        *,
        title: str | None = None,
    ) -> None:
        """Persist updated LangGraph memory via PUT /api/conversations/{id}/state."""
        url = f"{self._api_base_url}/api/conversations/{conversation_id}/state"
        body: dict[str, Any] = {"state_json": state_json}
        if title is not None:
            body["title"] = title
        async with self._make_http_client() as client:
            response = await client.put(url, json=body)
        if response.status_code != 200:
            raise AgentRemoteError(
                "CONVERSATION_ERROR",
                f"Failed to save conversation state (HTTP {response.status_code}).",
                status_code=response.status_code,
            )

    async def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        *,
        tool_calls_json: list[dict[str, Any]] | None = None,
        metadata_json: dict[str, Any] | None = None,
    ) -> None:
        """Persist an ordered message via POST /api/conversations/{id}/messages."""
        url = f"{self._api_base_url}/api/conversations/{conversation_id}/messages"
        payload: dict[str, Any] = {
            "role": role,
            "content": content,
            "metadata_json": metadata_json or {},
        }
        if tool_calls_json is not None:
            payload["tool_calls_json"] = tool_calls_json
        async with self._make_http_client() as client:
            response = await client.post(url, json=payload)
        if response.status_code != 201:
            raise AgentRemoteError(
                "CONVERSATION_ERROR",
                f"Failed to append message (HTTP {response.status_code}).",
                status_code=response.status_code,
            )

    async def get_last_order(self) -> dict[str, Any] | None:
        """Fetch the caller's most recent order via GET /api/orders?limit=1."""
        url = f"{self._api_base_url}/api/orders"
        async with self._make_http_client() as client:
            response = await client.get(url, params={"limit": 1, "offset": 0})
        if response.status_code != 200:
            return None
        orders = response.json().get("orders") or []
        return dict(orders[0]) if orders else None

    async def load_preferences(self) -> UserPreferenceSummary:
        """Load learned order-history preferences via HTTP GET /api/profile/preferences."""
        url = f"{self._api_base_url}/api/profile/preferences"
        try:
            async with self._make_http_client() as client:
                response = await client.get(url)
        except (httpx.TimeoutException, httpx.TransportError):
            return UserPreferenceSummary()
        if response.status_code != 200:
            return UserPreferenceSummary()
        return UserPreferenceSummary.model_validate(response.json())
