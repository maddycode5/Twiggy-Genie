"""Configurable Gemini and Groq tool-calling REST adapters.

Features:
- Centralized async + cross-process rate limiting on all outgoing Gemini calls
- Token-aware TPM throttling with post-response actual promptTokenCount reconciliation
- HTTP 429 Retry-After / Gemini RetryInfo parsing with bounded exponential backoff + jitter
- Immediate non-retry exit for exhausted daily quotas (RPD / PerDay)
- Optional automatic Groq fallback with configurable cooldown circuit breaker
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from uuid import uuid4

import httpx

from agent.config import GenieAgentConfig
from agent.rate_limiter import (
    AsyncRateLimiter,
    ProviderCooldown,
    estimate_input_tokens,
    get_shared_gemini_rate_limiter,
    get_shared_provider_cooldown,
)
from agent.schemas import LLMMessage, LLMResponse, LLMToolCall, LLMToolSpec, TokenUsage

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_RETRY_DELAY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*s\s*$", re.IGNORECASE)
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.IGNORECASE)
_TRY_AGAIN_IN_RE = re.compile(
    r"(?:try again in|resets? in|wait)\s+([0-9hms.\s]+)",
    re.IGNORECASE,
)
_DAILY_QUOTA_RE = re.compile(
    r"(?:per[\s_-]*day|requests[\s_-]*per[\s_-]*day|tokens[\s_-]*per[\s_-]*day|"
    r"daily[\s_-]*quota|daily[\s_-]*limit|\brpd\b|\btpd\b)",
    re.IGNORECASE,
)
_DEFAULT_MAX_INPUT_TOKENS: dict[str, int] = {
    "gemini": 120_000,
    "groq": 6_000,
}
_COMPACT_DISH_KEYS = (
    "id",
    "dish_id",
    "name",
    "restaurant_id",
    "restaurant_name",
    "price",
    "rating",
    "veg_type",
    "jain_friendly",
    "spice_level",
    "allergens",
    "is_available",
    "eta_minutes",
)
_COMPACT_REST_KEYS = ("id", "name", "city", "cuisine", "is_open", "rating")


class LLMError(RuntimeError):
    """Structured error raised when an LLM provider fails or exhausts quota."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "LLM_ERROR",
        status_code: int | None = None,
        is_rate_limit: bool = False,
        is_daily_quota: bool = False,
        retry_after_seconds: float | None = None,
        provider: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.is_rate_limit = is_rate_limit
        self.is_daily_quota = is_daily_quota
        self.retry_after_seconds = retry_after_seconds
        self.provider = provider


class LLMClient(Protocol):
    """Provider-neutral async tool-calling chat completion interface."""

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse: ...


def _safe_response_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def parse_retry_after_seconds(
    response: httpx.Response,
    *,
    max_seconds: float = 120.0,
) -> float | None:
    """Parse HTTP Retry-After header or Gemini google.rpc.RetryInfo retryDelay."""
    header_val = response.headers.get("retry-after") or response.headers.get("Retry-After")
    if header_val:
        stripped = header_val.strip()
        try:
            return max(0.0, min(max_seconds, float(stripped)))
        except ValueError:
            try:
                target_dt = parsedate_to_datetime(stripped)
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=UTC)
                delta = (target_dt - datetime.now(UTC)).total_seconds()
                return max(0.0, min(max_seconds, delta))
            except (TypeError, ValueError):
                pass

    data = _safe_response_json(response)
    err = data.get("error")
    if isinstance(err, dict):
        for detail in err.get("details") or []:
            if not isinstance(detail, dict):
                continue
            raw_delay = detail.get("retryDelay")
            if isinstance(raw_delay, str):
                match = _RETRY_DELAY_RE.match(raw_delay)
                if match:
                    return max(0.0, min(max_seconds, float(match.group(1))))
    return None


