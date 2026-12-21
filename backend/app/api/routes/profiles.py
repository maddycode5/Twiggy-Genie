"""Authenticated user profile endpoints with strict ownership enforcement."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.ownership import get_owned_or_403
from app.core.cities import resolve_city_and_coordinates
from app.db.session import get_db
from app.models.user import Profile, User
from app.schemas.auth import ProfileResponse, ProfileUpdateRequest
from app.services.preferences import (
    PreferenceSummaryResponse,
    clear_user_preferences,
    get_user_preference_summary,
)

router = APIRouter(prefix="/api", tags=["profiles"])


def _apply_profile_update(profile: Profile, payload: ProfileUpdateRequest) -> None:
    fields_set = payload.model_fields_set

    if "city" in fields_set and payload.city is not None:
        try:
            city, lat, lng = resolve_city_and_coordinates(payload.city, payload.lat, payload.lng)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        profile.city = city
        # Refresh coordinates when city changes (or explicit coordinates were supplied).
        profile.lat = lat
        profile.lng = lng
    elif "lat" in fields_set or "lng" in fields_set:
        if (payload.lat is None) != (payload.lng is None):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Both lat and lng must be provided together.",
            )
        if payload.lat is not None and payload.lng is not None:
            profile.lat = payload.lat
            profile.lng = payload.lng
        else:
            # Resetting coordinates falls back to the profile city's centroid.
            try:
                _city, lat, lng = resolve_city_and_coordinates(profile.city)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=str(exc),
                ) from exc
            profile.lat = lat
            profile.lng = lng

    if "diet" in fields_set and payload.diet is not None:
        profile.diet = payload.diet
    if "allergens" in fields_set and payload.allergens is not None:
        profile.allergens = payload.allergens
    if "address_line" in fields_set:
        profile.address_line = payload.address_line
    if "default_budget" in fields_set:
        profile.default_budget = payload.default_budget


@router.get("/profile", response_model=ProfileResponse)
def get_my_profile(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ProfileResponse:
    """Return the authenticated user's profile."""
    profile = db.scalars(select(Profile).where(Profile.user_id == current_user.id)).first()
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profile not found. Create one via PUT /api/profile.",
        )
    return ProfileResponse.model_validate(profile)


@router.put("/profile", response_model=ProfileResponse)
@router.patch("/profile", response_model=ProfileResponse)
def upsert_my_profile(
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ProfileResponse:
    """Update the authenticated user's profile (creating it if absent)."""
    profile = db.scalars(select(Profile).where(Profile.user_id == current_user.id)).first()
    if profile is None:
        raw_city = payload.city or "Bengaluru"
        try:
            city, lat, lng = resolve_city_and_coordinates(raw_city, payload.lat, payload.lng)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        profile = Profile(
            user_id=current_user.id,
            diet=payload.diet or "veg",
            allergens=payload.allergens if payload.allergens is not None else [],
            city=city,
            address_line=payload.address_line,
            lat=lat,
            lng=lng,
            default_budget=payload.default_budget,
        )
        db.add(profile)
    else:
        _apply_profile_update(profile, payload)

    db.commit()
    db.refresh(profile)
    return ProfileResponse.model_validate(profile)


@router.get("/profiles/{profile_id}", response_model=ProfileResponse)
def get_profile_by_id(
    profile_id: UUID,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ProfileResponse:
    """Fetch a profile by ID strictly verifying ownership by the authenticated user."""
    profile = get_owned_or_403(db, Profile, profile_id, current_user.id, resource_name="profile")
    return ProfileResponse.model_validate(profile)


@router.put("/profiles/{profile_id}", response_model=ProfileResponse)
def update_profile_by_id(
    profile_id: UUID,
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> ProfileResponse:
    """Update a profile by ID strictly verifying ownership by the authenticated user."""
    profile = get_owned_or_403(db, Profile, profile_id, current_user.id, resource_name="profile")
    _apply_profile_update(profile, payload)
    db.commit()
    db.refresh(profile)
    return ProfileResponse.model_validate(profile)


@router.get("/profile/preferences", response_model=PreferenceSummaryResponse)
def get_my_preferences(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> PreferenceSummaryResponse:
    """Return learned ordering preferences computed from the caller's past successful orders."""
    return get_user_preference_summary(db, current_user.id)


@router.delete("/profile/preferences")
def reset_my_preferences(
    current_user: User = Depends(get_current_user),  # noqa: B008
    db: Session = Depends(get_db),  # noqa: B008
) -> dict[str, int | bool]:
    """Clear learned order-history preferences for the authenticated user."""
    deleted = clear_user_preferences(db, current_user.id)
    return {"cleared": True, "deleted_count": deleted}
