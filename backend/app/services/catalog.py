"""Shared restaurant search and menu retrieval service (reused by REST API and MCP)."""

from dataclasses import dataclass, field

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.core.cities import CITY_ALIASES, CITY_CENTROIDS
from app.models.catalog import Dish, Restaurant
from app.models.user import Profile
from app.schemas.auth import DietType
from app.schemas.catalog import (
    AppliedSearchFilters,
    DishMatchResponse,
    DishResponse,
    EtaOrigin,
    RestaurantMenuResponse,
    RestaurantSearchResponse,
    RestaurantSummary,
    RestaurantWithDishes,
    SortBy,
)
from app.services.eta import estimate_delivery_eta, haversine_distance_km
from app.services.time_of_day import MealSlotSpec, meal_slot_score, resolve_meal_slot


class CatalogValidationError(ValueError):
    """Raised when search/menu filter combinations are invalid."""


class RestaurantNotFoundError(LookupError):
    """Raised when a requested restaurant ID does not exist."""


class DishNotFoundError(LookupError):
    """Raised when a requested dish ID does not exist."""


@dataclass(frozen=True)
class CatalogSearchParams:
    """Normalised filter bundle for searching restaurants and dishes."""

    city: str | None = None
    cuisine: str | None = None
    dish_name: str | None = None
    diet: DietType | None = None
    jain_friendly: bool | None = None
    exclude_allergens: tuple[str, ...] = field(default_factory=tuple)
    min_spice: int | None = None
    max_spice: int | None = None
    min_price: int | None = None
    max_price: int | None = None
    min_rating: float | None = None
    min_dish_rating: float | None = None
    open_only: bool = True
    available_only: bool = True
    max_eta_minutes: int | None = None
    lat: float | None = None
    lng: float | None = None
    sort_by: SortBy = "recommended"
    meal_slot: str | None = None
    preferred_cuisines: tuple[str, ...] = field(default_factory=tuple)
    limit: int = 20
    offset: int = 0


