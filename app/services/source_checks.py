"""Smoke checks of everything outside this project that a search depends on: one cheap request per
service, asserting the SHAPE of the answer the code relies on (not just "it answered"). A site that
changes silently - ss.ge once changed what `rooms` means, Cian answers a blocked IP with a captcha
page - then shows up here in seconds instead of as a strange search result after ten minutes.

Run through scripts/check_sources.py. Deliberately not part of the test suite or CI: it talks to the
live services (and ss.ge's Cloudflare would block a CI runner's IP anyway)."""

from dataclasses import dataclass

import json

import httpx

from app.config import settings
from app.criteria import SearchCriteria
from app.i18n import render
from app.paths import data_path
from app.scrapers import cian, ss_ge
from app.scrapers.base import SourceFormatError
from app.scrapers.registry import RESOURCE_SETS
from app.scrapers.ss_ge import TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.services import scan_context
from app.services.geocode import GeocodeUnavailable, _request_geocode, describe_failure, get_commute_minutes

# UNVERIFIED: the check could not reach a verdict (e.g. every recent post of a channel is already rented).
OK, FAIL, SKIPPED, UNVERIFIED = "ok", "fail", "skipped", "unverified"

# Fields of a listing's detail page the filters read; the site sends them as booleans even when false.
DETAIL_KEYS = ("state", "internet", "washingMachine", "tv", "balcony", "heating")

_TBILISI_BOUNDS = (41.55, 41.90, 44.60, 45.05)  # lat_min, lat_max, lon_min, lon_max
_SESSION_FILE = data_path("rent_bot_userbot.session")


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    detail: str


def _failure(name: str, exc: Exception) -> CheckResult:
    reason = describe_failure(exc) if isinstance(exc, httpx.HTTPError) else f"{type(exc).__name__}: {exc}"
    return CheckResult(name, FAIL, reason)


async def check_ss_ge(session) -> list[CheckResult]:
    """A results page parses, still means what we ask for (`rooms`), and a detail page still has the
    fields the amenity filters read."""
    scraper = SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS)
    results: list[CheckResult] = []

    await ss_ge._wait_for_global_rate_limit()
    try:
        response = await session.get(
            ss_ge.SEARCH_URL, params={"cityIdList": TBILISI_CITY_ID, "priceType": 1, "rooms": 1, "page": 1}, timeout=40
        )
        if response.status_code >= 400:
            raise SourceFormatError(f"HTTP {response.status_code}")
        items = scraper._extract_items(response.text)
        if not items:
            raise SourceFormatError("the results page is empty")
        one_room = sum(1 for item in items if scraper._rooms_of(item) == 1)
        if one_room * 2 < len(items):
            raise SourceFormatError(
                f"asked for 1-room listings but only {one_room} of {len(items)} are - the meaning of the rooms parameter seems to have changed"
            )
    except Exception as exc:  # noqa: BLE001 - every failure is a finding, not a crash
        return [_failure("ss.ge: results page", exc)]
    results.append(CheckResult("ss.ge: results page", OK, f"{len(items)} listings, {one_room} with 1 room"))

    await ss_ge._wait_for_global_rate_limit()
    try:
        url = scraper._to_raw_listing(items[0]).url
        detail = scraper._extract_application_data((await session.get(url, timeout=40)).text)
        missing = [key for key in DETAIL_KEYS if key not in detail]
        if missing:
            raise SourceFormatError(f"the listing page lacks the fields: {', '.join(missing)}")
    except Exception as exc:  # noqa: BLE001
        results.append(_failure("ss.ge: listing page", exc))
    else:
        results.append(CheckResult("ss.ge: listing page", OK, "every field the filters read is there"))

    # The amenity / renovation filters are applied by the site: ask for all of them and look at the
    # first result's own page (the same check every scan makes).
    name = "ss.ge: server-side filters"
    criteria = SearchCriteria(
        rooms=[1], require_new_renovation=True, require_internet=True, require_washing_machine=True,
        require_tv=True, require_balcony=True, require_central_heating=True,
    )
    await ss_ge._wait_for_global_rate_limit()
    try:
        response = await session.get(
            ss_ge.SEARCH_URL,
            params={
                "cityIdList": TBILISI_CITY_ID, "priceType": 1, "rooms": 1, "page": 1,
                "advancedSearch": json.dumps(scraper._advanced_search(criteria)),
            },
            timeout=40,
        )
        filtered = scraper._extract_items(response.text)
        if not filtered:
            raise SourceFormatError("with the amenity and renovation filters the results are empty")
        await scraper._verify_server_filters(session, filtered, criteria, "check")
    except Exception as exc:  # noqa: BLE001
        results.append(_failure(name, exc))
    else:
        results.append(CheckResult(name, OK, "the first result has every requested amenity and the renovation"))
    return results


async def check_cian(session) -> list[CheckResult]:
    name = "Cian: results"
    scraper = cian.CianScraper(region_id=1)
    await cian._wait_for_global_rate_limit()
    try:
        query = {
            "_type": "flatrent",
            "engine_version": {"type": "term", "value": 2},
            "region": {"type": "terms", "value": [1]},
            "for_day": {"type": "term", "value": "!1"},
            "page": {"type": "term", "value": 1},
        }
        response = await session.post(cian.SEARCH_API_URL, json={"jsonQuery": query}, timeout=40)
        offers = scraper._extract_offers(response)
        if not offers:
            raise SourceFormatError("the results are empty")
        with_coordinates = sum(1 for offer in offers if ((offer.get("geo") or {}).get("coordinates") or {}).get("lat"))
        if not with_coordinates:
            raise SourceFormatError("no listing has coordinates - the geo format has probably changed")
    except Exception as exc:  # noqa: BLE001
        return [_failure(name, exc)]
    return [CheckResult(name, OK, f"{len(offers)} listings, {with_coordinates} with coordinates")]


