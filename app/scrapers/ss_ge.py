import asyncio
import json
import logging
import re
from datetime import datetime, timezone

from curl_cffi.requests import AsyncSession

from app.criteria import SearchCriteria
from app.paths import data_path
from app.scrapers.rate_limit import GlobalRateLimit
from app.i18n import Message
from app.scrapers.base import (
    BaseScraper, RawListing, ScraperError, SourceBlocked, SourceFormatError, is_too_old, reason_of, require_plausible_items,
)
from app.services.commute_prefilter import beyond_commute_reach, warm_geocodes
from app.services.net_errors import is_timeout_error
from app.services import detail_cache
from app.services.scan_context import deadline_passed, is_known, note_truncation, report, seen_ids
from app.services.text_heuristics import is_long_term_lease, is_year_lease

logger = logging.getLogger(__name__)

SEARCH_URL = "https://home.ss.ge/ru/недвижимость/l/bina/qiravdeba"
DETAIL_URL_BASE = "https://home.ss.ge/ru/недвижимость/"
MAX_PAGES_SCANNED = 20  # safety cap - stop scanning even if max_results isn't reached yet

# What Cloudflare's interstitial pages contain (a results page never does).
_CHALLENGE_MARKERS = ("just a moment", "cf-chl", "challenge-platform", "cf_chl_opt")

# Amenity filters the site applies itself, through the same `advancedSearch` JSON its own "more
# filters" panel sends ({"internet": true, ...}). Verified live 2026-10-15: of 32 listings of an
# unfiltered page, 16 had all five amenities on their own page and the filtered search returned exactly
# those 16 (no misses, no extras), 14 of 14 sampled filtered results carried every flag. They used to be
# checked per candidate on the detail page, one request each. NOTE: `internet` and `wiFi` are separate
# site flags; the old check accepted either, the server filter can only ask for `internet` (every
# listing sampled with wiFi also had internet).
AMENITY_FILTER_KEYS = {
    "require_internet": "internet",
    "require_washing_machine": "washingMachine",
    "require_tv": "tv",
    "require_balcony": "balcony",
    "require_central_heating": "heating",  # the site's "Цент. отопление" (i18n AII_heating)
}

# Primary source of truth for room count - see _rooms_of() for why this now
# wins over numberOfBedrooms+1 instead of just being a title-fallback tiebreaker.
_TITLE_ROOMS_RE = re.compile(r"(\d+)-комнатн")

# The site's own "Состояние" (condition) filter in the UI (checked live 2026-09-17)
# doesn't produce a query param at all - clicking it and submitting the form left
# the URL unchanged (only cityIdList/currencyId showed up), unlike rooms/
# subdistrictIds which genuinely do filter server-side. The reference scraper
# (sandrikkk/real-estate) doesn't touch this field either. So unlike every other
# filter here, this one can't be checked from the search-results page items at
# all - "state" only exists in a single listing's OWN detail page JSON
# (props.pageProps.applicationData.state), not in
# applicationList.realStateItemModel entries. That means checking it costs one
# extra rate-limited request PER CANDIDATE that already passed every other
# filter - only do this for candidates that already cleared price/rooms/district,
# never scan-then-filter the other way around.
RENOVATION_STATE_NEW = "Новый ремонт"

# Search-side filter id, NOT the same thing as RENOVATION_STATE_NEW above (that's
# the *display* value on a listing's own detail page - "state" field). Harvested
# live 2026-09-26 from ss.ge's own i18n strings embedded in the page
# ("RealEstateState16":"Новый ремонт") after `advancedSearch={"realEstateStates":
# [16]}` was found, by clicking through the site's own "Дополнительные фильтры"
# panel, to actually change the result count server-side (182161 -> 148783).
# This CONTRADICTS the "Состояние" comment above (checked live 2026-09-17,
# concluded no query param exists at all) - either ss.ge added this since then,
# or that check missed it. Confirmed real, not cosmetic: the total count moves.
RENOVATION_SEARCH_STATE_ID = 16

