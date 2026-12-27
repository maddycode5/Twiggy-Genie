"""HTTP client wrapper for Supabase Auth signup and password login endpoints."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import Settings


class SupabaseAuthError(Exception):
    """Structured error returned when Supabase Auth cannot complete a request."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        retry_after: str | None = None,
        is_duplicate_email: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.retry_after = retry_after
        self.is_duplicate_email = is_duplicate_email


@dataclass(frozen=True)
class SupabaseSession:
    """Normalised user and token payload returned from Supabase Auth."""

    user_id: str
    email: str | None
    access_token: str | None
    refresh_token: str | None
    expires_in: int | None
    user_metadata: dict[str, Any]
    is_obfuscated_duplicate: bool = False


class SupabaseAuthClient:
    """Minimal REST client for Supabase Auth using the public anon key."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_url = settings.supabase_url.strip().rstrip("/")
        parsed = urlparse(raw_url)
        # Accept either project origin or pasted /rest/v1/ URL gracefully.
        self._base_url = (
            f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else raw_url
        )
        self._anon_key = settings.supabase_anon_key
        self._transport = transport

    def _require_config(self) -> None:
        if not self._base_url or not self._anon_key:
            raise SupabaseAuthError(
                503,
                "Supabase Auth is not configured (set SUPABASE_URL and SUPABASE_ANON_KEY).",
            )

    def _headers(self) -> dict[str, str]:
        return {
            "apikey": self._anon_key,
            "Content-Type": "application/json",
        }

    def _extract_error_message(self, response: httpx.Response, fallback: str) -> str:
        try:
            body = response.json()
        except ValueError:
            return fallback
        if isinstance(body, dict):
            for key in ("msg", "error_description", "message", "error"):
                value = body.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return fallback

    def _parse_session(self, payload: dict[str, Any], *, require_token: bool) -> SupabaseSession:
        user_obj = payload.get("user")
        if not isinstance(user_obj, dict):
            # Older GoTrue signup responses return user fields directly at top level.
            user_obj = payload if isinstance(payload.get("id"), str) else {}

        user_id = user_obj.get("id")
        if not isinstance(user_id, str) or not user_id.strip():
            raise SupabaseAuthError(502, "Supabase Auth returned an unexpected user payload.")

        access_token = payload.get("access_token")
        if require_token and (not isinstance(access_token, str) or not access_token):
            raise SupabaseAuthError(502, "Supabase Auth response is missing access_token.")

        refresh_token = payload.get("refresh_token")
        expires_in = payload.get("expires_in")
        metadata = user_obj.get("user_metadata")
        raw_email = user_obj.get("email")
        norm_email = (
            raw_email.strip().lower() if isinstance(raw_email, str) and raw_email.strip() else None
        )

        # Supabase GoTrue returns HTTP 200 with a synthetic random user.id and explicit
        # `identities: []` (plus no access_token) for duplicate signups when email
        # confirmation / enumeration protection is enabled.
        raw_identities = user_obj.get("identities")
        is_obfuscated_dup = (
            access_token is None
            and isinstance(raw_identities, list)
            and len(raw_identities) == 0
        )

        return SupabaseSession(
            user_id=user_id.strip(),
            email=norm_email,
            access_token=access_token if isinstance(access_token, str) else None,
            refresh_token=refresh_token if isinstance(refresh_token, str) else None,
            expires_in=expires_in if isinstance(expires_in, int) else None,
            user_metadata=metadata if isinstance(metadata, dict) else {},
            is_obfuscated_duplicate=is_obfuscated_dup,
        )

    def sign_up(
        self,
        email: str,
        password: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> SupabaseSession:
        """Create a new user via Supabase Auth /auth/v1/signup."""
        self._require_config()
        url = f"{self._base_url}/auth/v1/signup"
        body: dict[str, Any] = {"email": email.strip().lower(), "password": password}
        if data:
            body["data"] = data

        try:
            with httpx.Client(timeout=10.0, transport=self._transport) as client:
                response = client.post(url, headers=self._headers(), json=body)
        except httpx.HTTPError as exc:
            raise SupabaseAuthError(503, "Unable to reach Supabase Auth service.") from exc

        if response.status_code >= 400:
            msg = self._extract_error_message(response, "Signup failed.")
            lowered = msg.lower()
            if response.status_code == 429:
                raise SupabaseAuthError(
                    429,
                    "Too many authentication attempts. Please try again shortly.",
                    retry_after=response.headers.get("retry-after"),
                )
            if response.status_code == 409 or (
                response.status_code == 422
                and "already" in lowered
                and ("registered" in lowered or "exist" in lowered)
            ):
                raise SupabaseAuthError(409, msg, is_duplicate_email=True)
            status_code = (
                response.status_code if response.status_code in (400, 401, 403, 422) else 502
            )
            raise SupabaseAuthError(status_code, msg)

        try:
            payload = response.json()
        except ValueError as exc:
            raise SupabaseAuthError(502, "Supabase Auth returned invalid JSON.") from exc

        return self._parse_session(payload, require_token=False)

    def sign_in_with_password(self, email: str, password: str) -> SupabaseSession:
        """Authenticate an existing user via Supabase Auth password grant."""
        self._require_config()
        url = f"{self._base_url}/auth/v1/token?grant_type=password"
        body = {"email": email.strip().lower(), "password": password}

        try:
            with httpx.Client(timeout=10.0, transport=self._transport) as client:
                response = client.post(url, headers=self._headers(), json=body)
        except httpx.HTTPError as exc:
            raise SupabaseAuthError(503, "Unable to reach Supabase Auth service.") from exc

        if response.status_code >= 400:
            msg = self._extract_error_message(response, "Invalid email or password.")
            lowered = msg.lower()
            if response.status_code == 429:
                raise SupabaseAuthError(
                    429,
                    "Too many authentication attempts. Please try again shortly.",
                    retry_after=response.headers.get("retry-after"),
                )
            if "email not confirmed" in lowered:
                raise SupabaseAuthError(
                    403,
                    "Please confirm your email address before signing in.",
                )
            status_code = (
                401
                if response.status_code in (400, 401)
                else (response.status_code if response.status_code in (403, 422) else 502)
            )
            raise SupabaseAuthError(status_code, msg)

        try:
            payload = response.json()
        except ValueError as exc:
            raise SupabaseAuthError(502, "Supabase Auth returned invalid JSON.") from exc

        return self._parse_session(payload, require_token=True)