def is_daily_quota_error(response: httpx.Response) -> bool:
    """Return True when HTTP 429 indicates an exhausted daily quota (must NOT retry)."""
    if response.status_code != 429:
        return False
    data = _safe_response_json(response)
    chunks: list[str] = []
    err = data.get("error")
    if isinstance(err, dict):
        if isinstance(err.get("message"), str):
            chunks.append(err["message"])
        for detail in err.get("details") or []:
            if not isinstance(detail, dict):
                continue
            for v in detail.get("violations") or []:
                if isinstance(v, dict):
                    for key in ("quotaId", "quotaMetric", "description", "subject"):
                        val = v.get(key)
                        if isinstance(val, str):
                            chunks.append(val)
    if not chunks:
        try:
            chunks.append(response.text[:600])
        except Exception:
            return False
    combined = " ".join(chunks)
    return bool(_DAILY_QUOTA_RE.search(combined))


def compute_backoff_seconds(
    attempt: int,
    *,
    retry_after: float | None = None,
    base_seconds: float = 1.0,
    max_seconds: float = 60.0,
    jitter_fn: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute bounded exponential backoff with jitter honoring server Retry-After."""
    exp_delay = min(max_seconds, base_seconds * (2**attempt))
    jitter = max(0.0, jitter_fn(0.0, min(0.5, exp_delay * 0.25)))
    candidate = min(max_seconds, exp_delay + jitter)
    if retry_after is not None:
        return max(0.0, min(max_seconds, max(retry_after, candidate)))
    return candidate


def _resolve_ref(ref: str, defs: dict[str, Any]) -> dict[str, Any]:
    name = ref.rsplit("/", 1)[-1]
    target = defs.get(name)
    return dict(target) if isinstance(target, dict) else {}


def sanitize_schema_for_gemini(
    schema: dict[str, Any],
    *,
    defs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert Pydantic JSON Schema into Gemini functionDeclaration compatible schema."""
    root_defs = defs if defs is not None else dict(schema.get("$defs") or {})
    if "$ref" in schema and isinstance(schema["$ref"], str):
        resolved = _resolve_ref(schema["$ref"], root_defs)
        return sanitize_schema_for_gemini(resolved, defs=root_defs)

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        non_null = [
            opt
            for opt in schema["anyOf"]
            if isinstance(opt, dict) and opt.get("type") != "null"
        ]
        has_null = any(
            isinstance(opt, dict) and opt.get("type") == "null" for opt in schema["anyOf"]
        )
        if len(non_null) == 1:
            converted = sanitize_schema_for_gemini(non_null[0], defs=root_defs)
            if has_null:
                converted["nullable"] = True
            if "description" in schema and "description" not in converted:
                converted["description"] = schema["description"]
            return converted
        if non_null:
            converted = sanitize_schema_for_gemini(non_null[0], defs=root_defs)
            if has_null:
                converted["nullable"] = True
            return converted

    out: dict[str, Any] = {}
    for key in ("type", "description", "enum"):
        if key in schema:
            out[key] = schema[key]

    if "properties" in schema and isinstance(schema["properties"], dict):
        out["properties"] = {
            prop: sanitize_schema_for_gemini(prop_schema, defs=root_defs)
            for prop, prop_schema in schema["properties"].items()
            if isinstance(prop_schema, dict)
        }
    if "required" in schema and isinstance(schema["required"], list):
        out["required"] = list(schema["required"])
    if "items" in schema and isinstance(schema["items"], dict):
        out["items"] = sanitize_schema_for_gemini(schema["items"], defs=root_defs)

    if "type" not in out and "properties" in out:
        out["type"] = "object"
    return out


def parse_duration_seconds(raw: str | None) -> float | None:
    """Parse durations like '2h15m30s', '17.5s', '1500ms', or plain numeric seconds."""
    if not raw or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    matches = _DURATION_TOKEN_RE.findall(stripped)
    if not matches:
        return None
    total = 0.0
    for val_str, unit in matches:
        val = float(val_str)
        u = unit.lower()
        if u == "h":
            total += val * 3600.0
        elif u == "m":
            total += val * 60.0
        elif u == "ms":
            total += val / 1000.0
        else:
            total += val
    return total if total > 0.0 else None


def parse_provider_reset_seconds(
    response: httpx.Response,
    *,
    max_seconds: float = 86_400.0,
) -> float | None:
    """Extract provider reset window from headers or error body (for daily quota cooldown)."""
    for h_name in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        val = response.headers.get(h_name)
        parsed = parse_duration_seconds(val)
        if parsed is not None and parsed > 0.0:
            return min(max_seconds, parsed)

    ra = parse_retry_after_seconds(response, max_seconds=max_seconds)
    if ra is not None and ra > 0.0:
        return ra

    data = _safe_response_json(response)
    err = data.get("error")
    msg = err.get("message") if isinstance(err, dict) else ""
    if isinstance(msg, str) and msg:
        m = _TRY_AGAIN_IN_RE.search(msg)
        if m:
            parsed = parse_duration_seconds(m.group(1))
            if parsed is not None and parsed > 0.0:
                return min(max_seconds, parsed)
    return None


def _compact_dish_obj(dish: dict[str, Any]) -> dict[str, Any]:
    out = {k: dish[k] for k in _COMPACT_DISH_KEYS if k in dish}
    rest = dish.get("restaurant")
    if isinstance(rest, dict):
        if "restaurant_id" not in out and rest.get("id"):
            out["restaurant_id"] = rest["id"]
        if "restaurant_name" not in out and rest.get("name"):
            out["restaurant_name"] = rest["name"]
        for rk in ("city", "cuisine", "is_open"):
            if rk in rest:
                out[rk] = rest[rk]
    return out


def compact_tool_payload_for_llm(
    raw_content: str,
    *,
    max_items: int = 10,
    aggressive: bool = False,
) -> str:
    """Compact bulky MCP tool JSON before sending to LLM while preserving safety fields."""
    if not raw_content:
        return raw_content
    try:
        data = json.loads(raw_content)
    except ValueError:
        return raw_content[:1200] if aggressive and len(raw_content) > 1200 else raw_content
    if not isinstance(data, dict):
        return raw_content

    if "dishes" in data and isinstance(data["dishes"], list):
        compact: dict[str, Any] = {}
        if "total_dishes" in data:
            compact["total_dishes"] = data["total_dishes"]
        if isinstance(data.get("restaurant"), dict):
            compact["restaurant"] = {
                k: data["restaurant"][k]
                for k in _COMPACT_REST_KEYS
                if k in data["restaurant"]
            }
        cap = min(max_items, 5) if aggressive else max_items
        raw_dishes = [d for d in data["dishes"] if isinstance(d, dict)]
        compact["dishes"] = [_compact_dish_obj(d) for d in raw_dishes[:cap]]
        if len(raw_dishes) > cap:
            compact["truncated"] = True
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))

    if "items" in data and isinstance(data["items"], list):
        compact = {k: v for k, v in data.items() if k != "restaurant"}
        if isinstance(data.get("restaurant"), dict):
            compact["restaurant"] = {
                k: data["restaurant"][k]
                for k in _COMPACT_REST_KEYS
                if k in data["restaurant"]
            }
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))

    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _compact_tools_for_provider(
    tools: list[LLMToolSpec] | None,
    *,
    aggressive: bool,
) -> list[LLMToolSpec] | None:
    if not tools or not aggressive:
        return tools
    shortened: list[LLMToolSpec] = []
    for t in tools:
        first_sentence = t.description.split(".", 1)[0].strip()
        short_desc = (first_sentence + ".") if first_sentence else t.description
        shortened.append(
            LLMToolSpec(
                name=t.name,
                description=short_desc[:140],
                input_schema=t.input_schema,
            )
        )
    return shortened


