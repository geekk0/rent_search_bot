import asyncio
from collections.abc import Iterable

from app.services import scan_context
from app.services.dedup import haversine_meters
from app.services.geocode import geocode_address_cached
from app.services.scan_context import CommuteLimit

# Upper bounds, in km/h, on how fast any route can make progress in a STRAIGHT LINE toward a
# point. A route is never shorter than the straight line, so a candidate farther away than
# (minutes / 60 * bound) cannot meet the time limit however it travels. Calibrated against
# OpenRouteService on 2026-10-14 (highest effective straight-line speed seen between a metro
# station and Tbilisi listings: walking 4.4, cycling 14.4, driving 26.1 km/h) with wide headroom,
# so this only ever drops candidates the exact routing would drop too.
MAX_STRAIGHT_LINE_KMH = {"foot-walking": 5.5, "cycling-regular": 25.0, "driving-car": 90.0}

# ORS snaps both ends to the nearest road and rounds minutes: a little slack on top of the radius.
_SLACK_KM = 0.5


def reach_radius_km(travel_mode: str, max_minutes: int) -> float | None:
    speed = MAX_STRAIGHT_LINE_KMH.get(travel_mode)
    if speed is None:
        return None  # a profile we have no calibration for: do not guess, do not pre-filter
    return max_minutes / 60 * speed + _SLACK_KM


async def install_commute_limits(commute_points: list[dict]) -> None:
    """Work out, once per search, how far from each commute point a listing can still be."""
    context = scan_context.current()
    if context is None:
        return
    limits: list[CommuteLimit] = []
    for point in commute_points:
        radius = reach_radius_km(point["travel_mode"], point["max_minutes"])
        if radius is None:
            continue
        origin = await geocode_address_cached(point["address"])
        if origin is None:
            continue  # the pipeline reports this point as unresolvable; there is nothing to bound
        limits.append(CommuteLimit(point["address"], origin[0], origin[1], radius))
    context.commute_limits = limits
    context.prefiltered = 0


_GEOCODE_CONCURRENCY = 6


async def warm_geocodes(addresses: Iterable[str | None]) -> None:
    """Geocode a page's worth of candidate addresses concurrently, so the per-candidate checks that
    follow find them in the cache. A page has ~16 new addresses and each Yandex round trip is
    ~0.6 s - asked one by one that was ~10 s per page, the dominant cost of a commute scan. Only
    done when a commute filter is active (nothing else needs the coordinates this early)."""
    context = scan_context.current()
    if context is None or not context.commute_limits:
        return
    unique = list(dict.fromkeys(address for address in addresses if address))
    if not unique:
        return
    semaphore = asyncio.Semaphore(_GEOCODE_CONCURRENCY)

    async def lookup(address: str) -> None:
        async with semaphore:
            await geocode_address_cached(address)

    # A failed lookup is just a cache miss for the check that follows - never worth aborting the scan.
    await asyncio.gather(*(lookup(address) for address in unique), return_exceptions=True)


async def beyond_commute_reach(listing) -> bool:
    """True when `listing` cannot possibly be within range of one of the commute points, so a
    scraper can skip it BEFORE paying for its detail page and before it uses up max_results.

    It uses the same geocoding (same address, same cache) as the pipeline's final commute filter,
    so it predicts that filter instead of second-guessing it. A listing whose address cannot be
    resolved is never rejected here: only the final filter, with a fresh attempt, may drop it.
    """
    context = scan_context.current()
    if context is None or not context.commute_limits:
        return False

    if listing.lat is not None and listing.lon is not None:
        coordinates = (listing.lat, listing.lon)
    elif listing.address_raw:
        coordinates = await geocode_address_cached(listing.address_raw)
    else:
        coordinates = None
    if coordinates is None:
        return False

    for limit in context.commute_limits:
        if haversine_meters(coordinates[0], coordinates[1], limit.lat, limit.lon) / 1000 > limit.radius_km:
            context.prefiltered += 1
            return True
    return False
