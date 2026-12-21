"""Commerce API routes for restaurant search, menu retrieval, and dish lookup."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_optional_current_user
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.models.user import Profile, User
from app.schemas.auth import DietType
from app.schemas.catalog import (
    DishMatchResponse,
    RestaurantMenuResponse,
    RestaurantSearchResponse,
    RestaurantSummary,
    SortBy,
)
from app.services.catalog import (
    CatalogSearchParams,
    CatalogValidationError,
    DishNotFoundError,
    RestaurantNotFoundError,
    get_dish_detail,
    get_restaurant_detail,
    get_restaurant_menu,
    normalise_allergen_list,
    search_restaurants_and_dishes,
)
from app.services.preferences import get_user_preference_summary
from app.services.time_of_day import resolve_meal_slot

router = APIRouter(prefix="/api", tags=["catalog"])


def _load_user_profile(db: Session, current_user: User | None) -> Profile | None:
    if current_user is None:
        return None
    return db.scalars(select(Profile).where(Profile.user_id == current_user.id)).first()


@router.get("/restaurants", response_model=RestaurantSearchResponse)
def search_restaurants(
    city: str | None = Query(default=None, max_length=64),
    cuisine: str | None = Query(default=None, max_length=64),
    dish_name: str | None = Query(default=None, max_length=120),
    diet: Annotated[DietType | None, Query()] = None,
    jain_friendly: bool | None = Query(default=None),
    exclude_allergens: Annotated[list[str] | None, Query()] = None,
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    min_price: int | None = Query(default=None, ge=0),
    max_price: int | None = Query(default=None, gt=0),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    min_dish_rating: float | None = Query(default=None, ge=0, le=5),
    open_only: bool = Query(default=True),
    available_only: bool = Query(default=True),
    max_eta_minutes: int | None = Query(default=None, gt=0),
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    sort_by: Annotated[SortBy, Query()] = "recommended",
    meal_slot: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    current_user: User | None = Depends(get_optional_current_user),  # noqa: B008
) -> RestaurantSearchResponse:
    """Search restaurants and matching dishes with combined filters and Haversine ETA."""
    profile = _load_user_profile(db, current_user)
    fav_cuisines: tuple[str, ...] = ()
    if current_user is not None and sort_by == "recommended":
        prefs = get_user_preference_summary(db, current_user.id)
        fav_cuisines = tuple(prefs.favorite_cuisines)
    params = CatalogSearchParams(
        city=city,
        cuisine=cuisine,
        dish_name=dish_name,
        diet=diet,
        jain_friendly=jain_friendly,
        exclude_allergens=normalise_allergen_list(exclude_allergens),
        min_spice=min_spice,
        max_spice=max_spice,
        min_price=min_price,
        max_price=max_price,
        min_rating=min_rating,
        min_dish_rating=min_dish_rating,
        open_only=open_only,
        available_only=available_only,
        max_eta_minutes=max_eta_minutes,
        lat=lat,
        lng=lng,
        sort_by=sort_by,
        meal_slot=meal_slot,
        preferred_cuisines=fav_cuisines,
        limit=limit,
        offset=offset,
    )
    try:
        return search_restaurants_and_dishes(
            db,
            params,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            user_profile=profile,
        )
    except CatalogValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.get("/restaurants/{restaurant_id}", response_model=RestaurantSummary)
def get_restaurant(
    restaurant_id: str,
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    db: Session = Depends(get_db),  # noqa: B008
    current_user: User | None = Depends(get_optional_current_user),  # noqa: B008
) -> RestaurantSummary:
    """Return trusted metadata for a single restaurant (e.g. R001)."""
    profile = _load_user_profile(db, current_user)
    try:
        return get_restaurant_detail(db, restaurant_id, lat=lat, lng=lng, user_profile=profile)
    except CatalogValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except RestaurantNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/restaurants/{restaurant_id}/menu", response_model=RestaurantMenuResponse)
def get_menu(
    restaurant_id: str,
    dish_name: str | None = Query(default=None, max_length=120),
    diet: Annotated[DietType | None, Query()] = None,
    jain_friendly: bool | None = Query(default=None),
    exclude_allergens: Annotated[list[str] | None, Query()] = None,
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    min_price: int | None = Query(default=None, ge=0),
    max_price: int | None = Query(default=None, gt=0),
    min_dish_rating: float | None = Query(default=None, ge=0, le=5),
    available_only: bool = Query(default=True),
    max_eta_minutes: int | None = Query(default=None, gt=0),
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    sort_by: Annotated[SortBy, Query()] = "recommended",
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    current_user: User | None = Depends(get_optional_current_user),  # noqa: B008
) -> RestaurantMenuResponse:
    """Return a restaurant's menu preserving original Rxxx and Dxxxx IDs."""
    params = CatalogSearchParams(
        dish_name=dish_name,
        diet=diet,
        jain_friendly=jain_friendly,
        exclude_allergens=normalise_allergen_list(exclude_allergens),
        min_spice=min_spice,
        max_spice=max_spice,
        min_price=min_price,
        max_price=max_price,
        min_dish_rating=min_dish_rating,
        open_only=False,
        available_only=available_only,
        max_eta_minutes=max_eta_minutes,
        lat=lat,
        lng=lng,
        sort_by=sort_by,
    )
    profile = _load_user_profile(db, current_user)
    try:
        return get_restaurant_menu(
            db,
            restaurant_id,
            params,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            user_profile=profile,
        )
    except CatalogValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except RestaurantNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/dishes/{dish_id}", response_model=DishMatchResponse)
