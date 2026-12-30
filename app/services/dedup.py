from math import asin, cos, radians, sin, sqrt

from app.db.models import Listing

DEDUP_RADIUS_METERS = 50
AREA_TOLERANCE_M2 = 1.5
PRICE_TOLERANCE_RATIO = 0.07


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * r * asin(sqrt(a))


def is_duplicate(candidate: Listing, existing: Listing) -> bool:
    """Geocoded proximity + area + price match - listing text/addresses rarely match verbatim across sources."""
    if candidate.lat is None or existing.lat is None:
        return False

    if haversine_meters(candidate.lat, candidate.lon, existing.lat, existing.lon) > DEDUP_RADIUS_METERS:
        return False

    if candidate.area_m2 and existing.area_m2:
        if abs(candidate.area_m2 - existing.area_m2) > AREA_TOLERANCE_M2:
            return False

    price_diff_ratio = abs(candidate.price - existing.price) / max(existing.price, 1)
    return price_diff_ratio <= PRICE_TOLERANCE_RATIO