# Cross-process rate limit (replaced a per-call-only PAGE_FETCH_DELAY_SECONDS
# sleep, which paced pages within a single search() call but did nothing to
# stop several separate calls - real /search runs, or ad-hoc debugging scripts
# - from stacking up requests back to back with no gap at all). Got
# IP-throttled by ss.ge's origin this way (2026-09-17) after a burst of
# district-id-harvesting requests followed by several quick retries during
# debugging - each individual call was polite, the burst across calls wasn't.
# This file records the last request time so ANY process (the bot in Docker,
# or a bare `uv run` script on the host) waits its turn - works because ./app
# is bind-mounted into the container, so both sides see the same file. Do NOT
# also add a fixed per-page sleep back in alongside this - they'd stack for no
# benefit, since this already guarantees the stronger MIN_GLOBAL_INTERVAL_SECONDS
# gap (confirmed this stacking made a real search feel noticeably slower).
_RATE_LIMIT = GlobalRateLimit(data_path(".ss_ge_rate_limit"), interval=2.0)


async def _wait_for_global_rate_limit() -> None:
    await _RATE_LIMIT.wait()

# Reference: https://github.com/sandrikkk/real-estate (scrapers/ss_ge.py)
#
# home.ss.ge is SSR Next.js - listing data is in a __NEXT_DATA__ JSON blob in the
# HTML, at props.pageProps.applicationList.realStateItemModel. Confirmed live
# (2026-09-16): pagination via ?page=N is real (5 distinct pages -> 80 unique ids,
# zero overlap).
#
# The reference implementation's `city=1` param does NOT reliably scope results to
# Tbilisi (got a Batumi listing back testing it) - `cityIdList=95` does (16/16
# Tbilisi in a live check).
#
# Which of the site's own query params are actually reliable (checked live
# 2026-09-16/17, don't trust this blindly if ss.ge changes their backend):
#   - priceFrom/priceTo: NOT reliable - a priceFrom=2000&priceTo=5000 call
#     returned listings priced $6000-8000 regardless of vipStatus (checked
#     page 3, all vipStatus=2, prices still all over the place) - genuinely
#     broken server-side, not just a VIP-listing leak. Filtered client-side only.
#   - rooms: reliable (16/16 matched on a live check). It used to be in
#     numberOfBedrooms terms (send rooms-1) - NO LONGER: re-checked live
#     2026-10-07, rooms=1/2/3 now return 16/16 listings whose title says
#     exactly 1/2/3-комнатная, and rooms=0 returns an empty "0-x комнатные"
#     page. The rooms-1 mapping silently broke at some point after 2026-09-17
#     (every sub-scan fetched the NEXT-lower room count), so _scan_pages now
#     sanity-checks the first page against the requested count. Only
#     accepts ONE value though - comma (rooms=0,1) silently picks one value,
#     repeated params (rooms=0&rooms=1) 500s, and array syntax (rooms[]=0&
#     rooms[]=1) returns 200 but leaks unrelated room counts through (checked
#     live 2026-09-17). So we only send this server-side when exactly one room
#     count is selected; for multiple, skip the param and filter client-side.
#   - subdistrictIds: reliable (32/32 matched across 2 pages on a live check).
#     Numeric IDs harvested by sampling ~20 pages of the unfiltered feed and
#     reading each item's own address.subdistrictId - see DISTRICT_IDS below.
# So we DO send rooms/subdistrictIds server-side now to cut down how much of
# the site needs paginating through, but keep client-side filtering as a
# safety net regardless (burned before trusting site filters blindly) - and
# price stays 100% client-side since the site param is simply broken.
#
# (Item field, unrelated to the query param above:) numberOfBedrooms is NOT total
# room count - it's consistently exactly one less
# than the "N-комнатная" figure in the listing's own title (checked 16/16 live
# samples 2026-09-16: numberOfBedrooms=1 <-> "2-комнатная", =2 <-> "3-комнатная",
# etc - it excludes the living room). So rooms = numberOfBedrooms + 1 to match
# what a "N rooms" filter actually means to a human, not the raw field.
#
# Uses the /ru/ locale (site canonicalizes /ka/udzravi-qoneba/... to
# /ru/недвижимость/... under this locale) - title/address/description come back
# in Russian when the listing has a Russian translation; some listings have no
# description at all regardless of locale, that's a per-listing gap, not ours.

