"""Centralized async + cross-process rate limiter and provider cooldown manager (DB-free).

Enforces conservative Gemini API pacing at the actual outgoing HTTP request level:
- Minimum interval between outgoing requests (default 5.0 s)
- Sliding 60 s RPM cap (default 12 requests/min)
- Sliding 60 s TPM cap (default 200,000 input tokens/min)
- Shared server-dictated backoff (Retry-After / RetryInfo) across concurrent tasks & processes
- Provider cooldown circuit breaker for automatic Groq fallback
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

_WINDOW_SECONDS = 60.0
_LOCK_POLL_SECONDS = 0.01
_LOCK_TIMEOUT_SECONDS = 10.0

if os.name == "nt":
    import msvcrt

    @contextmanager
    def _file_lock(lock_path: Path) -> Iterator[None]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring rate-limiter lock: {lock_path}"
                        ) from None
                    time.sleep(_LOCK_POLL_SECONDS)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
else:
    import fcntl

    @contextmanager
    def _file_lock(lock_path: Path) -> Iterator[None]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def estimate_input_tokens(payload: dict[str, Any]) -> int:
    """Conservatively estimate request input tokens from serialized JSON payload."""
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        raw = str(payload)
    # ~4 chars per token is a standard conservative estimate for English + JSON schemas.
    return max(1, (len(raw) + 3) // 4)


def _default_state_path(scope_key: str) -> Path:
    digest = hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"twiggy_genie_rl_{digest}.json"


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"events": [], "next_allowed_wall": 0.0, "daily_exhausted_until_wall": 0.0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"events": [], "next_allowed_wall": 0.0, "daily_exhausted_until_wall": 0.0}
        events = data.get("events")
        return {
            "events": list(events) if isinstance(events, list) else [],
            "next_allowed_wall": float(data.get("next_allowed_wall") or 0.0),
            "daily_exhausted_until_wall": float(data.get("daily_exhausted_until_wall") or 0.0),
        }
    except (OSError, ValueError, TypeError):
        return {"events": [], "next_allowed_wall": 0.0, "daily_exhausted_until_wall": 0.0}


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{os.getpid()}.{uuid4().hex[:6]}.tmp")
    tmp_path.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp_path, path)


@dataclass(frozen=True)
class TokenReservation:
    """Tracks one reserved outgoing request slot for post-response TPM reconciliation."""

    reservation_id: str
    scheduled_wall: float
    scheduled_mono: float
    estimated_tokens: int


class AsyncRateLimiter:
    """Async + cross-process sliding-window RPM, TPM, and min-interval rate limiter."""

    def __init__(
        self,
        *,
        max_rpm: int = 12,
        max_tpm: int = 200_000,
        min_interval_seconds: float = 5.0,
        state_path: Path | None = None,
        scope_key: str = "gemini_default",
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.max_rpm = max(1, int(max_rpm))
        self.max_tpm = max(1, int(max_tpm))
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._state_path = state_path or _default_state_path(scope_key)
        self._lock_path = self._state_path.with_suffix(".lock")
        self._wall = wall_clock
        self._mono = mono_clock
        self._sleep = sleep_fn
        self._locks: dict[int, asyncio.Lock] = {}
        self._local_last_mono: float = 0.0
        self._local_backoff_mono: float = 0.0
        self._local_events: list[tuple[str, float, int]] = []  # (id, mono_ts, tokens)

    def _get_loop_lock(self) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        lock = self._locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop_id] = lock
        return lock

    def _prune_local(self, now_mono: float) -> None:
        cutoff = now_mono - _WINDOW_SECONDS
        self._local_events = [ev for ev in self._local_events if ev[1] > cutoff]

    def _compute_slot_wall(
        self,
        events: list[dict[str, Any]],
        next_allowed_wall: float,
        now_wall: float,
        est_tokens: int,
    ) -> float:
        slot = max(now_wall, next_allowed_wall)
        # Recompute until slot satisfies min-interval, RPM, and TPM simultaneously.
        for _ in range(128):
            cutoff = slot - _WINDOW_SECONDS
            active = [ev for ev in events if float(ev.get("ts", 0.0)) > cutoff]
            active.sort(key=lambda ev: float(ev.get("ts", 0.0)))

            # Check RPM cap
            if len(active) >= self.max_rpm:
                earliest_expire = float(active[len(active) - self.max_rpm]["ts"]) + _WINDOW_SECONDS
                if earliest_expire > slot:
                    slot = earliest_expire
                    continue

            # Check TPM cap (never deadlock if a single request alone exceeds max_tpm).
            used_tokens = sum(int(ev.get("tokens", 0)) for ev in active)
            if active and (used_tokens + est_tokens > self.max_tpm):
                needed = used_tokens + est_tokens - self.max_tpm
                freed = 0
                new_slot = slot
                for ev in active:
                    freed += int(ev.get("tokens", 0))
                    new_slot = float(ev["ts"]) + _WINDOW_SECONDS
                    if freed >= needed:
                        break
                if new_slot > slot:
                    slot = new_slot
                    continue
            break
        return slot

    def _compute_slot_mono(self, now_mono: float, est_tokens: int) -> float:
        slot = max(now_mono, self._local_backoff_mono)
        if self._local_last_mono > 0.0:
            slot = max(slot, self._local_last_mono + self.min_interval_seconds)

        for _ in range(128):
            cutoff = slot - _WINDOW_SECONDS
            active = [ev for ev in self._local_events if ev[1] > cutoff]
            active.sort(key=lambda ev: ev[1])

            if len(active) >= self.max_rpm:
                earliest_expire = active[len(active) - self.max_rpm][1] + _WINDOW_SECONDS
                if earliest_expire > slot:
                    slot = earliest_expire
                    continue

            used_tokens = sum(ev[2] for ev in active)
            if active and (used_tokens + est_tokens > self.max_tpm):
                needed = used_tokens + est_tokens - self.max_tpm
                freed = 0
                new_slot = slot
                for ev in active:
                    freed += ev[2]
                    new_slot = ev[1] + _WINDOW_SECONDS
                    if freed >= needed:
                        break
                if new_slot > slot:
                    slot = new_slot
                    continue
            break
        return slot

    async def acquire(self, estimated_tokens: int = 1) -> TokenReservation:
        """Reserve the next safe slot across both local coroutines and sibling processes."""
        est = max(1, int(estimated_tokens))
        res_id = uuid4().hex[:12]

        async with self._get_loop_lock():
            now_mono = self._mono()
            now_wall = self._wall()
            self._prune_local(now_mono)

            local_slot = self._compute_slot_mono(now_mono, est)
            local_wait = max(0.0, local_slot - now_mono)

            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                # Keep events still relevant to future slots (up to +10 min ahead).
                raw_events = [
                    ev
                    for ev in state["events"]
                    if float(ev.get("ts", 0.0)) > (now_wall - _WINDOW_SECONDS)
                ]
                cross_slot = self._compute_slot_wall(
                    raw_events,
                    float(state.get("next_allowed_wall") or 0.0),
                    now_wall,
                    est,
                )
                cross_wait = max(0.0, cross_slot - now_wall)
                final_wait = max(local_wait, cross_wait)
                scheduled_wall = now_wall + final_wait
                scheduled_mono = now_mono + final_wait

                raw_events.append({"id": res_id, "ts": scheduled_wall, "tokens": est})
                state["events"] = raw_events
                state["next_allowed_wall"] = max(
                    float(state.get("next_allowed_wall") or 0.0),
                    scheduled_wall + self.min_interval_seconds,
                )
                _write_state(self._state_path, state)

            self._local_events.append((res_id, scheduled_mono, est))
            self._local_last_mono = max(self._local_last_mono, scheduled_mono)

        if final_wait > 0.0:
            await self._sleep(final_wait)

        return TokenReservation(
            reservation_id=res_id,
            scheduled_wall=scheduled_wall,
            scheduled_mono=scheduled_mono,
            estimated_tokens=est,
        )

    async def record_actual_tokens(
        self,
        reservation: TokenReservation,
        actual_tokens: int,
    ) -> None:
        """Reconcile estimated input tokens with actual promptTokenCount from provider."""
        if actual_tokens < 0:
            return
        async with self._get_loop_lock():
            self._local_events = [
                (ev_id, ts, actual_tokens if ev_id == reservation.reservation_id else tok)
                for ev_id, ts, tok in self._local_events
            ]
            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                updated = False
                for ev in state["events"]:
                    if ev.get("id") == reservation.reservation_id:
                        ev["tokens"] = int(actual_tokens)
                        updated = True
                        break
                if updated:
                    _write_state(self._state_path, state)

    async def apply_server_backoff(self, wait_seconds: float) -> None:
        """Push global backoff window forward after HTTP 429 Retry-After / RetryInfo."""
        delay = max(0.0, float(wait_seconds))
        if delay <= 0.0:
            return
        async with self._get_loop_lock():
            target_mono = self._mono() + delay
            target_wall = self._wall() + delay
            self._local_backoff_mono = max(self._local_backoff_mono, target_mono)
            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                state["next_allowed_wall"] = max(
                    float(state.get("next_allowed_wall") or 0.0),
                    target_wall,
                )
                _write_state(self._state_path, state)


def _seconds_until_next_utc_midnight(now_wall: float) -> float:
    from datetime import UTC, datetime, timedelta

    now_dt = datetime.fromtimestamp(now_wall, tz=UTC)
    next_midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(3600.0, min(86_400.0, (next_midnight - now_dt).total_seconds()))


class ProviderCooldown:
    """Thread/async/cross-process cooldown breaker for automatic provider fallback."""

    def __init__(
        self,
        *,
        provider_name: str,
        cooldown_seconds: float = 90.0,
        state_path: Path | None = None,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider_name = provider_name
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._state_path = state_path or _default_state_path(f"cooldown_{provider_name}")
        self._lock_path = self._state_path.with_suffix(".lock")
        self._wall = wall_clock
        self._mono = mono_clock
        self._until_mono: float = 0.0
        self._daily_exhausted_until_wall: float = 0.0

    def is_daily_exhausted(self) -> bool:
        now_wall = self._wall()
        if self._daily_exhausted_until_wall > now_wall:
            return True
        try:
            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                daily_until = float(state.get("daily_exhausted_until_wall") or 0.0)
                return daily_until > now_wall
        except (OSError, TimeoutError):
            return False

    def remaining_seconds(self) -> float:
        now_mono = self._mono()
        now_wall = self._wall()
        local_rem = max(0.0, self._until_mono - now_mono)
        daily_local_rem = max(0.0, self._daily_exhausted_until_wall - now_wall)
        cross_rem = 0.0
        try:
            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                until_wall = float(state.get("next_allowed_wall") or 0.0)
                daily_wall = float(state.get("daily_exhausted_until_wall") or 0.0)
                cross_rem = max(0.0, max(until_wall, daily_wall) - now_wall)
        except (OSError, TimeoutError):
            pass
        return max(local_rem, daily_local_rem, cross_rem)

    def is_in_cooldown(self) -> bool:
        return self.remaining_seconds() > 0.0

    def trip(
        self,
        seconds: float | None = None,
        *,
        daily_quota: bool = False,
        reset_after_seconds: float | None = None,
    ) -> float:
        """Trip cooldown (short for transient 429, reset/UTC-midnight for daily exhaustion)."""
        now_wall = self._wall()
        if daily_quota:
            if reset_after_seconds is not None and reset_after_seconds > 0.0:
                duration = min(86_400.0, max(300.0, float(reset_after_seconds)))
            else:
                duration = _seconds_until_next_utc_midnight(now_wall)
        else:
            duration = self.cooldown_seconds if seconds is None else max(0.0, float(seconds))
            if reset_after_seconds is not None:
                duration = max(duration, float(reset_after_seconds))

        target_mono = self._mono() + duration
        target_wall = now_wall + duration
        self._until_mono = max(self._until_mono, target_mono)
        if daily_quota:
            self._daily_exhausted_until_wall = max(self._daily_exhausted_until_wall, target_wall)
        try:
            with _file_lock(self._lock_path):
                state = _read_state(self._state_path)
                state["next_allowed_wall"] = max(
                    float(state.get("next_allowed_wall") or 0.0),
                    target_wall,
                )
                if daily_quota:
                    state["daily_exhausted_until_wall"] = max(
                        float(state.get("daily_exhausted_until_wall") or 0.0),
                        target_wall,
                    )
                _write_state(self._state_path, state)
        except (OSError, TimeoutError):
            pass
        return duration

    def reset(self) -> None:
        self._until_mono = 0.0
        self._daily_exhausted_until_wall = 0.0
        try:
            with _file_lock(self._lock_path):
                _write_state(
                    self._state_path,
                    {
                        "events": [],
                        "next_allowed_wall": 0.0,
                        "daily_exhausted_until_wall": 0.0,
                    },
                )
        except (OSError, TimeoutError):
            pass


_SHARED_LIMITERS: dict[tuple[int, int, float, str], AsyncRateLimiter] = {}
_SHARED_COOLDOWNS: dict[tuple[str, float, str], ProviderCooldown] = {}


def get_shared_gemini_rate_limiter(
    *,
    max_rpm: int = 12,
    max_tpm: int = 200_000,
    min_interval_seconds: float = 5.0,
    scope_key: str = "gemini_project_default",
    state_path: Path | None = None,
) -> AsyncRateLimiter:
    """Return process-wide shared AsyncRateLimiter keyed by quota configuration."""
    resolved = str(state_path) if state_path is not None else scope_key
    key = (
        max(1, int(max_rpm)),
        max(1, int(max_tpm)),
        max(0.0, float(min_interval_seconds)),
        resolved,
    )
    limiter = _SHARED_LIMITERS.get(key)
    if limiter is None:
        limiter = AsyncRateLimiter(
            max_rpm=max_rpm,
            max_tpm=max_tpm,
            min_interval_seconds=min_interval_seconds,
            scope_key=scope_key,
            state_path=state_path,
        )
        _SHARED_LIMITERS[key] = limiter
    return limiter


def get_shared_provider_cooldown(
    *,
    provider_name: str = "gemini",
    cooldown_seconds: float = 90.0,
    state_path: Path | None = None,
) -> ProviderCooldown:
    """Return process-wide shared ProviderCooldown breaker."""
    resolved = str(state_path) if state_path is not None else f"cooldown_{provider_name}"
    key = (provider_name, max(0.0, float(cooldown_seconds)), resolved)
    breaker = _SHARED_COOLDOWNS.get(key)
    if breaker is None:
        breaker = ProviderCooldown(
            provider_name=provider_name,
            cooldown_seconds=cooldown_seconds,
            state_path=state_path,
        )
        _SHARED_COOLDOWNS[key] = breaker
    return breaker
