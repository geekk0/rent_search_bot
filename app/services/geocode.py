import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.db.models import GeocodeCache
from app.db.session import async_session
from app.i18n import LocalizedError, Message
from app.services import scan_context

YANDEX_GEOCODER_URL = "https://geocode-maps.yandex.ru/1.x/"
OPENROUTESERVICE_MATRIX_URL = "https://api.openrouteservice.org/v2/matrix/{profile}"

logger = logging.getLogger(__name__)

# Yandex's own GeocoderMetaData.kind for its top result, when it can't match
# what was actually asked for, silently falls back to a broad administrative
# unit instead of erroring - confirmed live 2026-09-22: "Тбилиси, улица
# А. Политковская 20" (a real listing's address, mangled by an abbreviated
# first name Yandex couldn't resolve) came back `kind: locality`, i.e. just
# "Тбилиси" the city, at the city's own center point - which happened to
# sit close enough to that search's commute points to silently pass the
# filter with a *confident-looking* wrong distance, not an honest "unknown".
# Rejecting these kinds turns that into a proper None (unknown - same
# graceful-degradation path as an outright API failure), rather than a
# false-precision result. Deliberately NOT rejecting on `precision` alone -
# a legitimate landmark/area commute point (a park, a district) also comes
# back `precision: other` since it's not a house address, but with a kind
# ("vegetation", "district", ...) that means Yandex genuinely found that
# specific place, not that it gave up and returned an administrative area.
_TOO_VAGUE_KINDS = {"country", "province", "area", "locality"}


