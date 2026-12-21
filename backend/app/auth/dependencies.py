"""FastAPI dependencies for bearer authentication and Supabase client injection."""

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.auth.security import AuthenticatedIdentity, AuthError, resolve_authenticated_user
from app.auth.supabase_client import SupabaseAuthClient
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.user import User

bearer_scheme = HTTPBearer(auto_error=False)


def get_supabase_auth_client(
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> SupabaseAuthClient:
    """Provide a SupabaseAuthClient configured from application settings."""
    return SupabaseAuthClient(settings=settings)


def get_current_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthenticatedIdentity:
    """Authenticate an incoming Bearer token and return the resolved user identity."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        return resolve_authenticated_user(credentials.credentials, db, settings)
    except AuthError as exc:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers=headers,
        ) from exc


def get_current_user(
    identity: AuthenticatedIdentity = Depends(get_current_identity),  # noqa: B008
) -> User:
    """Return the authenticated SQLAlchemy User model."""
    return identity.user


def get_optional_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> User | None:
    """Return authenticated User when a Bearer token is supplied, or None if omitted.

    Malformed or invalid Bearer tokens are still rejected with HTTP 401.
    """
    if credentials is None:
        return None
    if credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization Bearer header.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return resolve_authenticated_user(credentials.credentials, db, settings).user
    except AuthError as exc:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers=headers,
        ) from exc