# Keys match the KNOWN_DISTRICTS button labels in registry.py. "Сололаки" DOES
# have its own subdistrictId (52) - it just never showed up in the smaller
# samples used to build KNOWN_DISTRICTS originally (low listing volume there),
# so the title-text fallback in _district_matches() below turned out to be
# unnecessary for this specific case, but it's kept as a safety net for any
# other district that might have the same "rare, easy to miss" issue.
TBILISI_DISTRICT_IDS: dict[str, int] = {
    "Вазисубани": 8,
    "Ваке": 47,
    "Варкетили": 9,
    "Вашлиджвари": 48,
    "Ведзиси": 49,
    "Вера": 23,
    "Глдани": 33,
    "Дигоми": 28,
    "Диди Дигоми": 45,
    "Дидубе": 1,
    "Исани": 10,
    "Месаме Масиви": 13,
    "Мтацминда": 51,
    "Мухиани": 40,
    "Надзаладеви": 41,
    "Озеро Лиси": 26,
    "Ортачала": 14,
    "Плато Нуцубидзе": 2,
    "Важа-Пшавела": 5,
    "Сабуртало": 3,
    "Самгори": 16,
    "Санзона": 42,
    "Сололаки": 52,
    "Темка": 37,
    "Чугурети": 31,
}

# Batumi's cityId (96) and this whole subdistrict->id map came straight from
# ss.ge's own Next.js data (props.pageProps.locations.visibleCities, fetched
# live 2026-09-17) instead of being harvested by sampling pages like Tbilisi's
# map above was - that field turned out to hold every city's full
# city/district/subdistrict hierarchy with real ids, no need to scan anything.
TBILISI_CITY_ID = 95
BATUMI_CITY_ID = 96
# lat_min, lat_max, lon_min, lon_max: generous boxes around each city, to reject a pin that is missing
# (0 / None) or obviously not in the city.
CITY_BOUNDS = {TBILISI_CITY_ID: (41.55, 41.90, 44.60, 45.05), BATUMI_CITY_ID: (41.50, 41.75, 41.50, 41.80)}
BATUMI_DISTRICT_IDS: dict[str, int] = {
    "Район аэропорта": 57,
    "Район Агмашенебели": 58,
    "Район Багратиони": 59,
    "Район Бони-Городок": 60,
    "Поселок Тамар": 61,
    "Район Кахабери": 62,
    "Район Руставели": 63,
    "Район Старый Батуми": 64,
    "Район Химшиашвили": 65,
    "Район Джавахишвили": 66,
    "Махинджаури": 90,
    "Пивзаодский район": 91,
}


def _count_new(listings: list[RawListing]) -> int:
    return sum(1 for listing in listings if not listing.already_known)


