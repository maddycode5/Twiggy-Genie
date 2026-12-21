"""Evaluation token provisioning endpoint (POST /api/eval/token)."""

from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth.security import compute_eval_token_expiry, generate_eval_token
from app.core.cities import resolve_city_and_coordinates
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.commerce import Cart
from app.models.user import EvalToken, Profile, User
from app.schemas.auth import EvalTokenRequest, EvalTokenResponse

router = APIRouter(prefix="/api/eval", tags=["eval"])


@router.post("/token", response_model=EvalTokenResponse)
def issue_eval_token(
    payload: EvalTokenRequest,
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
) -> EvalTokenResponse:
    """Create a fresh isolated eval user and return exactly {"token": "..."}."""
    try:
        city, lat, lng = resolve_city_and_coordinates(payload.city, payload.lat, payload.lng)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    raw_token, token_hash, token_prefix = generate_eval_token()
    expires_at = compute_eval_token_expiry(settings)

    user = User(
        email=f"eval-{uuid4().hex}@twiggy.local",
        auth_provider="eval",
        display_name="Eval User",
        is_eval_user=True,
        is_active=True,
    )
    db.add(user)
    db.flush()

    profile = Profile(
        user_id=user.id,
        diet=payload.diet,
        allergens=payload.allergens,
        city=city,
        address_line=payload.address_line,
        lat=lat,
        lng=lng,
        default_budget=payload.budget,
    )
    cart = Cart(user_id=user.id, restaurant_id=None, version=1)
    eval_token = EvalToken(
        user_id=user.id,
        token_hash=token_hash,
        token_prefix=token_prefix,
        profile_snapshot={
            "diet": payload.diet,
            "allergens": payload.allergens,
            "city": city,
            "lat": lat,
            "lng": lng,
            "budget": payload.budget,
        },
        expires_at=expires_at,
    )
    db.add_all([profile, cart, eval_token])
    db.commit()

    return EvalTokenResponse(token=raw_token)