def compact_messages_for_provider(
    messages: list[LLMMessage],
    tools: list[LLMToolSpec] | None,
    *,
    max_input_tokens: int,
    aggressive: bool = False,
) -> tuple[list[LLMMessage], list[LLMToolSpec] | None]:
    """Bound request context safely while keeping system safety rules & latest turn intact."""
    system_msgs = [m for m in messages if m.role == "system"]
    non_system = [m for m in messages if m.role != "system"]

    # Always compact verbose MCP catalogue JSON inside tool messages.
    compacted_non_sys = [
        m.model_copy(
            update={
                "content": compact_tool_payload_for_llm(
                    m.content,
                    max_items=5 if aggressive else 10,
                    aggressive=aggressive,
                )
            }
        )
        if m.role == "tool"
        else m
        for m in non_system
    ]
    eff_tools = _compact_tools_for_provider(tools, aggressive=aggressive)

    def _approx_tokens(msgs: list[LLMMessage], tspecs: list[LLMToolSpec] | None) -> int:
        payload = {
            "m": [m.model_dump(mode="json") for m in msgs],
            "t": [t.model_dump(mode="json") for t in (tspecs or [])],
        }
        return estimate_input_tokens(payload)

    combined = [*system_msgs, *compacted_non_sys]
    if _approx_tokens(combined, eff_tools) <= max_input_tokens and not aggressive:
        return combined, eff_tools

    # Tighten tool descriptions first without removing schema contracts.
    eff_tools = _compact_tools_for_provider(tools, aggressive=True)
    # Trim oldest non-system history pairs while preserving the latest user request & tool tail.
    kept = list(compacted_non_sys)
    while len(kept) > 1 and _approx_tokens([*system_msgs, *kept], eff_tools) > max_input_tokens:
        # Never drop the very last message; drop oldest message (plus its orphan tool outputs).
        dropped = kept.pop(0)
        if dropped.role == "assistant" and dropped.tool_calls:
            dropped_ids = {tc.id for tc in dropped.tool_calls}
            while kept and kept[0].role == "tool" and kept[0].tool_call_id in dropped_ids:
                kept.pop(0)
        while kept and kept[0].role == "tool":
            kept.pop(0)

    # Also drop aggressively down to last 2 non-system messages if explicitly aggressive.
    if aggressive and len(kept) > 2:
        tail_idx = max(0, len(kept) - 2)
        while tail_idx > 0 and kept[tail_idx].role == "tool":
            tail_idx -= 1
        kept = kept[tail_idx:]

    return [*system_msgs, *kept], eff_tools