class SsGeScraper(BaseScraper):
    source_name = "ss_ge"

    def __init__(self, city_id: int, district_ids: dict[str, int]) -> None:
        self.city_id = city_id
        self.district_ids = district_ids

    @staticmethod
    def _page_props(html: str) -> dict:
        """The Next.js page data of a page. Raises (SourceBlocked / SourceFormatError) when the page
        is not one - a Cloudflare challenge is a 200 response with no data, and treating it as an
        empty result list ended scans as "no more listings" (or rejected candidates as "no internet")."""
        match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
        if not match:
            lowered = html.lower()
            if any(marker in lowered for marker in _CHALLENGE_MARKERS):
                raise SourceBlocked(Message("msg.scraper.cloudflare"))
            raise SourceFormatError(Message("msg.scraper.ssge_no_next_data"))
        try:
            data = json.loads(match.group(1))
        except ValueError as exc:
            raise SourceFormatError(Message("msg.scraper.ssge_bad_json", {"error": str(exc)})) from exc
        page_props = (data.get("props") or {}).get("pageProps") if isinstance(data, dict) else None
        if not isinstance(page_props, dict):
            raise SourceFormatError(Message("msg.scraper.ssge_no_page_props"))
        return page_props

    @staticmethod
    def _item_is_plausible(item) -> bool:
        return (
            isinstance(item, dict)
            and item.get("applicationId") is not None
            and isinstance((item.get("price") or {}).get("priceUsd"), (int, float))
        )

    def _extract_items(self, html: str) -> list[dict]:
        """The listings of a search-results page. An empty list means the site really has no more
        listings for these filters; a page that is not a results page raises instead."""
        app_list = self._page_props(html).get("applicationList")
        if not isinstance(app_list, dict) or "realStateItemModel" not in app_list:
            raise SourceFormatError(Message("msg.scraper.ssge_no_list"))
        items = app_list["realStateItemModel"] or []
        require_plausible_items("ss.ge", items, self._item_is_plausible)
        return items

    def _extract_application_data(self, html: str) -> dict:
        """A listing's own data from its detail page; raises when the page has none (a challenge
        page, a removed listing) so the caller never mistakes "could not read" for "amenity absent"."""
        application_data = self._page_props(html).get("applicationData")
        if not isinstance(application_data, dict) or not application_data:
            raise SourceFormatError(Message("msg.scraper.ssge_no_application_data"))
        return application_data

    async def _fetch_application_data(self, session: AsyncSession, url: str) -> dict | None:
        await _wait_for_global_rate_limit()
        try:
            response = await session.get(url, timeout=30)
            return self._extract_application_data(response.text)
        except Exception as exc:
            if is_timeout_error(exc):
                logger.error("TIMEOUT: ss.ge detail page fetch timed out - %s", url)
            else:
                logger.exception("Failed to fetch detail page for amenity/condition check: %s", url)
            return None

    @staticmethod
    def _advanced_search(criteria: SearchCriteria) -> dict:
        """The `advancedSearch` the site is asked to apply: renovation and the amenity flags."""
        advanced: dict = {}
        if criteria.require_new_renovation:
            advanced["realEstateStates"] = [RENOVATION_SEARCH_STATE_ID]
        for criteria_field, site_key in AMENITY_FILTER_KEYS.items():
            if getattr(criteria, criteria_field):
                advanced[site_key] = True
        return advanced

    async def _details(self, session: AsyncSession, source_id: str, url: str, *, refresh: bool = False) -> dict | None:
        """What the listing's own page says (see detail_cache.KEPT_KEYS): from the cache when fresh,
        else fetched and cached. None when the page could not be read (never cached)."""
        if not refresh:
            cached = await detail_cache.get(self.source_name, source_id)
            if cached is not None:
                return cached
        page_data = await self._fetch_application_data(session, url)
        if page_data is None:
            return None
        data = detail_cache.trim(page_data)
        await detail_cache.put(self.source_name, source_id, data)
        return data

    async def _verify_server_filters(
        self, session: AsyncSession, items: list[dict], criteria: SearchCriteria, scan_label: str
    ) -> None:
        """The amenity filters are applied by the site, so nothing here sees a listing fail them - a
        site that silently stopped honouring `advancedSearch` would just return unfiltered listings.
        Same discipline as the `rooms` check: look at the first result's own page, fresh (not cached),
        and say so loudly when it does not have what was asked for."""
        sample = next((item for item in items if self._matches_filters(item, criteria.price_max, criteria.rooms, criteria.district)), None)
        if sample is None:
            return
        listing = self._to_raw_listing(sample)
        details = await self._details(session, listing.source_id, listing.url, refresh=True)
        if details is None:
            logger.warning("ss.ge (%s): could not verify the server-side filters, detail page unreadable", scan_label)
            return
        missing = [site_key for field, site_key in AMENITY_FILTER_KEYS.items() if getattr(criteria, field) and not details.get(site_key)]
        if criteria.require_new_renovation and details.get("state") != RENOVATION_STATE_NEW:
            missing.append("state")
        if missing:
            raise ScraperError(
                Message("msg.scraper.ssge_filters_ignored", {"scan": scan_label, "url": listing.url, "missing": ", ".join(missing)}),
                partial_results=[],
            )

    async def fallback_coordinates(self, listing: RawListing) -> tuple[float, float] | None:
        """The lister's map pin from the listing's own page (cached), when it is plausible: inside the
        city's box (a missing pin comes back as 0/None, a default can sit far away)."""
        async with AsyncSession(impersonate="chrome124") as session:
            details = await self._details(session, listing.source_id, listing.url)
        if not details:
            return None
        lat, lon = details.get("locationLatitude"), details.get("locationLongitude")
        bounds = CITY_BOUNDS.get(self.city_id)
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or bounds is None:
            return None
        lat_min, lat_max, lon_min, lon_max = bounds
        return (float(lat), float(lon)) if lat_min <= lat <= lat_max and lon_min <= lon <= lon_max else None

    async def enrich(self, listings: list) -> None:
        """Fill in what search-result items lack for the listings that made it into the results: the
        renovation state shown next to them, read from each listing's own page (cached, so a listing
        costs one request ever, not one per search)."""
        pending = [listing for listing in listings if listing.source == self.source_name and not listing.renovation]
        if not pending:
            return
        async with AsyncSession(impersonate="chrome124") as session:
            for listing in pending:
                if deadline_passed():
                    return
                report("msg.stage.ssge_enrich", id=listing.source_id)
                details = await self._details(session, listing.source_id, listing.url)
                if details and details.get("state"):
                    listing.renovation = details["state"]

    def _matches_filters(
        self, item: dict, price_max: int | None, rooms: list[int] | None, district: list[str] | None
    ) -> bool:
        if (item.get("address") or {}).get("cityId") != self.city_id:
            return False
        price_usd = (item.get("price") or {}).get("priceUsd")
        if not price_usd:
            return False
        if price_max and price_usd > price_max:
            return False
        if rooms and self._rooms_of(item) not in rooms:
            return False
        if district and not any(self._district_matches(item, d) for d in district):
            return False
        return True

    def _district_of(self, item: dict) -> str | None:
        address = item.get("address") or {}
        return address.get("subdistrictTitle") or address.get("districtTitle")

    def _district_matches(self, item: dict, district: str) -> bool:
        # Some colloquial neighborhoods (e.g. Сололаки, part of the Мтацминда
        # admin district) never show up in subdistrictTitle/districtTitle at
        # all, but do appear in the listing's own title - fall back to that.
        item_district = self._district_of(item)
        if item_district and district.lower() in item_district.lower():
            return True
        title = item.get("title") or ""
        return district.lower() in title.lower()

    def _rooms_of(self, item: dict) -> int | None:
        # Title first, `numberOfBedrooms + 1` only as a fallback: the "+1 for the living room"
        # relationship was verified 16/16 on Tbilisi data at the time, but
        # checking 7 real Batumi listings found numberOfBedrooms=1 on EVERY
        # one of them while the title alternated between "1-комнатная" and
        # "2-комнатная" - i.e. numberOfBedrooms is simply unreliable there
        # (probably free-typed by the lister, decoupled from the title ss.ge
        # itself generates). The title is what a human filter should match
        # anyway - parsing it directly removes the dependency on that
        # relationship holding, rather than trusting it silently again.
        match = _TITLE_ROOMS_RE.search(item.get("title") or "")
        if match:
            return int(match.group(1))
        bedrooms = item.get("numberOfBedrooms")
        return bedrooms + 1 if isinstance(bedrooms, int) else None

    def _parse_posted_at(self, item: dict) -> datetime | None:
        raw_date = item.get("createDate")
        if not raw_date:
            return None
        try:
            parsed = datetime.fromisoformat(raw_date)
        except ValueError:
            return None
        # createDate carries a UTC+4 offset - convert to naive UTC to stay
        # consistent with the rest of the app (datetime.utcnow() everywhere else).
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    def _to_raw_listing(self, item: dict) -> RawListing:
        address = item.get("address") or {}
        address_raw = ", ".join(
            part for part in (address.get("streetTitle"), address.get("subdistrictTitle"), address.get("cityTitle"))
            if part
        ) or None

        detail_url = item.get("detailUrl")
        url = f"{DETAIL_URL_BASE}{detail_url}" if detail_url else f"{DETAIL_URL_BASE}l/{item['applicationId']}"

        floor_raw = item.get("floorNumber")
        floor = int(floor_raw) if isinstance(floor_raw, str) and floor_raw.isdigit() else None

        return RawListing(
            source=self.source_name,
            source_id=str(item["applicationId"]),
            url=url,
            price=int((item.get("price") or {}).get("priceUsd") or 0),
            price_currency="USD",
            area_m2=float(item["totalArea"]) if item.get("totalArea") else None,
            rooms=self._rooms_of(item),
            floor=floor,
            floor_total=item.get("totalAmountOfFloor"),
            address_raw=address_raw,
            district=self._district_of(item),
            description_text=item.get("description"),
            posted_at=self._parse_posted_at(item),
            renovation=None,  # not present on search-result items, see _fetch_renovation_state
            raw_json=item,
            full_text=item.get("description"),
        )

    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        base_query_params: dict[str, int | str] = {"cityIdList": self.city_id, "priceType": 1}
        # Same discipline as rooms below: subdistrictIds is only confirmed reliable
        # for a single value (checked live 2026-09-17) - never tested with several
        # at once, and rooms already showed the site's query params silently
        # misbehave with multiple values in ways that differ by param. So send it
        # server-side only when exactly one district is selected; for several,
        # skip the param and rely entirely on client-side _district_matches.
        if criteria.district and len(criteria.district) == 1:
            district_id = self.district_ids.get(criteria.district[0])
            if district_id is not None:
                base_query_params["subdistrictIds"] = district_id
        advanced_search = self._advanced_search(criteria)
        if advanced_search:
            base_query_params["advancedSearch"] = json.dumps(advanced_search)

        results: list[RawListing] = []
        async with AsyncSession(impersonate="chrome124") as session:
            # ss.ge's own `rooms` param is only reliable with exactly ONE value at
            # a time (see the big comment near TBILISI_DISTRICT_IDS) - comma/
            # repeated/array syntax all misbehave. Selecting several room counts
            # used to mean skipping the server param entirely and paging through
            # the ENTIRE unfiltered city feed client-side-only - confirmed live
            # 2026-09-26 to burn through the whole max_results budget in the first
            # 13 pages without ever reaching a real, closer-by candidate further
            # down. So each selected room count now gets its OWN full paginated
            # scan with that value sent server-side, instead of one scan with no
            # rooms filter at all. A single value (or none - "неважно") still
            # takes exactly one scan, same as before.
            room_values: list[int | None] = list(criteria.rooms) if criteria.rooms else [None]
            # Each room-value sub-scan can now fail independently (one more
            # Cloudflare-timeout chance per value than the old single-scan
            # version had) - caught here per sub-scan rather than letting it
            # propagate straight out of search(), so one failing tier doesn't
            # throw away results already collected from another tier. Combined
            # into a single ScraperError at the end if anything failed, so
            # pipeline.py still sees ALL partial results together with one
            # user-facing warning.
            warnings: list[str] = []
            # Each room count gets an equal share of max_results instead of sharing
            # one pool first-come-first-served - otherwise the first count fills the
            # whole budget and the rest are never scanned at all (seen live
            # 2026-10-07: rooms=[1,2] returned 24 one-room listings and zero
            # two-room ones, same starvation class as the commute-filter cap).
            per_tier_budget = -(-max_results // len(room_values))
            # Listing ids already handled in this run (kept, rejected or known) - the same ad
            # can reappear on a later page when a bump shifts the pagination mid-scan, and a
            # later round (see pipeline.run_search) must not redo what an earlier one did.
            seen = seen_ids(self.source_name)
            for room_value in room_values:
                if _count_new(results) >= max_results:
                    break
                query_params = dict(base_query_params)
                if room_value is not None:
                    query_params["rooms"] = room_value
                try:
                    results.extend(
                        await self._scan_pages(
                            session,
                            query_params,
                            scan_label=f"rooms={room_value}" if room_value is not None else "all rooms",
                            expected_rooms=room_value,
                            criteria=criteria,
                            seen=seen,
                            max_results=min(per_tier_budget, max_results - _count_new(results)),
                        )
                    )
                except ScraperError as exc:
                    results.extend(exc.partial_results)
                    warnings.append(exc.message)

        if warnings:
            raise ScraperError(Message("msg.scraper.joined", {"parts": warnings}), partial_results=results)
        return results

    async def _scan_pages(
        self,
        session: AsyncSession,
        query_params: dict[str, int | str],
        *,
        scan_label: str,
        expected_rooms: int | None,
        criteria: SearchCriteria,
        seen: set[str],
        max_results: int,
    ) -> list[RawListing]:
        """One paginated scan with a fixed set of server-side query params - a
        search() call now makes one of these per selected room count (see
        search()'s comment), each with its own independent page counter and
        MAX_PAGES_SCANNED budget.
        """
        results: list[RawListing] = []
        new_found = 0  # max_results counts NEW listings only; known ones ride along for free
        exhausted = False  # the site ran out of listings for these filters (an empty page)
        out_of_time = False
        out_of_range = 0
        for page in range(1, MAX_PAGES_SCANNED + 1):
            if new_found >= max_results:
                break
            if deadline_passed():
                out_of_time = True
                break
            await _wait_for_global_rate_limit()

            # Only failures/timeouts got logged before this - a slow-but-successful
            # page or detail fetch left long silent gaps (confirmed live 2026-09-24:
            # minutes of nothing between log lines during a real scan), making the
            # whole scrape_source span look frozen in Logfire's live view even
            # though it's making progress. This fires before the potentially-slow
            # request, not after, so it's visible the moment a page starts, not just
            # when it finishes.
            logger.info(
                "ss.ge: scanning page %s for %s (%s new, %s known so far)",
                page, scan_label, new_found, len(results) - new_found,
            )
            report("msg.stage.ssge_page", scan=scan_label, page=page, found=new_found, known=len(results) - new_found)

            # Cloudflare in front of home.ss.ge appears to challenge requests
            # intermittently rather than blocking outright - the same request
            # (same IP, same client) succeeds most of the time but occasionally
            # just hangs until curl_cffi's timeout, since curl_cffi can't run
            # the JS challenge a real browser would solve transparently.
            # Confirmed live (2026-09-17): a manual retry of an identical,
            # just-failed request succeeded immediately. So one retry after a
            # short pause is worth it before giving up on the whole scan.
            for attempt in (1, 2):
                try:
                    response = await session.get(
                        SEARCH_URL,
                        params={**query_params, "page": page},
                        timeout=30,
                    )
                    if response.status_code >= 400:
                        raise SourceFormatError(Message("msg.scraper.http_error", {"source": "ss.ge", "status": response.status_code}))
                    items = self._extract_items(response.text)
                    break
                except Exception as exc:
                    timed_out = is_timeout_error(exc)
                    if attempt == 2:
                        # A flaky page even after a retry shouldn't throw away
                        # every match already found on earlier pages - stop
                        # scanning further but keep what we have, surfaced as a
                        # ScraperError, not just a log line: the search has
                        # to say that this source is incomplete.
                        if timed_out:
                            logger.error(
                                "TIMEOUT: ss.ge page %s (%s) timed out twice (30s each), stopping scan with %s results so far",
                                page, scan_label, new_found,
                            )
                        else:
                            logger.exception(
                                "Page %s (%s) failed twice, stopping scan with %s results so far",
                                page, scan_label, new_found,
                            )
                        reason = (
                            Message("msg.scraper.timeout_twice")
                            if timed_out
                            else Message("msg.scraper.error_with", {"error": reason_of(exc)})
                        )
                        raise ScraperError(
                            Message(
                                "msg.scraper.ssge_page_failed",
                                {"scan": scan_label, "page": page, "reason": reason, "found": new_found},
                            ),
                            partial_results=results,
                        ) from exc
                    else:
                        logger.warning(
                            "%s: ss.ge page %s (%s) failed (%s), retrying once",
                            "TIMEOUT" if timed_out else "ERROR", page, scan_label, exc,
                        )
                        await asyncio.sleep(3.0)

            if not items:
                exhausted = True
                break

            # The site's `rooms` param already changed meaning once without any
            # error (see the note near the top of this file) - a scan that quietly
            # fetches the wrong room count would just look like "few matches". If
            # NOT ONE item on the first page has the requested count, say so loudly.
            if (
                expected_rooms is not None
                and page == 1
                and not any(self._rooms_of(item) == expected_rooms for item in items)
            ):
                raise ScraperError(Message("msg.scraper.ssge_rooms_changed", {"scan": scan_label}), partial_results=results)

            if page == 1 and self._advanced_search(criteria):
                await self._verify_server_filters(session, items, criteria, scan_label)

            # Geocode this page's not-yet-evaluated candidates together (see warm_geocodes).
            await warm_geocodes(
                candidate.address_raw
                for candidate in (
                    self._to_raw_listing(item) for item in items if self._matches_filters(item, criteria.price_max, criteria.rooms, criteria.district)
                )
                if candidate.source_id not in seen and not is_known(self.source_name, candidate.source_id)
            )
            for item in items:
                if not self._matches_filters(item, criteria.price_max, criteria.rooms, criteria.district):
                    continue

                listing = self._to_raw_listing(item)
                if listing.source_id in seen:
                    continue
                seen.add(listing.source_id)

                # Already stored from an earlier search: no detail-page request and no slot of
                # the max_results budget. It is still returned (flagged) so the pipeline can
                # refresh its price / last-seen time from the search-result item, which has both.
                if is_known(self.source_name, listing.source_id):
                    listing.already_known = True
                    results.append(listing)
                    continue

                # The freshness cutoff, checked before the detail request instead of only in the
                # pipeline afterwards (a stale ad would otherwise cost a request to be thrown away).
                if is_too_old(listing.posted_at, criteria.max_listing_age_days):
                    continue

                # Out of commute range (a straight line already exceeds what the time limit allows):
                # skip it before its detail request and before it uses a max_results slot - on a
                # commute search most candidates used to be paid for and then dropped afterwards.
                if await beyond_commute_reach(listing):
                    out_of_range += 1
                    continue

                if criteria.require_new_renovation:
                    # The server already guaranteed it (advancedSearch) - label the listing the way the
                    # detail page would. Any other renovation label is filled in by enrich(), for the
                    # listings that end up in the results only.
                    listing.renovation = RENOVATION_STATE_NEW

                # Checked BEFORE counting toward max_results, not left to
                # pipeline.py's own post-scrape filter alone - see
                # BaseScraper.search()'s docstring for why (a scraper's own
                # max_results cap can otherwise exhaust itself on
                # long-term-only matches before ever reaching a real
                # short-term one further down the same scan).
                if criteria.exclude_year_lease and is_year_lease(listing.full_text):
                    continue
                if criteria.exclude_long_term_lease and is_long_term_lease(listing.full_text):
                    continue

                results.append(listing)
                new_found += 1
                if new_found >= max_results:
                    break

        logger.info(
            "ss.ge scan %s finished: %s new, %s already known, %s out of commute range",
            scan_label, new_found, len(results) - new_found, out_of_range,
        )
        # What stopped this scan - reported so the funnel can say "the limit cut it short"
        # instead of the result list silently being a prefix of what the site has.
        if out_of_time:
            note_truncation(self.source_name, scan_label, Message("msg.cut.time"), deeper=False)
        elif new_found >= max_results:
            note_truncation(self.source_name, scan_label, Message("msg.cut.budget_new", {"found": new_found, "limit": max_results}), deeper=True)
        elif not exhausted:
            note_truncation(
                self.source_name, scan_label, Message("msg.cut.pages", {"pages": MAX_PAGES_SCANNED}), deeper=False
            )
        return results
