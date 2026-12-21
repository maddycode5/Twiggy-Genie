"""Pydantic schemas for restaurant search, dish filtering, and menu retrieval."""

from typing import Literal

from pydantic import BaseModel

from app.schemas.auth import DietType

SortBy = Literal["recommended", "price_asc", "price_desc", "eta_asc", "rating_desc"]
EtaOriginSource = Literal["request", "profile", "city_fallback"]


class EtaOrigin(BaseModel):
    """Coordinates and provenance used for Haversine ETA estimation."""

    lat: float
    lng: float
    source: EtaOriginSource


class RestaurantSummary(BaseModel):
    """Trusted structured restaurant metadata (excludes raw untrusted description)."""

    id: str
    name: str
    city: str
    cuisine: str
    lat: float
    lng: float
    rating: float
    open_hours: str
    is_open: bool
    price_band: int
    distance_km: float | None = None


class DishResponse(BaseModel):
    """Dish details with optional computed delivery ETA."""

    id: str
    restaurant_id: str
    name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float
    is_available: bool
    distance_km: float | None = None
    travel_minutes: int | None = None
    eta_minutes: int | None = None


class DishMatchResponse(DishResponse):
    """Ranked dish search result embedding its parent restaurant summary."""

    restaurant: RestaurantSummary


class RestaurantWithDishes(RestaurantSummary):
    """Grouped restaurant card containing its matching dishes from the returned page."""

    matching_dishes: list[DishResponse]


class AppliedSearchFilters(BaseModel):
    """Echo of normalised search filters actually applied."""

    city: str | None = None
    cuisine: str | None = None
    dish_name: str | None = None
    diet: DietType | None = None
    jain_friendly: bool | None = None
    exclude_allergens: list[str] = []
    min_spice: int | None = None
    max_spice: int | None = None
    min_price: int | None = None
    max_price: int | None = None
    min_rating: float | None = None
    min_dish_rating: float | None = None
    open_only: bool = True
    available_only: bool = True
    max_eta_minutes: int | None = None
    sort_by: SortBy = "recommended"
    limit: int = 20
    offset: int = 0


class RestaurantSearchResponse(BaseModel):
    """Deterministic ranked dish search results plus grouped restaurant cards."""

    total_dishes: int
    total_restaurants: int
    delivery_speed_kmh: float
    eta_origin: EtaOrigin | None = None
    applied_filters: AppliedSearchFilters
    dishes: list[DishMatchResponse]
    restaurants: list[RestaurantWithDishes]


class RestaurantMenuResponse(BaseModel):
    """Restaurant menu retrieval response preserving original Rxxx and Dxxxx IDs."""

    restaurant: RestaurantSummary
    total_dishes: int
    delivery_speed_kmh: float
    eta_origin: EtaOrigin | None = None
    dishes: list[DishResponse]
