"""Authentication routes backed by Supabase Auth with backend identity verification."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_identity, get_supabase_auth_client
from app.auth.security import AuthenticatedIdentity, AuthError, verify_supabase_jwt
from app.auth.supabase_client import SupabaseAuthClient, SupabaseAuthError
from app.core.cities import resolve_city_and_coordinates
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.commerce import Cart
from app.models.user import Profile, User
from app.schemas.auth import (
    AuthResponse,
    LoginRequest,
    MeResponse,
    ProfileResponse,
    SignupRequest,
    UserResponse,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _verify_returned_token_if_configured(
    access_token: str | None,
    expected_user_id: str,
    settings: Settings,
) -> None:
    if not access_token:
        return
    if not settings.supabase_jwt_secret and not settings.resolved_supabase_jwks_url:
        return
    try:
        claims = verify_supabase_jwt(access_token, settings)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if claims.sub != expected_user_id:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Supabase Auth token subject did not match returned user ID.",
        )


@router.post("/signup", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
def signup(
    payload: SignupRequest,
    db: Session = Depends(get_db),  # noqa: B008
    supabase: SupabaseAuthClient = Depends(get_supabase_auth_client),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthResponse:
    """Register a user via Supabase Auth and persist their local User, Profile, and Cart."""
    try:
        city, lat, lng = resolve_city_and_coordinates(payload.city, payload.lat, payload.lng)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    metadata = {"display_name": payload.display_name} if payload.display_name else None
    try:
        session = supabase.sign_up(payload.email, payload.password, data=metadata)
    except SupabaseAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _verify_returned_token_if_configured(session.access_token, session.user_id, settings)

    user = db.scalars(select(User).where(User.external_auth_id == session.user_id)).first()
    if user is None:
        user = User(
            external_auth_id=session.user_id,
            email=session.email or payload.email,
            display_name=payload.display_name,
            auth_provider="supabase",
            is_eval_user=False,
            is_active=True,
        )
        db.add(user)
        db.flush()
    elif payload.display_name and not user.display_name:
        user.display_name = payload.display_name

    profile = db.scalars(select(Profile).where(Profile.user_id == user.id)).first()
    if profile is None:
        profile = Profile(
            user_id=user.id,
            diet=payload.diet,
            allergens=payload.allergens,
            city=city,
            address_line=payload.address_line,
            lat=lat,
            lng=lng,
            default_budget=payload.default_budget,
        )
        db.add(profile)

    if db.scalars(select(Cart).where(Cart.user_id == user.id)).first() is None:
        db.add(Cart(user_id=user.id, restaurant_id=None, version=1))

    db.commit()
    db.refresh(user)
    db.refresh(profile)

    return AuthResponse(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
        requires_email_confirmation=session.access_token is None,
        user=UserResponse.model_validate(user),
        profile=ProfileResponse.model_validate(profile),
    )


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    db: Session = Depends(get_db),  # noqa: B008
    supabase: SupabaseAuthClient = Depends(get_supabase_auth_client),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthResponse:
    """Authenticate an existing user via Supabase Auth and ensure local User row exists."""
    try:
        session = supabase.sign_in_with_password(payload.email, payload.password)
    except SupabaseAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _verify_returned_token_if_configured(session.access_token, session.user_id, settings)

    user = db.scalars(select(User).where(User.external_auth_id == session.user_id)).first()
    if user is None:
        display_name = session.user_metadata.get("display_name")
        user = User(
            external_auth_id=session.user_id,
            email=session.email or payload.email,
            display_name=display_name if isinstance(display_name, str) else None,
            auth_provider="supabase",
            is_eval_user=False,
            is_active=True,
        )
        db.add(user)
        db.flush()
        db.add(Cart(user_id=user.id, restaurant_id=None, version=1))
        db.commit()
        db.refresh(user)

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive.")

    profile = db.scalars(select(Profile).where(Profile.user_id == user.id)).first()

    return AuthResponse(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
        requires_email_confirmation=False,
        user=UserResponse.model_validate(user),
        profile=ProfileResponse.model_validate(profile) if profile is not None else None,
    )


@router.get("/me", response_model=MeResponse)
def get_me(
    identity: AuthenticatedIdentity = Depends(get_current_identity),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> MeResponse:
    """Return the authenticated user's account summary and profile."""
    profile = db.scalars(select(Profile).where(Profile.user_id == identity.user.id)).first()
    return MeResponse(
        user=UserResponse.model_validate(identity.user),
        profile=ProfileResponse.model_validate(profile) if profile is not None else None,
        auth_method=identity.auth_method,  # type: ignore[arg-type]
    )
