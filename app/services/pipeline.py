import logging
import time
from collections import Counter
from datetime import datetime

import logfire
from sqlalchemy import delete, select, update

from app.config import settings
from app.i18n import Message
from app.criteria import SearchCriteria
from app.db.models import Listing, PriceHistory, SearchConfig
from app.db.session import async_session
from app.scrapers.base import ScraperError, is_too_old
from app.scrapers.registry import get_resource_set
from app.services.dedup import is_duplicate
from app.services.commute_prefilter import install_commute_limits
from app.services.geocode import geocode_address_cached, get_commute_minutes
from app.services import scan_context
from app.services.funnel import build_funnel
from app.services.scan_context import Truncation, report
from app.services.scoring import score_listing
from app.services.text_heuristics import is_long_term_lease as _is_long_term_lease
from app.services.text_heuristics import is_year_lease as _is_year_lease

logger = logging.getLogger(__name__)

# Not worth starting another round with less time than this left - one ss.ge page alone costs ~40 s.
_MIN_SECONDS_FOR_ANOTHER_ROUND = 90


_SERVICE_WARNINGS = {"yandex": "msg.warning.yandex", "ors": "msg.warning.ors"}


def _service_warnings(context: scan_context.ScanContext) -> list[Message]:
    """One warning per outside service that could not answer. {count} is the number of affected
    lookups (addresses for Yandex, listing-to-point measurements for ORS)."""
    return [
        Message(_SERVICE_WARNINGS[service], {"reason": problem.reason, "count": problem.count})
        for service, problem in context.service_problems.items()
        if service in _SERVICE_WARNINGS
    ]


async def _load_known(search_config: SearchConfig) -> dict[str, set[str]]:
    known: dict[str, set[str]] = {}
    async with async_session() as session:
        rows = await session.execute(
            select(Listing.source, Listing.source_id).where(
                Listing.telegram_user_id == search_config.telegram_user_id,
                Listing.region == search_config.region,
                Listing.is_active.is_(True),
            )
        )
        for source, source_id in rows:
            known.setdefault(source, set()).add(source_id)
    return known


async def _scrape(scrapers, criteria: SearchCriteria, max_results: int):
    """One pass over `scrapers`; a source that fails keeps whatever it found (ScraperError) or
    contributes nothing (any other error), and the rest carry on."""
    raw_listings: list = []
    warnings: list[str] = []
    for position, scraper in enumerate(scrapers, start=1):
        report("msg.stage.source", position=position, total=len(scrapers), name=scraper.source_name)
        # One span per source, to see which stage a search is at: in Logfire's live
        # view a search in progress shows exactly which source is currently
        # being scraped, and a source that's timing out shows up as a
        # long-running open span instead of just an eventual log line.
        with logfire.span("scrape_source", source=scraper.source_name, max_results=max_results):
            try:
                found = await scraper.search(criteria, max_results)
                raw_listings.extend(found)
                logfire.info("scrape_source done", source=scraper.source_name, found=len(found))
            except ScraperError as exc:
                raw_listings.extend(exc.partial_results)
                warnings.append(Message("msg.warning.source_partial", {"source": scraper.source_name, "detail": exc.message}))
                logfire.warning(
                    "scrape_source partial failure", source=scraper.source_name, found=len(exc.partial_results),
                    error=str(exc),
                )
            except Exception:
                warnings.append(Message("msg.warning.source_failed", {"source": scraper.source_name}))
                logger.exception("Source %s failed, continuing with the rest", scraper.source_name)
    return raw_listings, warnings