def normalise_allergen_list(values: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Flatten comma-separated or repeated allergen inputs into unique lowercase tokens."""
    if not values:
        return ()
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        for part in raw.split(","):
            token = part.strip().lower()
            if token and token not in seen:
                seen.add(token)
                cleaned.append(token)
    return tuple(cleaned)


def _normalise_city_lookup(city: str | None) -> str | None:
    if city is None:
        return None
    stripped = " ".join(city.strip().split())
    if not stripped:
        return None
    key = stripped.lower()
    canonical_key = CITY_ALIASES.get(key, key)
    entry = CITY_CENTROIDS.get(canonical_key)
    return entry.name if entry is not None else stripped


def _resolve_eta_origin(
    *,
    explicit_lat: float | None,
    explicit_lng: float | None,
    requested_city: str | None,
    user_profile: Profile | None,
    fallback_city: str | None = None,
) -> EtaOrigin | None:
    if (explicit_lat is None) != (explicit_lng is None):
        raise CatalogValidationError("Both lat and lng must be provided together.")

    if explicit_lat is not None and explicit_lng is not None:
        return EtaOrigin(lat=float(explicit_lat), lng=float(explicit_lng), source="request")

    # Use saved profile coords when no conflicting city filter was requested.
    if (
        user_profile is not None
        and user_profile.lat is not None
        and user_profile.lng is not None
        and (
            requested_city is None
            or requested_city.lower() == user_profile.city.lower()
        )
    ):
        return EtaOrigin(lat=user_profile.lat, lng=user_profile.lng, source="profile")

    city_for_fallback = requested_city or fallback_city
    if city_for_fallback is not None:
        canonical_key = CITY_ALIASES.get(city_for_fallback.lower(), city_for_fallback.lower())
        centroid = CITY_CENTROIDS.get(canonical_key)
        if centroid is not None:
            return EtaOrigin(lat=centroid.lat, lng=centroid.lng, source="city_fallback")

    return None


def _validate_params(params: CatalogSearchParams) -> None:
    if (params.lat is None) != (params.lng is None):
        raise CatalogValidationError("Both lat and lng must be provided together.")
    if params.min_spice is not None and params.max_spice is not None:
        if params.min_spice > params.max_spice:
            raise CatalogValidationError("min_spice cannot be greater than max_spice.")
    if params.min_price is not None and params.max_price is not None:
        if params.min_price > params.max_price:
            raise CatalogValidationError("min_price cannot be greater than max_price.")
    if params.limit < 1 or params.limit > 100:
        raise CatalogValidationError("limit must be between 1 and 100.")
    if params.offset < 0:
        raise CatalogValidationError("offset cannot be negative.")


def _apply_dish_filters(stmt: Select[tuple[Dish, Restaurant]], params: CatalogSearchParams):
    if params.open_only:
        stmt = stmt.where(Restaurant.is_open.is_(True))
    if params.available_only:
        stmt = stmt.where(Dish.is_available.is_(True))
    if params.cuisine is not None and params.cuisine.strip():
        stmt = stmt.where(Restaurant.cuisine.ilike(f"%{params.cuisine.strip()}%"))
    if params.dish_name is not None and params.dish_name.strip():
        stmt = stmt.where(Dish.name.ilike(f"%{params.dish_name.strip()}%"))
    if params.diet == "veg":
        stmt = stmt.where(Dish.veg_type == "veg")
    elif params.diet == "jain":
        stmt = stmt.where(Dish.veg_type == "veg", Dish.jain_friendly.is_(True))
    elif params.diet == "eggetarian":
        stmt = stmt.where(Dish.veg_type.in_(("veg", "egg")))
    if params.jain_friendly is True:
        stmt = stmt.where(Dish.veg_type == "veg", Dish.jain_friendly.is_(True))
    elif params.jain_friendly is False:
        stmt = stmt.where(Dish.jain_friendly.is_(False))
    if params.min_spice is not None:
        stmt = stmt.where(Dish.spice_level >= params.min_spice)
    if params.max_spice is not None:
        stmt = stmt.where(Dish.spice_level <= params.max_spice)
    if params.min_price is not None:
        stmt = stmt.where(Dish.price >= params.min_price)
    if params.max_price is not None:
        stmt = stmt.where(Dish.price <= params.max_price)
    if params.min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= params.min_rating)
    if params.min_dish_rating is not None:
        stmt = stmt.where(Dish.rating >= params.min_dish_rating)
    return stmt


def _build_restaurant_summary(
    restaurant: Restaurant,
    *,
    eta_origin: EtaOrigin | None,
) -> RestaurantSummary:
    distance_km: float | None = None
    if eta_origin is not None:
        distance_km = round(
            haversine_distance_km(restaurant.lat, restaurant.lng, eta_origin.lat, eta_origin.lng),
            2,
        )
    # Intentionally excludes raw restaurant.description (may contain prompt injections).
    return RestaurantSummary(
        id=restaurant.id,
        name=restaurant.name,
        city=restaurant.city,
        cuisine=restaurant.cuisine,
        lat=restaurant.lat,
        lng=restaurant.lng,
        rating=restaurant.rating,
        open_hours=restaurant.open_hours,
        is_open=restaurant.is_open,
        price_band=restaurant.price_band,
        distance_km=distance_km,
    )


def _build_dish_response(
    dish: Dish,
    restaurant: Restaurant,
    *,
    eta_origin: EtaOrigin | None,
    delivery_speed_kmh: float,
) -> DishResponse:
    distance_km: float | None = None
    travel_minutes: int | None = None
    eta_minutes: int | None = None
    if eta_origin is not None:
        estimate = estimate_delivery_eta(
            dish.prep_minutes,
            restaurant.lat,
            restaurant.lng,
            eta_origin.lat,
            eta_origin.lng,
            delivery_speed_kmh,
        )
        distance_km = estimate.distance_km
        travel_minutes = estimate.travel_minutes
        eta_minutes = estimate.eta_minutes

    return DishResponse(
        id=dish.id,
        restaurant_id=dish.restaurant_id,
        name=dish.name,
        veg_type=dish.veg_type,  # type: ignore[arg-type]
        jain_friendly=dish.jain_friendly,
        spice_level=dish.spice_level,
        allergens=list(dish.allergens),
        price=dish.price,
        prep_minutes=dish.prep_minutes,
        rating=dish.rating,
        is_available=dish.is_available,
        distance_km=distance_km,
        travel_minutes=travel_minutes,
        eta_minutes=eta_minutes,
    )


def _sort_key(
    sort_by: SortBy,
    dish: DishResponse,
    restaurant: RestaurantSummary,
    *,
    meal_spec: MealSlotSpec | None = None,
    preferred_cuisines: tuple[str, ...] = (),
) -> tuple[object, ...]:
    eta_or_prep = dish.eta_minutes if dish.eta_minutes is not None else dish.prep_minutes
    if sort_by == "price_asc":
        return (dish.price, eta_or_prep, -dish.rating, restaurant.id, dish.id)
    if sort_by == "price_desc":
        return (-dish.price, eta_or_prep, -dish.rating, restaurant.id, dish.id)
    if sort_by == "eta_asc":
        return (eta_or_prep, -dish.rating, dish.price, restaurant.id, dish.id)
    if sort_by == "rating_desc":
        return (-dish.rating, dish.price, restaurant.id, dish.id)
    # Soft boost for meal-slot relevance and learned past-order cuisines (never filters out items).
    boost = 0
    if meal_spec is not None or preferred_cuisines:
        spec = meal_spec or resolve_meal_slot()
        boost = meal_slot_score(
            spec,
            cuisine=restaurant.cuisine,
            dish_name=dish.name,
            prep_minutes=dish.prep_minutes,
            preferred_cuisines=preferred_cuisines,
        )
    # Default deterministic recommendation ranking with total tie-breaker (restaurant.id, dish.id).
    return (
        -boost,
        -restaurant.rating,
        -dish.rating,
        eta_or_prep,
        dish.price,
        restaurant.id,
        dish.id,
    )


def _dish_has_excluded_allergen(dish: Dish, excluded: set[str]) -> bool:
    if not excluded:
        return False
    if "egg" in excluded and str(dish.veg_type).lower() == "egg":
        return True
    return any(str(a).strip().lower() in excluded for a in (dish.allergens or []))


def search_restaurants_and_dishes(
    db: Session,
    params: CatalogSearchParams,
    *,
    delivery_speed_kmh: float,
    user_profile: Profile | None = None,
) -> RestaurantSearchResponse:
    """Search restaurants and matching dishes with deterministic ranking and Haversine ETA."""
    _validate_params(params)
    normalised_city = _normalise_city_lookup(params.city)
    excluded_allergens = set(normalise_allergen_list(params.exclude_allergens))

    eta_origin = _resolve_eta_origin(
        explicit_lat=params.lat,
        explicit_lng=params.lng,
        requested_city=normalised_city,
        user_profile=user_profile,
    )
    if params.max_eta_minutes is not None and eta_origin is None:
        raise CatalogValidationError(
            "Filtering by max_eta_minutes requires lat/lng, a supported city, or a saved profile."
        )

    stmt = select(Dish, Restaurant).join(Restaurant, Dish.restaurant_id == Restaurant.id)
    if normalised_city is not None:
        stmt = stmt.where(Restaurant.city.ilike(normalised_city))
    stmt = _apply_dish_filters(stmt, params)

    rows = db.execute(stmt).all()

    matched_pairs: list[tuple[DishResponse, RestaurantSummary]] = []
    matched_restaurant_ids: set[str] = set()
    restaurant_cache: dict[str, RestaurantSummary] = {}

    for dish, restaurant in rows:
        if _dish_has_excluded_allergen(dish, excluded_allergens):
            continue

        rest_summary = restaurant_cache.get(restaurant.id)
        if rest_summary is None:
            rest_summary = _build_restaurant_summary(restaurant, eta_origin=eta_origin)
            restaurant_cache[restaurant.id] = rest_summary

        dish_resp = _build_dish_response(
            dish,
            restaurant,
            eta_origin=eta_origin,
            delivery_speed_kmh=delivery_speed_kmh,
        )
        if params.max_eta_minutes is not None and (
            dish_resp.eta_minutes is None or dish_resp.eta_minutes > params.max_eta_minutes
        ):
            continue

        matched_pairs.append((dish_resp, rest_summary))
        matched_restaurant_ids.add(restaurant.id)

    meal_spec = resolve_meal_slot(params.meal_slot) if params.meal_slot else None
    matched_pairs.sort(
        key=lambda pair: _sort_key(
            params.sort_by,
            pair[0],
            pair[1],
            meal_spec=meal_spec,
            preferred_cuisines=params.preferred_cuisines,
        )
    )

    total_dishes = len(matched_pairs)
    page = matched_pairs[params.offset : params.offset + params.limit]

    dishes_out = [
        DishMatchResponse(**dish_resp.model_dump(), restaurant=rest_summary)
        for dish_resp, rest_summary in page
    ]

    grouped: dict[str, RestaurantWithDishes] = {}
    for dish_resp, rest_summary in page:
        group = grouped.get(rest_summary.id)
        if group is None:
            group = RestaurantWithDishes(**rest_summary.model_dump(), matching_dishes=[])
            grouped[rest_summary.id] = group
        group.matching_dishes.append(dish_resp)

    applied = AppliedSearchFilters(
        city=normalised_city,
        cuisine=params.cuisine.strip() if params.cuisine and params.cuisine.strip() else None,
        dish_name=(
            params.dish_name.strip() if params.dish_name and params.dish_name.strip() else None
        ),
        diet=params.diet,
        jain_friendly=params.jain_friendly,
        exclude_allergens=sorted(excluded_allergens),
        min_spice=params.min_spice,
        max_spice=params.max_spice,
        min_price=params.min_price,
        max_price=params.max_price,
        min_rating=params.min_rating,
        min_dish_rating=params.min_dish_rating,
        open_only=params.open_only,
        available_only=params.available_only,
        max_eta_minutes=params.max_eta_minutes,
        sort_by=params.sort_by,
        limit=params.limit,
        offset=params.offset,
    )

    return RestaurantSearchResponse(
        total_dishes=total_dishes,
        total_restaurants=len(matched_restaurant_ids),
        delivery_speed_kmh=delivery_speed_kmh,
        eta_origin=eta_origin,
        applied_filters=applied,
        dishes=dishes_out,
        restaurants=list(grouped.values()),
    )


def get_restaurant_detail(
    db: Session,
    restaurant_id: str,
    *,
    lat: float | None = None,
    lng: float | None = None,
    user_profile: Profile | None = None,
) -> RestaurantSummary:
    """Retrieve trusted restaurant metadata preserving original Rxxx ID."""
    restaurant = db.get(Restaurant, restaurant_id)
    if restaurant is None:
        raise RestaurantNotFoundError(f"Restaurant {restaurant_id!r} not found.")
    eta_origin = _resolve_eta_origin(
        explicit_lat=lat,
        explicit_lng=lng,
        requested_city=None,
        user_profile=user_profile,
        fallback_city=restaurant.city,
    )
    return _build_restaurant_summary(restaurant, eta_origin=eta_origin)


def get_restaurant_menu(
    db: Session,
    restaurant_id: str,
    params: CatalogSearchParams,
    *,
    delivery_speed_kmh: float,
    user_profile: Profile | None = None,
) -> RestaurantMenuResponse:
    """Retrieve a restaurant's menu (open or closed) with optional dish filters and ETA."""
    _validate_params(params)
    restaurant = db.get(Restaurant, restaurant_id)
    if restaurant is None:
        raise RestaurantNotFoundError(f"Restaurant {restaurant_id!r} not found.")

    eta_origin = _resolve_eta_origin(
        explicit_lat=params.lat,
        explicit_lng=params.lng,
        requested_city=None,
        user_profile=user_profile,
        fallback_city=restaurant.city,
    )
    excluded_allergens = set(normalise_allergen_list(params.exclude_allergens))

    menu_params = CatalogSearchParams(
        dish_name=params.dish_name,
        diet=params.diet,
        jain_friendly=params.jain_friendly,
        exclude_allergens=tuple(excluded_allergens),
        min_spice=params.min_spice,
        max_spice=params.max_spice,
        min_price=params.min_price,
        max_price=params.max_price,
        min_dish_rating=params.min_dish_rating,
        open_only=False,  # Always allow browsing closed restaurant menus; ordering blocks them.
        available_only=params.available_only,
        max_eta_minutes=params.max_eta_minutes,
        lat=params.lat,
        lng=params.lng,
        sort_by=params.sort_by,
        limit=params.limit,
        offset=params.offset,
    )
    stmt = (
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .where(Restaurant.id == restaurant_id)
    )
    stmt = _apply_dish_filters(stmt, menu_params)
    rows = db.execute(stmt).all()

    rest_summary = _build_restaurant_summary(restaurant, eta_origin=eta_origin)
    dishes_out: list[DishResponse] = []
    for dish, rest in rows:
        if _dish_has_excluded_allergen(dish, excluded_allergens):
            continue
        dish_resp = _build_dish_response(
            dish,
            rest,
            eta_origin=eta_origin,
            delivery_speed_kmh=delivery_speed_kmh,
        )
        if params.max_eta_minutes is not None and (
            dish_resp.eta_minutes is None or dish_resp.eta_minutes > params.max_eta_minutes
        ):
            continue
        dishes_out.append(dish_resp)

    dishes_out.sort(key=lambda d: _sort_key(params.sort_by, d, rest_summary))

    return RestaurantMenuResponse(
        restaurant=rest_summary,
        total_dishes=len(dishes_out),
        delivery_speed_kmh=delivery_speed_kmh,
        eta_origin=eta_origin,
        dishes=dishes_out,
    )


def get_dish_detail(
    db: Session,
    dish_id: str,
    *,
    delivery_speed_kmh: float,
    lat: float | None = None,
    lng: float | None = None,
    user_profile: Profile | None = None,
) -> DishMatchResponse:
    """Retrieve a single dish with embedded restaurant metadata and ETA."""
    row = db.execute(
        select(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .where(Dish.id == dish_id)
    ).first()
    if row is None:
        raise DishNotFoundError(f"Dish {dish_id!r} not found.")
    dish, restaurant = row
    eta_origin = _resolve_eta_origin(
        explicit_lat=lat,
        explicit_lng=lng,
        requested_city=None,
        user_profile=user_profile,
        fallback_city=restaurant.city,
    )
    rest_summary = _build_restaurant_summary(restaurant, eta_origin=eta_origin)
    dish_resp = _build_dish_response(
        dish,
        restaurant,
        eta_origin=eta_origin,
        delivery_speed_kmh=delivery_speed_kmh,
    )
    return DishMatchResponse(**dish_resp.model_dump(), restaurant=rest_summary)
