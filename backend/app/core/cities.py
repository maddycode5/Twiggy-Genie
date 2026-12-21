"""Deterministic city names and fallback centre coordinates derived from twiggy_genie_v1."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CityCoords:
    """Canonical city name and centroid coordinates matching the dataset clusters."""

    name: str
    lat: float
    lng: float


# Mean (lat, lng) across the 20 supplied restaurants per city in data/twiggy_genie_v1.
CITY_CENTROIDS: dict[str, CityCoords] = {
    "bengaluru": CityCoords(name="Bengaluru", lat=12.96801, lng=77.58710),
    "chennai": CityCoords(name="Chennai", lat=13.06893, lng=80.27467),
    "delhi": CityCoords(name="Delhi", lat=28.62248, lng=77.21457),
    "hyderabad": CityCoords(name="Hyderabad", lat=17.38923, lng=78.48036),
    "mumbai": CityCoords(name="Mumbai", lat=19.05897, lng=72.87822),
    "pune": CityCoords(name="Pune", lat=18.51159, lng=73.87447),
}

CITY_ALIASES: dict[str, str] = {
    "bangalore": "bengaluru",
    "bombay": "mumbai",
    "new delhi": "delhi",
    "madras": "chennai",
}

SUPPORTED_CITIES: tuple[str, ...] = tuple(c.name for c in CITY_CENTROIDS.values())


def resolve_city_and_coordinates(
    city: str,
    lat: float | None = None,
    lng: float | None = None,
) -> tuple[str, float, float]:
    """Normalise a city name and fill missing coordinates with city-centre fallbacks.

    Raises ValueError if the city is unsupported or only one of lat/lng is provided.
    """
    if (lat is None) != (lng is None):
        raise ValueError("Both latitude and longitude must be provided together.")

    key = " ".join(city.strip().lower().split())
    canonical_key = CITY_ALIASES.get(key, key)
    entry = CITY_CENTROIDS.get(canonical_key)
    if entry is None:
        supported = ", ".join(SUPPORTED_CITIES)
        raise ValueError(f"Unsupported city {city!r}. Supported cities: {supported}.")

    resolved_lat = entry.lat if lat is None else float(lat)
    resolved_lng = entry.lng if lng is None else float(lng)
    return entry.name, resolved_lat, resolved_lng