def get_dish(
    dish_id: str,
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    current_user: User | None = Depends(get_optional_current_user),  # noqa: B008
) -> DishMatchResponse:
    """Return a single dish with restaurant metadata and ETA (e.g. D0001)."""
    profile = _load_user_profile(db, current_user)
    try:
        return get_dish_detail(
            db,
            dish_id,
            delivery_speed_kmh=settings.delivery_speed_kmh,
            lat=lat,
            lng=lng,
            user_profile=profile,
        )
    except CatalogValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except DishNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/recommendations/time-of-day")
def time_of_day_recommendations(
    local_hour: int | None = Query(default=None, ge=0, le=23),
    meal_slot: str | None = Query(default=None, max_length=32),
    city: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=12, ge=1, le=40),
    db: Session = Depends(get_db),  # noqa: B008
    settings: Settings = Depends(get_settings),  # noqa: B008
    current_user: User | None = Depends(get_optional_current_user),  # noqa: B008
) -> dict[str, object]:
    """Return safe time-of-day recommendations respecting user profile and learned preferences."""
    profile = _load_user_profile(db, current_user)
    spec = resolve_meal_slot(meal_slot, local_hour=local_hour)
    fav_cuisines: tuple[str, ...] = ()
    if current_user is not None:
        prefs = get_user_preference_summary(db, current_user.id)
        fav_cuisines = tuple(prefs.favorite_cuisines)

    eff_city = city or (profile.city if profile else None)
    eff_diet: DietType | None = None
    eff_jain: bool | None = None
    eff_allergens: tuple[str, ...] = ()
    if profile is not None:
        eff_diet = profile.diet  # type: ignore[assignment]
        eff_jain = True if profile.diet == "jain" else None
        eff_allergens = normalise_allergen_list(profile.allergens)

    search_res = search_restaurants_and_dishes(
        db,
        CatalogSearchParams(
            city=eff_city,
            diet=eff_diet,
            jain_friendly=eff_jain,
            exclude_allergens=eff_allergens,
            open_only=True,
            available_only=True,
            sort_by="recommended",
            meal_slot=spec.slot,
            preferred_cuisines=fav_cuisines,
            limit=limit,
        ),
        delivery_speed_kmh=settings.delivery_speed_kmh,
        user_profile=profile,
    )
    return {
        "meal_slot": spec.slot,
        "label": spec.label,
        "suggested_cuisines": list(spec.preferred_cuisines),
        "learned_favorite_cuisines": list(fav_cuisines),
        "total_dishes": search_res.total_dishes,
        "total_restaurants": search_res.total_restaurants,
        "dishes": [d.model_dump(mode="json") for d in search_res.dishes],
        "restaurants": [r.model_dump(mode="json") for r in search_res.restaurants],
    }