async def _apply_fallback_coordinates(scrapers, raw_listings: list) -> None:
    """For listings whose address the geocoder cannot place, take the source's own approximate
    coordinates (the lister's map pin, see BaseScraper.fallback_coordinates) and mark them as such.
    Skipped when the geocoder is down rather than answering "not found" - that would turn an outage
    into a page request per candidate - and once the search is out of time."""
    by_source = {scraper.source_name: scraper for scraper in scrapers}
    context = scan_context.current()
    for raw in raw_listings:
        if raw.lat is not None or raw.already_known or not raw.address_raw:
            continue
        if scan_context.deadline_passed() or (context is not None and "yandex" in context.service_problems):
            return
        if await geocode_address_cached(raw.address_raw) is not None:
            continue
        scraper = by_source.get(raw.source)
        if scraper is None:
            continue
        try:
            coordinates = await scraper.fallback_coordinates(raw)
        except Exception:
            logger.exception("Fallback coordinates failed for %s/%s", raw.source, raw.source_id)
            continue
        if coordinates is not None:
            raw.lat, raw.lon = coordinates
            raw.coordinates_source = "pin"


async def _enrich(scrapers, new_listings: list[Listing]) -> None:
    """Let each source complete its own new listings (see BaseScraper.enrich) and save what changed.
    Cosmetic data, so a failure here never fails the search."""
    if not new_listings:
        return
    before = {listing.id: listing.renovation for listing in new_listings}
    for scraper in scrapers:
        try:
            await scraper.enrich(new_listings)
        except Exception:
            logger.exception("Enriching %s listings failed, continuing without", scraper.source_name)
    changed = {listing.id: listing.renovation for listing in new_listings if listing.renovation != before[listing.id]}
    if not changed:
        return
    async with async_session() as session:
        for listing_id, renovation in changed.items():
            await session.execute(update(Listing).where(Listing.id == listing_id).values(renovation=renovation))
        await session.commit()