async def check_yandex() -> list[CheckResult]:
    name = "Yandex Geocoder"
    if not settings.yandex_geocoder_api_key:
        return [CheckResult(name, SKIPPED, "YANDEX_GEOCODER_API_KEY is not set")]
    try:
        found = await _request_geocode("Тбилиси, проспект Руставели 10")
        if found is None:
            raise GeocodeUnavailable("a known address was not found")
        lat_min, lat_max, lon_min, lon_max = _TBILISI_BOUNDS
        if not (lat_min <= found["lat"] <= lat_max and lon_min <= found["lon"] <= lon_max):
            raise GeocodeUnavailable(f"coordinates outside Tbilisi: {found['lat']}, {found['lon']}")
        # geocode.py relies on Yandex marking "could not find this, here is the city instead" with a
        # vague `kind`; if that stops being true, unresolvable addresses start passing as the city centre.
        degraded = await _request_geocode("Тбилиси")
        if degraded is not None:
            raise GeocodeUnavailable(
                f"the bare city name gives a precise result again (kind={degraded['kind']}) - "
                f"check _TOO_VAGUE_KINDS in geocode.py"
            )
    except (GeocodeUnavailable, KeyError) as exc:
        return [CheckResult(name, FAIL, str(exc))]
    return [CheckResult(name, OK, f"address found ({found['kind']}), a bare city name is rejected")]


async def check_openrouteservice() -> list[CheckResult]:
    name = "OpenRouteService"
    if not settings.openrouteservice_api_key:
        return [CheckResult(name, SKIPPED, "OPENROUTESERVICE_API_KEY is not set")]
    scan_context.start()
    try:
        minutes = await get_commute_minutes((41.6938, 44.8015), [(41.7100, 44.7990)], profile="foot-walking")
        problem = scan_context.current().service_problems.get("ors")
    finally:
        scan_context.reset()
    if problem is not None or minutes[0] is None:
        return [CheckResult(name, FAIL, render(problem.reason, "en") if problem else "no route found")]
    if not 1 <= minutes[0] <= 60:
        return [CheckResult(name, FAIL, f"walking ~2 km took {minutes[0]} min - the response units have probably changed")]
    return [CheckResult(name, OK, f"the matrix answers ({minutes[0]} min on foot for ~2 km)")]


def _judge_channel(scraper, name: str, messages: list) -> CheckResult:
    """Channels edit a post to "rented" instead of deleting it, so a recent history can legitimately
    parse to nothing: only a post that looks live and still does not parse proves the format changed."""
    if not messages:
        return CheckResult(name, FAIL, f"no posts for the search \"{scraper.search_term}\" (the channel is unavailable or has changed)")
    is_taken = getattr(scraper, "is_taken", lambda text: False)
    parsed = sum(1 for message in messages if scraper._parse_message(message) is not None)
    taken = sum(1 for message in messages if is_taken(message.text or ""))
    if parsed:
        return CheckResult(name, OK, f"parsed {parsed} of {len(messages)} posts ({taken} already rented)")
    if taken >= len(messages):
        return CheckResult(name, UNVERIFIED, f"all {len(messages)} recent posts are already rented - the parsing format cannot be verified")
    return CheckResult(
        name, FAIL, f"none of {len(messages)} posts parsed although not all are rented ({taken}) - the format has probably changed"
    )


async def check_telegram() -> list[CheckResult]:
    name = "Telegram: session"
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        return [CheckResult(name, SKIPPED, "TELEGRAM_API_ID / TELEGRAM_API_HASH are not set")]
    if not _SESSION_FILE.exists():
        return [CheckResult(name, FAIL, f"no session file {_SESSION_FILE.name} - log in first (see the README)")]

    from telethon import TelegramClient  # imported here: only this check needs it

    scrapers = [
        scraper
        for scrapers in RESOURCE_SETS.values()
        for scraper in scrapers
        if hasattr(scraper, "channel") and hasattr(scraper, "search_term")
    ]
    results: list[CheckResult] = []
    try:
        async with TelegramClient(str(_SESSION_FILE.with_suffix("")), settings.telegram_api_id, settings.telegram_api_hash) as client:
            if not await client.is_user_authorized():
                return [CheckResult(name, FAIL, "the session is not authorized - log in again (see the README)")]
            results.append(CheckResult(name, OK, "authorized"))
            for scraper in scrapers:
                channel_name = f"Telegram: @{scraper.channel}"
                try:
                    messages = [m async for m in client.iter_messages(scraper.channel, search=scraper.search_term, limit=40)]
                    results.append(_judge_channel(scraper, channel_name, messages))
                except Exception as exc:  # noqa: BLE001
                    results.append(_failure(channel_name, exc))
    except Exception as exc:  # noqa: BLE001 - e.g. the session file is locked by a running search
        return [_failure(name, exc)]
    return results


SERVICES = ("ss_ge", "cian", "yandex", "ors", "telegram")


async def run_checks(only: set[str] | None = None) -> list[CheckResult]:
    """Runs the checks one after another (never in parallel: they share the sites' politeness limits)."""
    from curl_cffi.requests import AsyncSession

    wanted = [service for service in SERVICES if only is None or service in only]
    results: list[CheckResult] = []
    for service in wanted:
        if service in ("ss_ge", "cian"):
            async with AsyncSession(impersonate="chrome124") as session:
                results += await (check_ss_ge if service == "ss_ge" else check_cian)(session)
        else:
            results += await {"yandex": check_yandex, "ors": check_openrouteservice, "telegram": check_telegram}[service]()
    return results
