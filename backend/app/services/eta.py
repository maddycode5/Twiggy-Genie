"""Haversine distance and delivery ETA calculation utilities."""

import math
from dataclasses import dataclass

EARTH_RADIUS_KM = 6371.0


@dataclass(frozen=True)
class DeliveryEstimate:
    """Computed distance, travel time, and total delivery ETA."""

    distance_km: float
    travel_minutes: int
    eta_minutes: int


def haversine_distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometres between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    distance = EARTH_RADIUS_KM * c
    return 0.0 if distance <= 1e-9 else distance


def travel_time_minutes(distance_km: float, speed_kmh: float) -> int:
    """Compute ceiling travel time in minutes from distance and average speed."""
    if speed_kmh <= 0:
        raise ValueError("Delivery speed must be greater than zero.")
    if distance_km <= 0:
        return 0
    return math.ceil((distance_km / speed_kmh) * 60.0)


def estimate_delivery_eta(
    prep_minutes: int,
    restaurant_lat: float,
    restaurant_lng: float,
    user_lat: float,
    user_lng: float,
    speed_kmh: float,
) -> DeliveryEstimate:
    """Return distance_km (rounded to 2 decimals), travel_minutes, and total ETA."""
    raw_distance = haversine_distance_km(restaurant_lat, restaurant_lng, user_lat, user_lng)
    travel = travel_time_minutes(raw_distance, speed_kmh)
    return DeliveryEstimate(
        distance_km=round(raw_distance, 2),
        travel_minutes=travel,
        eta_minutes=prep_minutes + travel,
    )