async def _process(search_config: SearchConfig, raw_listings: list) -> tuple[list[Listing], dict[str, int]]:
    """Filter, geocode, dedup, apply the commute filter, score and persist one round of scraped
    candidates. Returns the newly created listings and where the others went."""
    report("msg.stage.processing", count=len(raw_listings))
    async with async_session() as session:
        existing = (
            await session.execute(
                select(Listing).where(
                    Listing.telegram_user_id == search_config.telegram_user_id,
                    Listing.region == search_config.region,
                    Listing.is_active.is_(True),
                )
            )
        ).scalars().all()

        new_listings: list[Listing] = []
        # Where the scraped candidates went, logged once at the end ("search funnel") -
        # without it, "scrapers returned 61 but only 5 are left" can only be guessed
        # at from circumstantial signs, because listings dropped here or by the commute
        # filter below are deleted rather than kept.
        dropped = {"too_old": 0, "year_lease": 0, "long_term_lease": 0, "already_known": 0, "duplicate": 0}
        for position, raw in enumerate(raw_listings, start=1):
            report("msg.stage.geo_dedup", position=position, total=len(raw_listings))
            if is_too_old(raw.posted_at, search_config.max_listing_age_days):
                dropped["too_old"] += 1
                continue
            if search_config.exclude_year_lease and _is_year_lease(raw.full_text):
                dropped["year_lease"] += 1
                continue
            if search_config.exclude_long_term_lease and _is_long_term_lease(raw.full_text):
                dropped["long_term_lease"] += 1
                continue

            # Exact match on the same source - this is the same listing seen again,
            # not a cross-source dedup case, so it doesn't need geo/price fuzzy
            # matching at all.
            same_listing = next(
                (item for item in existing if item.source == raw.source and item.source_id == raw.source_id),
                None,
            )
            if same_listing is None and raw.already_known:
                # Known when the scan started, gone by now (e.g. cleared meanwhile) - the
                # scraper skipped its detail checks, so don't resurrect it half-filled.
                dropped["already_known"] += 1
                continue
            if same_listing is not None:
                if same_listing.price != raw.price:
                    session.add(PriceHistory(listing_id=same_listing.id, price=raw.price))
                    same_listing.price = raw.price
                same_listing.last_seen_at = datetime.utcnow()
                dropped["already_known"] += 1
                continue

            if raw.lat is not None and raw.lon is not None:
                lat_lon = (raw.lat, raw.lon)
            elif raw.address_raw:
                lat_lon = await geocode_address_cached(raw.address_raw)
            else:
                lat_lon = None
            now = datetime.utcnow()
            candidate = Listing(
                first_seen_at=now,
                last_seen_at=now,
                telegram_user_id=search_config.telegram_user_id,
                region=search_config.region,
                source=raw.source,
                source_id=raw.source_id,
                url=raw.url,
                raw_json=raw.raw_json,
                address_raw=raw.address_raw,
                district=raw.district,
                renovation=raw.renovation,
                posted_at=raw.posted_at,
                lat=lat_lon[0] if lat_lon else None,
                lon=lat_lon[1] if lat_lon else None,
                coordinates_source=raw.coordinates_source if raw.lat is not None else None,
                price=raw.price,
                price_currency=raw.price_currency,
                area_m2=raw.area_m2,
                rooms=raw.rooms,
                floor=raw.floor,
                floor_total=raw.floor_total,
                description_text=raw.description_text,
                # commute_details is filled in below, once per commute point, for
                # the whole batch - not per-listing here, since each point needs
                # its own address geocoded and is far cheaper as one batched
                # distance-matrix call per point.
            )

            duplicate_of = next((item for item in existing if is_duplicate(candidate, item)), None)
            if duplicate_of is not None:
                if duplicate_of.price != candidate.price:
                    session.add(PriceHistory(listing_id=duplicate_of.id, price=candidate.price))
                    duplicate_of.price = candidate.price
                duplicate_of.last_seen_at = datetime.utcnow()
                dropped["duplicate"] += 1
                continue

            session.add(candidate)
            # Flush now, not just at the final commit - `candidate` goes straight into
            # `existing` below, so a LATER raw listing in this same run (a different
            # source reporting the same real apartment at a slightly different price,
            # within is_duplicate's 7% tolerance) can match it as `duplicate_of` and try
            # to log a PriceHistory row against its id while still unflushed. Without
            # this, that id is None until commit, and asyncpg rejects the insert with a
            # NotNullViolationError on price_history.listing_id (hit live 2026-09-24).
            await session.flush()
            existing.append(candidate)
            new_listings.append(candidate)

        if search_config.commute_points:
            # Recomputed for the whole active pool every search that specifies
            # commute points, not just new listings - keeps it correct if the
            # points themselves change between searches. Reset to [] first
            # (not appended onto whatever a PREVIOUS search's points left
            # there) - Listing rows persist across many /search runs, so
            # appending here would silently pile up stale/duplicate entries
            # from earlier searches with a different set of points, corrupting
            # both the hard filter below and the score average.
            geocoded = [item for item in existing if item.lat is not None and item.lon is not None]
            for item in geocoded:
                item.commute_details = []

            for point in search_config.commute_points:
                with logfire.span(
                    "compute_commute_point", address=point["address"], candidates=len(geocoded)
                ):
                    report("msg.stage.commute_to", address=point["address"])
                    origin = await geocode_address_cached(point["address"])
                    if origin is None:
                        durations: list[int | None] = [None] * len(geocoded)
                        logfire.warning("commute point failed to geocode", address=point["address"])
                    else:
                        durations = await get_commute_minutes(
                            origin,
                            [(item.lat, item.lon) for item in geocoded],
                            profile=point["travel_mode"],
                        )
                for item, minutes in zip(geocoded, durations, strict=True):
                    item.commute_details.append(
                        {
                            "address": point["address"],
                            "max_minutes": point["max_minutes"],
                            "minutes": minutes,
                            # Stored per point so the bot/frontend can show the
                            # right icon. Older rows lack the key (see
                            # CommuteResult.travel_mode's default None).
                            "travel_mode": point["travel_mode"],
                        }
                    )

            # Hard filter over ALL commute points: a candidate
            # found THIS run that's beyond the limit for ANY known point is
            # treated as if it never matched at all - not persisted, not
            # counted as "new". Deliberately does NOT touch already-active
            # listings from past runs even if they'd now fail this run's
            # limits - every other filter in this app (price/rooms/district/
            # amenities) only gates what counts as a new match, never
            # retroactively hides previously-found listings from /top, so this
            # stays consistent with that. A single POINT with unknown distance
            # (None - that point's own geocoding/ORS failure) still never
            # excludes on its own - a soft failure on one point shouldn't make
            # every listing vanish outright.
            #
            # But a listing whose OWN address never geocoded at all (lat/lon
            # None, so it never made it into `geocoded` above) is EXCLUDED
            # rather than passed through with a warning (when commute_points are
            # configured, showing a listing we can't place on the map at all
            # defeats the point of filtering by commute distance in the first
            # place; better to just not show it than to show it caveated).
            too_far = [
                item
                for item in new_listings
                if item.lat is None
                or item.lon is None
                or any(
                    d["minutes"] is not None and d["minutes"] > d["max_minutes"]
                    for d in (item.commute_details or [])
                )
            ]
            dropped["no_coordinates"] = sum(1 for item in too_far if item.lat is None or item.lon is None)
            dropped["too_far"] = len(too_far) - dropped["no_coordinates"]
            # A candidate can already own price_history rows: a later listing from another
            # source that matched it as a duplicate at a slightly different price logged the
            # change against it (see the duplicate_of branch above). Those rows reference the
            # listing, so they must go first or the DELETE below violates the foreign key and
            # takes the whole round down with it (hit live 2026-10-14 on a 98-candidate round).
            too_far_ids = [item.id for item in too_far if item.id is not None]
            if too_far_ids:
                await session.execute(delete(PriceHistory).where(PriceHistory.listing_id.in_(too_far_ids)))
            for item in too_far:
                existing.remove(item)
                new_listings.remove(item)
                # expunge() alone relied on `candidate` never having been flushed yet,
                # so dropping it from the session meant its pending INSERT was simply
                # never sent. That stopped being true once the per-candidate flush
                # above was added (needed so a same-run price-history row can
                # reference a real id) - a too-far candidate is now already INSERTed
                # by the time we get here, so expunge() only stopped further ORM
                # tracking while the already-flushed row still committed anyway,
                # silently defeating the whole commute hard filter (caught live
                # 2026-09-24: far-flung listings across all of Tbilisi passing
                # straight through). delete() is correct either way - a pending,
                # never-flushed object is just dropped, an already-flushed one gets
                # a real DELETE.
                await session.delete(item)

        priced = sorted(item.price for item in existing if item.price)
        market_median = priced[len(priced) // 2] if priced else 0

        for listing in existing:
            if not listing.price:
                continue
            listing.score = score_listing(
                price=listing.price,
                price_market_median=market_median,
                commute_pairs=[(d["minutes"], d["max_minutes"]) for d in (listing.commute_details or [])],
                days_since_first_seen=(datetime.utcnow() - listing.first_seen_at).days,
            )

        report("msg.stage.saving")
        await session.commit()

    return new_listings, dropped


async def run_search(search_config: SearchConfig) -> tuple[list[Listing], list[Message], dict]:
    """Scrape every source for the config's region, dedup + score, persist.

    Returns (newly created listings, source_warnings, funnel_summary). The second
    is a list of human-readable messages for any
    source that failed outright or gave up mid-scan, so the bot/frontend can tell
    the user "results may be incomplete" instead of a search silently looking
    complete when a source actually contributed far less than it should have. The
    third is one line on where the scraped candidates went (see _format_funnel).

    Depth is adaptive: while fewer than settings.target_results new listings survived the
    filters and a source's scan was cut short by its new-listings budget, another round
    runs for just those sources. That is cheap because everything an earlier round handled
    (kept, rejected, or stored) is skipped without a request - see scan_context. The rounds
    are bounded by settings.max_search_rounds and settings.max_search_seconds.
    """
    started = time.monotonic()
    scrapers = get_resource_set(search_config.region)
    criteria = SearchCriteria.model_validate(search_config)
    context = scan_context.current() or scan_context.start()
    # One time budget for the WHOLE search, enforced by the scrapers between pages - a round
    # that is allowed to start must not be able to run for half an hour (measured live).
    context.deadline = started + settings.max_search_seconds

    # A scraper's own max_results cap has no idea where a candidate is - it
    # fills up on the first N matches by price/rooms/amenities regardless of
    # how far they turn out to be from any commute point, so a bigger scan
    # window is needed whenever commute filtering will run afterward (see
    # scrape_max_results_with_commute_filter's comment in config.py).
    max_results = (
        settings.scrape_max_results_with_commute_filter
        if search_config.commute_points
        else settings.scrape_max_results_per_source
    )

    report("msg.stage.points")
    await install_commute_limits(search_config.commute_points or [])

    all_new: list[Listing] = []
    source_warnings: list[str] = []
    dropped_total: Counter[str] = Counter()
    scraped_total = 0
    cut_short: dict[tuple[str, str], Truncation] = {}  # what the LAST scan of each source part hit
    to_scan = list(scrapers)
    rounds = 0

    while True:
        rounds += 1
        context.truncations.clear()
        # Tell the scrapers which listings this user already has, so they skip the expensive
        # part for them and don't let them eat the max_results budget.
        context.stored = await _load_known(search_config)

        try:
            raw_listings, warnings = await _scrape(to_scan, criteria, max_results)
            source_warnings.extend(warnings)
            report("msg.stage.pins")
            await _apply_fallback_coordinates(to_scan, raw_listings)
            new_listings, dropped = await _process(search_config, raw_listings)
            await _enrich(to_scan, new_listings)
        except Exception as exc:
            if rounds == 1:
                raise
            # An earlier round already committed its listings - a failure while digging deeper
            # must not turn that into "the search failed" and hide what was found.
            logger.exception("Search round %s failed; keeping the results of the earlier rounds", rounds)
            source_warnings.append(Message("msg.warning.round_failed", {"round": rounds, "error": type(exc).__name__}))
            break

        # Candidates a scraper dropped as out of commute range before their detail request were
        # scraped too, and "too far" is where the user would look for them.
        early_too_far, context.prefiltered = context.prefiltered, 0
        scraped_total += len(raw_listings) + early_too_far
        dropped["too_far"] = dropped.get("too_far", 0) + early_too_far
        all_new.extend(new_listings)
        dropped_total.update(dropped)
        rescanned = {scraper.source_name for scraper in to_scan}
        cut_short = {key: t for key, t in cut_short.items() if key[0] not in rescanned}
        cut_short.update({(t.source, t.scan): t for t in context.truncations})

        deeper = {t.source for t in context.truncations if t.deeper}
        if (
            len(all_new) >= settings.target_results
            or not deeper
            or rounds >= settings.max_search_rounds
            or (scan_context.seconds_left() or 0) < _MIN_SECONDS_FOR_ANOTHER_ROUND
        ):
            break
        report("msg.stage.deeper", found=len(all_new), target=settings.target_results, sources=", ".join(sorted(deeper)))
        to_scan = [scraper for scraper in scrapers if scraper.source_name in deeper]

    source_warnings.extend(_service_warnings(context))
    logfire.info(
        "search funnel",
        scraped=scraped_total,
        kept=len(all_new),
        rounds=rounds,
        cut_short=[f"{source}:{scan}" for source, scan in cut_short],
        **{f"dropped_{reason}": count for reason, count in dropped_total.items() if count},
    )
    return all_new, source_warnings, build_funnel(
        scraped_total, len(all_new), dict(dropped_total), list(cut_short.values()), rounds
    )
