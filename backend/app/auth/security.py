"""Token hashing, eval token generation, Supabase JWT verification, and identity resolution."""

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import jwt
from jwt import PyJWTError
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.user import EvalToken, User

EVAL_TOKEN_PREFIX = "twg_eval_"
ALLOWED_SYMMETRIC_ALGS = {"HS256"}
ALLOWED_ASYMMETRIC_ALGS = {"RS256", "ES256"}
_JWKS_CACHE_TTL_SECONDS = 300.0


class AuthError(Exception):
    """Structured authentication error raised across REST and MCP callers."""

    def __init__(self, code: str, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class VerifiedSupabaseClaims:
    """Validated claims extracted from a Supabase Auth access JWT."""

    sub: str
    email: str | None
    role: str | None
    raw_claims: dict[str, Any]


@dataclass(frozen=True)
class AuthenticatedIdentity:
    """Resolved authenticated user identity (shared by FastAPI and MCP)."""

    user: User
    auth_method: str  # "eval_token" | "supabase_jwt"
    token_id: UUID | None = None


_jwks_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}


def ensure_utc(dt: datetime) -> datetime:
    """Normalise naive SQLite datetimes and aware PostgreSQL datetimes to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def hash_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest for opaque bearer tokens."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_eval_token() -> tuple[str, str, str]:
    """Generate a CSPRNG eval bearer token plus its SHA-256 hash and safe prefix."""
    raw_token = f"{EVAL_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_token, hash_token(raw_token), raw_token[:16]


def clear_jwks_cache() -> None:
    """Clear the in-process JWKS cache (used on key rotation and in tests)."""
    _jwks_cache.clear()


def _fetch_jwks(jwks_url: str, *, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    now_mono = time.monotonic()
    cached = _jwks_cache.get(jwks_url)
    if not force_refresh and cached is not None:
        cached_at, keys = cached
        if now_mono - cached_at < _JWKS_CACHE_TTL_SECONDS:
            return keys

    try:
        response = httpx.get(jwks_url, timeout=5.0)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AuthError(
            "jwks_unavailable",
            "Unable to fetch authentication signing keys.",
            status_code=503,
        ) from exc

    keys_list = payload.get("keys")
    if not isinstance(keys_list, list):
        raise AuthError("jwks_invalid", "Invalid authentication key set response.", status_code=503)

    keys_by_kid = {
        entry["kid"]: entry
        for entry in keys_list
        if isinstance(entry, dict) and isinstance(entry.get("kid"), str)
    }
    _jwks_cache[jwks_url] = (now_mono, keys_by_kid)
    return keys_by_kid


def _get_asymmetric_key(header: dict[str, Any], jwks_url: str) -> Any:
    kid = header.get("kid")
    alg = header.get("alg")
    if not isinstance(kid, str) or not kid:
        raise AuthError("invalid_token", "Token header is missing key identifier.")

    keys = _fetch_jwks(jwks_url)
    jwk = keys.get(kid)
    if jwk is None:
        keys = _fetch_jwks(jwks_url, force_refresh=True)
        jwk = keys.get(kid)
    if jwk is None:
        raise AuthError("invalid_token", "Token signing key is not recognised.")

    try:
        if alg == "RS256":
            return RSAAlgorithm.from_jwk(jwk)
        if alg == "ES256":
            return ECAlgorithm.from_jwk(jwk)
    except (PyJWTError, ValueError, TypeError) as exc:
        raise AuthError("invalid_token", "Invalid token signing key.") from exc

    raise AuthError("invalid_token", "Unsupported token algorithm.")


def verify_supabase_jwt(token: str, settings: Settings) -> VerifiedSupabaseClaims:
    """Verify a Supabase Auth JWT signature, algorithm, expiry, audience, and issuer."""
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as exc:
        raise AuthError("invalid_token", "Malformed authentication token.") from exc

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in (ALLOWED_SYMMETRIC_ALGS | ALLOWED_ASYMMETRIC_ALGS):
        raise AuthError("invalid_token", "Unsupported or disallowed token algorithm.")

    if alg in ALLOWED_SYMMETRIC_ALGS:
        if not settings.supabase_jwt_secret:
            raise AuthError(
                "auth_not_configured",
                "Supabase JWT verification is not configured on the server.",
                status_code=503,
            )
        verification_key: Any = settings.supabase_jwt_secret
    else:
        jwks_url = settings.resolved_supabase_jwks_url
        if not jwks_url:
            raise AuthError(
                "auth_not_configured",
                "Supabase JWKS endpoint is not configured on the server.",
                status_code=503,
            )
        verification_key = _get_asymmetric_key(header, jwks_url)

    decode_kwargs: dict[str, Any] = {
        "algorithms": [alg],
        "audience": settings.supabase_jwt_audience,
        "options": {"require": ["sub", "exp"]},
    }
    if settings.normalized_supabase_url:
        decode_kwargs["issuer"] = f"{settings.normalized_supabase_url}/auth/v1"

    try:
        claims = jwt.decode(token, verification_key, **decode_kwargs)
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("token_expired", "Authentication token has expired.") from exc
    except PyJWTError as exc:
        raise AuthError("invalid_token", "Invalid authentication token.") from exc

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AuthError("invalid_token", "Token subject claim is missing.")

    email = claims.get("email")
    role = claims.get("role")
    return VerifiedSupabaseClaims(
        sub=sub.strip(),
        email=email.strip().lower() if isinstance(email, str) and email.strip() else None,
        role=role if isinstance(role, str) else None,
        raw_claims=claims,
    )


def resolve_authenticated_user(
    raw_token: str,
    db: Session,
    settings: Settings,
) -> AuthenticatedIdentity:
    """Resolve an eval bearer token or Supabase JWT to an active User row.

    Shared by FastAPI routes and the Phase 9 remote MCP server (/mcp).
    """
    token = raw_token.strip()
    if not token:
        raise AuthError("missing_token", "Authentication token is required.")

    now = datetime.now(UTC)

    if token.startswith(EVAL_TOKEN_PREFIX):
        computed_hash = hash_token(token)
        eval_token = db.scalars(
            select(EvalToken).where(EvalToken.token_hash == computed_hash)
        ).first()
        if eval_token is None or not hmac.compare_digest(eval_token.token_hash, computed_hash):
            raise AuthError("invalid_token", "Invalid evaluation bearer token.")
        if eval_token.revoked_at is not None:
            raise AuthError("token_revoked", "Evaluation bearer token has been revoked.")
        if ensure_utc(eval_token.expires_at) <= now:
            raise AuthError("token_expired", "Evaluation bearer token has expired.")

        user = db.get(User, eval_token.user_id)
        if user is None or not user.is_active:
            raise AuthError("inactive_user", "User account is inactive or missing.")

        eval_token.last_used_at = now
        db.commit()
        return AuthenticatedIdentity(user=user, auth_method="eval_token", token_id=eval_token.id)

    claims = verify_supabase_jwt(token, settings)
    user = db.scalars(select(User).where(User.external_auth_id == claims.sub)).first()

    if user is None:
        user = User(
            external_auth_id=claims.sub,
            email=claims.email,
            auth_provider="supabase",
            is_eval_user=False,
            is_active=True,
        )
        db.add(user)
        try:
            db.commit()
            db.refresh(user)
        except IntegrityError:
            db.rollback()
            user = db.scalars(select(User).where(User.external_auth_id == claims.sub)).first()
            if user is None:
                raise AuthError(
                    "account_conflict",
                    "Unable to link authenticated account.",
                ) from None

    if not user.is_active:
        raise AuthError("inactive_user", "User account is inactive.")

    return AuthenticatedIdentity(user=user, auth_method="supabase_jwt")


def compute_eval_token_expiry(settings: Settings, *, now: datetime | None = None) -> datetime:
    """Compute UTC expiration timestamp for a newly issued evaluation token."""
    base = now or datetime.now(UTC)
    return base + timedelta(minutes=settings.eval_token_expire_minutes)
