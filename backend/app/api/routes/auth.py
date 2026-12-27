"""Authentication routes backed by Supabase Auth with idempotent identity verification."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_identity, get_supabase_auth_client
from app.auth.security import (
    AuthenticatedIdentity,
    AuthError,
    VerifiedSupabaseClaims,
    sync_supabase_user,
    verify_supabase_jwt,
)
from app.auth.supabase_client import SupabaseAuthClient, SupabaseAuthError
from app.core.cities import resolve_city_and_coordinates
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.user import Profile
from app.schemas.auth import (
    AuthResponse,
    LoginRequest,
    MeResponse,
    ProfileResponse,
    SignupRequest,
    UserResponse,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

PENDING_SIGNUP_MESSAGE = (
    "If this email is available, please check your inbox to confirm your account "
    "before signing in."
)


def _verify_returned_token_if_configured(
    access_token: str | None,
    expected_user_id: str,
    settings: Settings,
) -> VerifiedSupabaseClaims | None:
    if not access_token:
        return None
    if not settings.supabase_jwt_secret and not settings.resolved_supabase_jwks_url:
        return None
    try:
        claims = verify_supabase_jwt(access_token, settings)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    if claims.sub != expected_user_id:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Supabase Auth token subject did not match returned user ID.",
        )
    return claims


def _supabase_http_exception(exc: SupabaseAuthError) -> HTTPException:
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else None
    return HTTPException(status_code=exc.status_code, detail=exc.message, headers=headers)


def _non_enumerating_signup_response() -> AuthResponse:
    return AuthResponse(
        access_token=None,
        refresh_token=None,
        expires_in=None,
        requires_email_confirmation=True,
        message=PENDING_SIGNUP_MESSAGE,
        user=None,
        profile=None,
    )


@router.post("/signup", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
def signup(
    payload: SignupRequest,
    db: Session = Depends(get_db),  # noqa: B008
    supabase: SupabaseAuthClient = Depends(get_supabase_auth_client),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthResponse:
    """Register a user via Supabase Auth and persist local User, Profile, and Cart safely."""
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
        if exc.is_duplicate_email:
            return _non_enumerating_signup_response()
        raise _supabase_http_exception(exc) from exc

    # Supabase GoTrue returns HTTP 200 with a random fake user.id and `identities: []`
    # for already-registered emails when email confirmation / enumeration protection is on.
    if session.is_obfuscated_duplicate:
        return _non_enumerating_signup_response()

    claims = _verify_returned_token_if_configured(session.access_token, session.user_id, settings)
    verified_sub = claims.sub if claims is not None else session.user_id
    verified_email = (
        claims.email
        if claims is not None and claims.email
        else (session.email or payload.email)
    )

    initial_profile = {
        "diet": payload.diet,
        "allergens": payload.allergens,
        "city": city,
        "address_line": payload.address_line,
        "lat": lat,
        "lng": lng,
        "default_budget": payload.default_budget,
    }
    try:
        user, _created = sync_supabase_user(
            db,
            external_auth_id=verified_sub,
            email=verified_email,
            display_name=payload.display_name,
            initial_profile=initial_profile,
            create_cart_on_create=True,
        )
    except AuthError as exc:
        if session.access_token is None and exc.code == "account_conflict":
            # Avoid account-existence oracle when signup did not issue a verified session.
            return _non_enumerating_signup_response()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    # Keep unconfirmed-new and duplicate-pending responses identical to avoid enumeration.
    if session.access_token is None:
        return _non_enumerating_signup_response()

    profile = db.scalars(select(Profile).where(Profile.user_id == user.id)).first()
    return AuthResponse(
        access_token=session.access_token,
        refresh_token=session.refresh_token,
        expires_in=session.expires_in,
        requires_email_confirmation=False,
        user=UserResponse.model_validate(user),
        profile=ProfileResponse.model_validate(profile) if profile is not None else None,
    )


@router.post("/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    db: Session = Depends(get_db),  # noqa: B008
    supabase: SupabaseAuthClient = Depends(get_supabase_auth_client),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> AuthResponse:
    """Authenticate an existing user via Supabase Auth and sync local User by verified ID."""
    try:
        session = supabase.sign_in_with_password(payload.email, payload.password)
    except SupabaseAuthError as exc:
        raise _supabase_http_exception(exc) from exc

    claims = _verify_returned_token_if_configured(session.access_token, session.user_id, settings)
    verified_sub = claims.sub if claims is not None else session.user_id
    verified_email = (
        claims.email
        if claims is not None and claims.email
        else (session.email or payload.email)
    )
    raw_display_name = session.user_metadata.get("display_name")
    display_name = raw_display_name if isinstance(raw_display_name, str) else None

    try:
        user, _created = sync_supabase_user(
            db,
            external_auth_id=verified_sub,
            email=verified_email,
            display_name=display_name,
            initial_profile=None,
            create_cart_on_create=True,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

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