def describe_failure(exc: Exception) -> "str | Message":
    """A short, user-presentable reason for a failed request. Never str(exc): httpx puts the full
    request URL in its messages, and Yandex's URL carries the API key."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return Message("msg.reason.unexpected_response")


class GeocodeUnavailable(LocalizedError):
    """The geocoder could not be asked or answered garbage (no key, network, quota, bad
    payload) - different from "asked, and there is no usable match", which is a real answer
    that may be cached. `message` says why (a Message or a short technical text)."""


async def _request_geocode(address: str) -> dict | None:
    """One Yandex Geocoder call: the resolved GeoObject's lat/lon/display text, or None for no
    match / a too-vague match. Raises GeocodeUnavailable when the question could not be answered."""
    if not settings.yandex_geocoder_api_key:
        raise GeocodeUnavailable(Message("msg.reason.no_yandex_key"))

    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                YANDEX_GEOCODER_URL,
                params={
                    "apikey": settings.yandex_geocoder_api_key,
                    "geocode": address,
                    "format": "json",
                },
            )
            response.raise_for_status()
            data = response.json()

        members = data["response"]["GeoObjectCollection"]["featureMember"]
        if not members:
            return None

        geo_object = members[0]["GeoObject"]
        meta = geo_object["metaDataProperty"]["GeocoderMetaData"]
        if meta.get("kind") in _TOO_VAGUE_KINDS:
            return None

        pos = geo_object["Point"]["pos"]
        lon_str, lat_str = pos.split(" ")
        return {
            "lat": float(lat_str),
            "lon": float(lon_str),
            "text": meta.get("text"),
            "kind": meta.get("kind"),
            "precision": meta.get("precision"),
        }
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.exception("Geocoding failed for address=%r", address)
        raise GeocodeUnavailable(describe_failure(exc)) from exc


async def _geocode_lookup(address: str) -> dict | None:
    """Shared by geocode_address (pipeline use) and geocode_preview (pre-search validation, see
    /api/geocode/check): the same "did this actually resolve" logic, with failures folded into
    None - one bad geocode call (rate limit, invalid key, network blip) shouldn't take down a
    whole search, it should just mean this one listing has no coordinates yet."""
    try:
        return await _request_geocode(address)
    except GeocodeUnavailable:
        return None


_NEGATIVE_CACHE_TTL = timedelta(days=14)


def _cache_key(address: str) -> str:
    return " ".join(address.split()).casefold()


async def _cache_get(key: str) -> tuple[bool, dict | None]:
    """(hit, value). A stored "no match" counts as a hit until it is old enough to re-ask."""
    async with async_session() as session:
        row = await session.get(GeocodeCache, key)
    if row is None:
        return False, None
    if row.lat is None:
        return (datetime.utcnow() - row.created_at <= _NEGATIVE_CACHE_TTL), None
    return True, {
        "lat": row.lat, "lon": row.lon, "text": row.resolved_text, "kind": row.kind, "precision": row.precision,
    }


async def _cache_put(key: str, value: dict | None) -> None:
    async with async_session() as session:
        await session.merge(
            GeocodeCache(
                address_key=key,
                lat=value["lat"] if value else None,
                lon=value["lon"] if value else None,
                resolved_text=value["text"] if value else None,
                kind=value["kind"] if value else None,
                precision=value["precision"] if value else None,
                created_at=datetime.utcnow(),
            )
        )
        await session.commit()


async def geocode_cached(address: str) -> dict | None:
    """geocode with a memo for the current run and a persistent DB cache behind it. An address'
    coordinates do not change, so a repeat costs nothing; a failed REQUEST is neither cached nor
    remembered (the next attempt may work), and a broken cache never breaks the search."""
    key = _cache_key(address)
    context = scan_context.current()
    if context is not None and key in context.geocodes:
        return context.geocodes[key]

    try:
        hit, value = await _cache_get(key)
    except SQLAlchemyError:
        logger.exception("Geocode cache read failed for %r", address)
        hit, value = False, None

    if not hit:
        try:
            value = await _request_geocode(address)
        except GeocodeUnavailable as exc:
            scan_context.note_service_problem("yandex", exc.message, key=key)
            return None
        try:
            await _cache_put(key, value)
        except SQLAlchemyError:
            logger.exception("Geocode cache write failed for %r", address)

    if context is not None:
        context.geocodes[key] = value
    return value


async def geocode_address_cached(address: str) -> tuple[float, float] | None:
    result = await geocode_cached(address)
    return (result["lat"], result["lon"]) if result else None


async def geocode_address(address: str) -> tuple[float, float] | None:
    """Returns (lat, lon), cached by the caller since an address's coordinates don't change.

    Swallows request/parsing failures rather than raising - one bad geocode call
    (rate limit, invalid key, network blip) shouldn't take down the whole search
    pipeline, it should just mean this one listing has no coordinates yet.
    """
    result = await _geocode_lookup(address)
    return (result["lat"], result["lon"]) if result else None


async def geocode_preview(address: str) -> dict | None:
    """Same lookup as geocode_address, but keeps Yandex's resolved display text too -
    for /api/geocode/check, so a user validating a commute point address sees WHAT
    was actually matched (not just a bare yes/no), same reasoning as the
    _TOO_VAGUE_KINDS rejection: a "found" that silently matched the wrong place is
    worse than an honest "not found".
    """
    return await _geocode_lookup(address)


async def get_commute_minutes(
    origin: tuple[float, float], destinations: list[tuple[float, float]], profile: str = "driving-car"
) -> list[int | None]:
    """Batch travel time from one origin to many destinations via OpenRouteService's
    Matrix API - one call handles up to 3500 location-pairs (their own cap), so
    this is far cheaper than one request per listing. Returns minutes (or None if
    no route/failure) in the same order as destinations.

    Uses OpenRouteService, not Yandex's own Distance Matrix product - that one
    turned out to have no real free tier (minimum paid plan ~195,000 RUB/year for
    1000 req/day, checked 2026-09-17), wildly mismatched to a personal project
    used a handful of times a year. OpenRouteService has a genuine free tier
    (2500 req/day, checked 2026-09-17) - get a free key at openrouteservice.org
    (sign-up needed, can't be done on your behalf) and put it in
    OPENROUTESERVICE_API_KEY.

    NOTE: OpenRouteService takes coordinates as [lon, lat] - the OPPOSITE order
    from the (lat, lon) tuples used everywhere else in this app (matching
    Yandex's convention) - this function does the flip internally, callers keep
    passing (lat, lon) as usual.
    """
    if not destinations:
        return []
    if not settings.openrouteservice_api_key:
        scan_context.note_service_problem("ors", Message("msg.reason.no_ors_key"), len(destinations))
        return [None] * len(destinations)

    # locations is one combined list; sources/destinations are indices into it.
    locations = [[origin[1], origin[0]]] + [[lon, lat] for lat, lon in destinations]
    source_index = 0
    destination_indices = list(range(1, len(locations)))

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                OPENROUTESERVICE_MATRIX_URL.format(profile=profile),
                headers={"Authorization": settings.openrouteservice_api_key},
                json={
                    "locations": locations,
                    "sources": [source_index],
                    "destinations": destination_indices,
                    "metrics": ["duration"],
                },
            )
            response.raise_for_status()
            data = response.json()

        durations = data["durations"][0]
        if len(durations) != len(destinations):
            # Pairing a short list with the listings would leave some unmeasured without a word.
            raise ValueError(f"matrix has {len(durations)} durations for {len(destinations)} destinations")
        return [round(seconds / 60) if isinstance(seconds, (int, float)) else None for seconds in durations]
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        logger.exception("Distance matrix request failed")
        scan_context.note_service_problem("ors", describe_failure(exc), len(destinations))
        return [None] * len(destinations)