class GeminiToolCallingClient:
    """Async REST client for Gemini generateContent with shared rate limiting & retries."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-2.5-flash",
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        max_input_tokens: int = _DEFAULT_MAX_INPUT_TOKENS["gemini"],
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._transport = transport
        self._rate_limiter = rate_limiter
        self._base_backoff = max(0.0, float(base_backoff_seconds))
        self._max_backoff = max(0.0, float(max_backoff_seconds))
        self._max_input_tokens = max(512, int(max_input_tokens))
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    def _build_payload(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None,
        *,
        response_json: bool,
    ) -> dict[str, Any]:
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == "system":
                system_parts.append({"text": msg.content})
            elif msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    fc_part: dict[str, Any] = {
                        "functionCall": {"name": tc.name, "args": tc.arguments}
                    }
                    if tc.thought_signature:
                        fc_part["thoughtSignature"] = tc.thought_signature
                    parts.append(fc_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif msg.role == "tool":
                try:
                    parsed = json.loads(msg.content) if msg.content else {}
                except ValueError:
                    parsed = {"result": msg.content}
                if not isinstance(parsed, dict):
                    parsed = {"result": parsed}
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": msg.tool_name or "tool",
                                    "response": parsed,
                                }
                            }
                        ],
                    }
                )

        payload: dict[str, Any] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": sanitize_schema_for_gemini(t.input_schema),
                        }
                        for t in tools
                    ]
                }
            ]
        if response_json:
            payload["generationConfig"] = {"responseMimeType": "application/json"}
        return payload

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        if not self._api_key:
            raise LLMError(
                "GEMINI_API_KEY is not configured.",
                code="MISSING_API_KEY",
                provider="gemini",
            )

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self._model}:generateContent"
        )
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        eff_msgs, eff_tools = compact_messages_for_provider(
            messages,
            tools,
            max_input_tokens=self._max_input_tokens,
            aggressive=False,
        )
        payload = self._build_payload(eff_msgs, eff_tools, response_json=response_json)
        est_tokens = estimate_input_tokens(payload)
        compacted_413_once = False

        last_err = ""
        last_status: int | None = None
        last_retry_after: float | None = None

        for attempt in range(self._max_retries + 1):
            reservation = None
            if self._rate_limiter is not None:
                reservation = await self._rate_limiter.acquire(est_tokens)

            try:
                async with httpx.AsyncClient(
                    timeout=self._timeout,
                    transport=self._transport,
                ) as client:
                    response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = type(exc).__name__
                last_status = None
                if attempt < self._max_retries:
                    delay = compute_backoff_seconds(
                        attempt,
                        base_seconds=self._base_backoff,
                        max_seconds=self._max_backoff,
                        jitter_fn=self._jitter,
                    )
                    if self._rate_limiter is not None:
                        await self._rate_limiter.apply_server_backoff(delay)
                    else:
                        await self._sleep(delay)
                    continue
                raise LLMError(
                    f"Gemini request failed after retries ({last_err}).",
                    code="TRANSPORT_ERROR",
                    provider="gemini",
                ) from exc

            if response.status_code == 413:
                if not compacted_413_once:
                    compacted_413_once = True
                    new_msgs, new_tools = compact_messages_for_provider(
                        messages,
                        tools,
                        max_input_tokens=max(512, est_tokens // 2),
                        aggressive=True,
                    )
                    new_payload = self._build_payload(
                        new_msgs,
                        new_tools,
                        response_json=response_json,
                    )
                    new_tokens = estimate_input_tokens(new_payload)
                    if new_tokens < est_tokens:
                        logger.warning(
                            "Gemini HTTP 413; compacting payload (%d -> %d est tokens) once.",
                            est_tokens,
                            new_tokens,
                        )
                        payload = new_payload
                        est_tokens = new_tokens
                        continue
                raise LLMError(
                    "Gemini request payload too large (HTTP 413).",
                    code="HTTP_413",
                    status_code=413,
                    provider="gemini",
                )

            if response.status_code == 429:
                retry_after = parse_provider_reset_seconds(response, max_seconds=86_400.0)
                last_retry_after = retry_after
                last_status = 429
                if is_daily_quota_error(response):
                    logger.warning("Gemini daily quota exhausted; skipping retries.")
                    raise LLMError(
                        "Gemini daily quota exhausted (HTTP 429).",
                        code="DAILY_QUOTA_EXHAUSTED",
                        status_code=429,
                        is_rate_limit=True,
                        is_daily_quota=True,
                        retry_after_seconds=retry_after,
                        provider="gemini",
                    )
                last_err = "HTTP 429"
                if attempt < self._max_retries:
                    delay = compute_backoff_seconds(
                        attempt,
                        retry_after=retry_after,
                        base_seconds=self._base_backoff,
                        max_seconds=self._max_backoff,
                        jitter_fn=self._jitter,
                    )
                    logger.warning(
                        "Gemini HTTP 429 on attempt %d/%d; backing off %.2fs.",
                        attempt + 1,
                        self._max_retries + 1,
                        delay,
                    )
                    if self._rate_limiter is not None:
                        await self._rate_limiter.apply_server_backoff(delay)
                    else:
                        await self._sleep(delay)
                    continue
                raise LLMError(
                    f"Gemini rate limit exceeded after {self._max_retries + 1} attempts "
                    "(HTTP 429).",
                    code="RATE_LIMIT_EXCEEDED",
                    status_code=429,
                    is_rate_limit=True,
                    is_daily_quota=False,
                    retry_after_seconds=retry_after,
                    provider="gemini",
                )

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                retry_after = parse_retry_after_seconds(response, max_seconds=self._max_backoff)
                last_status = response.status_code
                last_err = f"HTTP {response.status_code}"
                delay = compute_backoff_seconds(
                    attempt,
                    retry_after=retry_after,
                    base_seconds=self._base_backoff,
                    max_seconds=self._max_backoff,
                    jitter_fn=self._jitter,
                )
                if self._rate_limiter is not None:
                    await self._rate_limiter.apply_server_backoff(delay)
                else:
                    await self._sleep(delay)
                continue

            if response.status_code >= 400:
                raise LLMError(
                    f"Gemini API error (HTTP {response.status_code}).",
                    code=f"HTTP_{response.status_code}",
                    status_code=response.status_code,
                    provider="gemini",
                )

            data = response.json()
            candidates = data.get("candidates") or []
            parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
            texts: list[str] = []
            tool_calls: list[LLMToolCall] = []
            for part in parts:
                if "text" in part and isinstance(part["text"], str):
                    texts.append(part["text"])
                if "functionCall" in part and isinstance(part["functionCall"], dict):
                    fc = part["functionCall"]
                    sig = part.get("thoughtSignature")
                    tool_calls.append(
                        LLMToolCall(
                            id=f"call_{uuid4().hex[:12]}",
                            name=str(fc.get("name", "")),
                            arguments=dict(fc.get("args") or {}),
                            thought_signature=sig if isinstance(sig, str) and sig else None,
                        )
                    )
            meta = data.get("usageMetadata") or {}
            usage = TokenUsage(
                prompt_tokens=int(meta.get("promptTokenCount") or 0),
                completion_tokens=int(meta.get("candidatesTokenCount") or 0),
                total_tokens=int(meta.get("totalTokenCount") or 0),
            )
            if (
                self._rate_limiter is not None
                and reservation is not None
                and usage.prompt_tokens > 0
            ):
                await self._rate_limiter.record_actual_tokens(reservation, usage.prompt_tokens)
            return LLMResponse(
                text="\n".join(texts).strip(),
                tool_calls=tool_calls,
                usage=usage,
                provider="gemini",
                model=self._model,
            )

        raise LLMError(
            f"Gemini request failed ({last_err}).",
            code="RATE_LIMIT_EXCEEDED" if last_status == 429 else "LLM_ERROR",
            status_code=last_status,
            is_rate_limit=last_status == 429,
            retry_after_seconds=last_retry_after,
            provider="gemini",
        )


class GroqToolCallingClient:
    """Async REST client for Groq OpenAI-compatible chat completions with tool calling."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "llama-3.3-70b-versatile",
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        base_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 30.0,
        max_input_tokens: int = _DEFAULT_MAX_INPUT_TOKENS["groq"],
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._transport = transport
        self._base_backoff = max(0.0, float(base_backoff_seconds))
        self._max_backoff = max(0.0, float(max_backoff_seconds))
        self._max_input_tokens = max(512, int(max_input_tokens))
        self._sleep = sleep_fn
        self._jitter = jitter_fn

    def _build_payload(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None,
        *,
        response_json: bool,
    ) -> dict[str, Any]:
        api_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "assistant" and msg.tool_calls:
                api_messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            elif msg.role == "tool":
                api_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "call_unknown",
                        "content": msg.content,
                    }
                )
            else:
                api_messages.append({"role": msg.role, "content": msg.content})

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": api_messages,
            "temperature": 0.0,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ]
            payload["tool_choice"] = "auto"
        if response_json:
            payload["response_format"] = {"type": "json_object"}
        return payload

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        if not self._api_key:
            raise LLMError(
                "GROQ_API_KEY is not configured.",
                code="MISSING_API_KEY",
                provider="groq",
            )

        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        eff_msgs, eff_tools = compact_messages_for_provider(
            messages,
            tools,
            max_input_tokens=self._max_input_tokens,
            aggressive=False,
        )
        payload = self._build_payload(eff_msgs, eff_tools, response_json=response_json)
        est_tokens = estimate_input_tokens(payload)
        compacted_413_once = False

        last_err = ""
        for attempt in range(self._max_retries + 1):
            try:
                async with httpx.AsyncClient(
                    timeout=self._timeout,
                    transport=self._transport,
                ) as client:
                    response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = type(exc).__name__
                if attempt < self._max_retries:
                    delay = compute_backoff_seconds(
                        attempt,
                        base_seconds=self._base_backoff,
                        max_seconds=self._max_backoff,
                        jitter_fn=self._jitter,
                    )
                    await self._sleep(delay)
                    continue
                raise LLMError(
                    f"Groq request failed after retries ({last_err}).",
                    code="TRANSPORT_ERROR",
                    provider="groq",
                ) from exc

            if response.status_code == 413:
                if not compacted_413_once:
                    compacted_413_once = True
                    new_msgs, new_tools = compact_messages_for_provider(
                        messages,
                        tools,
                        max_input_tokens=max(512, est_tokens // 2),
                        aggressive=True,
                    )
                    new_payload = self._build_payload(
                        new_msgs,
                        new_tools,
                        response_json=response_json,
                    )
                    new_tokens = estimate_input_tokens(new_payload)
                    if new_tokens < est_tokens:
                        logger.warning(
                            "Groq HTTP 413; compacting payload (%d -> %d est tokens) once.",
                            est_tokens,
                            new_tokens,
                        )
                        payload = new_payload
                        est_tokens = new_tokens
                        continue
                raise LLMError(
                    "Groq request payload too large (HTTP 413).",
                    code="HTTP_413",
                    status_code=413,
                    provider="groq",
                )

            if response.status_code == 429:
                retry_after = parse_provider_reset_seconds(response, max_seconds=86_400.0)
                if is_daily_quota_error(response):
                    raise LLMError(
                        "Groq daily quota exhausted (HTTP 429).",
                        code="DAILY_QUOTA_EXHAUSTED",
                        status_code=429,
                        is_rate_limit=True,
                        is_daily_quota=True,
                        retry_after_seconds=retry_after,
                        provider="groq",
                    )
                last_err = "HTTP 429"
                if attempt < self._max_retries:
                    delay = compute_backoff_seconds(
                        attempt,
                        retry_after=retry_after,
                        base_seconds=self._base_backoff,
                        max_seconds=self._max_backoff,
                        jitter_fn=self._jitter,
                    )
                    await self._sleep(delay)
                    continue
                raise LLMError(
                    "Groq rate limit exceeded (HTTP 429).",
                    code="RATE_LIMIT_EXCEEDED",
                    status_code=429,
                    is_rate_limit=True,
                    retry_after_seconds=retry_after,
                    provider="groq",
                )

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                retry_after = parse_retry_after_seconds(response, max_seconds=self._max_backoff)
                last_err = f"HTTP {response.status_code}"
                delay = compute_backoff_seconds(
                    attempt,
                    retry_after=retry_after,
                    base_seconds=self._base_backoff,
                    max_seconds=self._max_backoff,
                    jitter_fn=self._jitter,
                )
                await self._sleep(delay)
                continue

            if response.status_code >= 400:
                raise LLMError(
                    f"Groq API error (HTTP {response.status_code}).",
                    code=f"HTTP_{response.status_code}",
                    status_code=response.status_code,
                    provider="groq",
                )

            data = response.json()
            choices = data.get("choices") or []
            message = choices[0].get("message") or {} if choices else {}
            tool_calls: list[LLMToolCall] = []
            for tc in message.get("tool_calls") or []:
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except ValueError:
                    parsed_args = {}
                tool_calls.append(
                    LLMToolCall(
                        id=str(tc.get("id") or f"call_{uuid4().hex[:12]}"),
                        name=str(fn.get("name", "")),
                        arguments=parsed_args if isinstance(parsed_args, dict) else {},
                    )
                )
            usage_raw = data.get("usage") or {}
            usage = TokenUsage(
                prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                total_tokens=int(usage_raw.get("total_tokens") or 0),
            )
            return LLMResponse(
                text=str(message.get("content") or "").strip(),
                tool_calls=tool_calls,
                usage=usage,
                provider="groq",
                model=self._model,
            )

        raise LLMError(f"Groq request failed ({last_err}).", provider="groq")


class FallbackLLMClient:
    """Automatic provider-fallback wrapper with separate provider cooldown breakers."""

    def __init__(
        self,
        *,
        primary: LLMClient,
        fallback: LLMClient,
        primary_name: str = "gemini",
        fallback_name: str = "groq",
        cooldown: ProviderCooldown,
        fallback_cooldown: ProviderCooldown | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._primary_name = primary_name
        self._fallback_name = fallback_name
        self._cooldown = cooldown
        self._fallback_cooldown = fallback_cooldown or ProviderCooldown(
            provider_name=fallback_name,
            cooldown_seconds=cooldown.cooldown_seconds,
        )

    async def _invoke_fallback(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None,
        *,
        response_json: bool,
    ) -> LLMResponse:
        if self._fallback_cooldown.is_in_cooldown():
            both_daily = (
                self._cooldown.is_daily_exhausted()
                and self._fallback_cooldown.is_daily_exhausted()
            )
            raise LLMError(
                f"Both {self._primary_name} and {self._fallback_name} are currently unavailable "
                "or in quota cooldown.",
                code="ALL_PROVIDERS_UNAVAILABLE",
                status_code=429,
                is_rate_limit=True,
                is_daily_quota=both_daily,
                provider="both",
            )
        try:
            resp = await self._fallback.complete(
                messages,
                tools=tools,
                response_json=response_json,
            )
            return resp.model_copy(update={"fallback_used": True})
        except LLMError as fb_exc:
            # Never disable a healthy provider because of a single oversized HTTP 413 payload.
            if fb_exc.status_code != 413:
                dur = self._fallback_cooldown.trip(
                    seconds=(
                        None
                        if fb_exc.is_daily_quota
                        else max(
                            self._fallback_cooldown.cooldown_seconds,
                            fb_exc.retry_after_seconds or 0.0,
                        )
                    ),
                    daily_quota=fb_exc.is_daily_quota,
                    reset_after_seconds=fb_exc.retry_after_seconds,
                )
                logger.warning(
                    "Fallback provider %s failed (%s); tripped %.0fs cooldown (daily=%s).",
                    self._fallback_name,
                    fb_exc.code,
                    dur,
                    fb_exc.is_daily_quota,
                )
            raise

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[LLMToolSpec] | None = None,
        *,
        response_json: bool = False,
    ) -> LLMResponse:
        if self._cooldown.is_in_cooldown():
            rem = self._cooldown.remaining_seconds()
            logger.warning(
                "Primary provider %s in cooldown (%.1fs remaining); routing to %s.",
                self._primary_name,
                rem,
                self._fallback_name,
            )
            return await self._invoke_fallback(
                messages,
                tools,
                response_json=response_json,
            )

        try:
            return await self._primary.complete(
                messages,
                tools=tools,
                response_json=response_json,
            )
        except LLMError as exc:
            if exc.status_code != 413:
                dur = self._cooldown.trip(
                    seconds=(
                        None
                        if exc.is_daily_quota
                        else max(
                            self._cooldown.cooldown_seconds,
                            exc.retry_after_seconds or 0.0,
                        )
                    ),
                    daily_quota=exc.is_daily_quota,
                    reset_after_seconds=exc.retry_after_seconds,
                )
                logger.warning(
                    "Primary provider %s failed (%s); tripped %.0fs cooldown (daily=%s), "
                    "falling back to %s.",
                    self._primary_name,
                    exc.code,
                    dur,
                    exc.is_daily_quota,
                    self._fallback_name,
                )
            return await self._invoke_fallback(
                messages,
                tools,
                response_json=response_json,
            )


def _build_single_client(
    provider: str,
    config: GenieAgentConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    rate_limiter: AsyncRateLimiter | None = None,
) -> LLMClient:
    if provider == "groq":
        return GroqToolCallingClient(
            api_key=config.groq_api_key,
            model=config.groq_model,
            timeout_seconds=config.request_timeout_seconds,
            max_retries=config.max_llm_retries,
            transport=transport,
        )
    shared_limiter = rate_limiter or get_shared_gemini_rate_limiter(
        max_rpm=config.gemini_max_rpm,
        max_tpm=config.gemini_max_tpm,
        min_interval_seconds=config.gemini_min_request_interval,
    )
    return GeminiToolCallingClient(
        api_key=config.gemini_api_key,
        model=config.gemini_model,
        timeout_seconds=config.request_timeout_seconds,
        max_retries=config.max_llm_retries,
        transport=transport,
        rate_limiter=shared_limiter,
    )


def create_llm_client(
    config: GenieAgentConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    allow_fallback: bool | None = None,
    rate_limiter: AsyncRateLimiter | None = None,
    cooldown: ProviderCooldown | None = None,
) -> LLMClient:
    """Instantiate configured LLM client with shared limiter and optional Groq fallback."""
    primary = _build_single_client(
        config.provider,
        config,
        transport=transport,
        rate_limiter=rate_limiter,
    )
    use_fallback = config.fallback_enabled if allow_fallback is None else bool(allow_fallback)
    fb_provider = config.fallback_provider
    fb_key = config.gemini_api_key if fb_provider == "gemini" else config.groq_api_key
    if not use_fallback or fb_provider == config.provider or not fb_key:
        return primary

    fallback = _build_single_client(
        fb_provider,
        config,
        transport=transport,
        rate_limiter=rate_limiter,
    )
    breaker = cooldown or get_shared_provider_cooldown(
        provider_name=config.provider,
        cooldown_seconds=config.fallback_cooldown_seconds,
    )
    fb_breaker = get_shared_provider_cooldown(
        provider_name=fb_provider,
        cooldown_seconds=config.fallback_cooldown_seconds,
    )
    return FallbackLLMClient(
        primary=primary,
        fallback=fallback,
        primary_name=config.provider,
        fallback_name=fb_provider,
        cooldown=breaker,
        fallback_cooldown=fb_breaker,
    )
