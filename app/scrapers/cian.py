import asyncio
import logging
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
from app.services.scan_context import deadline_passed, is_known, note_truncation, report, seen_ids
from app.services.text_heuristics import mentions_new_renovation

logger = logging.getLogger(__name__)

SEARCH_API_URL = "https://api.cian.ru/search-offers/v2/search-offers-desktop/"
MAX_PAGES_SCANNED = 20  # safety cap, same reasoning as ss_ge.py

# Checked live 2026-09-18, no Cloudflare challenge encountered (unlike ss.ge -
# the earlier `cloudscraper` dependency here was speculative, never actually
# validated against the live site; curl_cffi alone got clean 200s repeatedly).
# Kept a rate limit anyway - courteous default, and this endpoint is still a
# real third-party API even without a JS challenge in front of it.
#
# api.cian.ru accepts a POST body shaped exactly like the `jsonQuery` object
# embedded in the site's own search page HTML - reusing that directly instead
# of scraping the page's embedded JS config (which is a deeply nested,
# string-encoded blob, unlike ss.ge's clean __NEXT_DATA__). Response is plain
# JSON at data.offersSerialized - no HTML/JS parsing needed at all.
#
# Verified live which of the site's own filters are actually reliable server-
# side (same discipline as ss.ge - don't trust a filter param just because it
# exists): `room` (terms) and `price` (range, `lte`) both came back exactly
# right in a live check (rooms strictly {1,2}, price strictly <=100000) - kept
# as client-side safety nets anyway, but trusted enough to send server-side
# and cut down how many pages need scanning.
#
# `roomsCount` is the TOTAL room count directly - no ss.ge-style "+1 for the
# living room" adjustment needed here.
#
# Freshness trap (same shape as ss.ge's createDate-vs-orderDate mixup, caught
# BEFORE writing this, not after): `creationDate` is the offer's original
# creation date, which can be over a year old even for an actively-bumped
# listing - `addedTimestamp` (a Unix timestamp, UTC) is what actually reflects
# the last bump/republish and matches the site's own human-readable "added"
# field (checked live: addedTimestamp converted to Moscow time landed on the
# same day/minute as "сегодня, 14:30"). Use addedTimestamp for posted_at, not
# creationDate.
#
# `bargainTerms.leaseTermType` is a genuinely clean structured field for lease
# length - "longTerm" vs "fewMonths" seen live - unlike ss.ge/Telegram sources
# where this needed free-text heuristics. Fed into RawListing.full_text as a
# recognizable phrase ("Долгосрочная аренда.") so pipeline.py's existing
# cross-source _is_long_term_lease() heuristic (which already matches
# "долгосрочн") picks it up without needing a separate structured code path.
#
# `decoration` and `offerFeatureLabels`/`offerFeatureLabelsV2` on the OFFER
# object are empty/null across every offer checked live - useless as response
# fields. BUT the site's own "Ещё фильтры" panel (checked live 2026-09-18,
# after the free-text version of this filter was undercounting badly - see
# text_heuristics.py) has real structured filters for exactly these, whose
# query params were read straight off the resulting URL after checking each
# box in the UI:
#   - "Ремонт": Неважно / Без ремонта / Косметический / Евроремонт / Дизайнерский
#     -> `repair` (terms) - codes 3 (Евроремонт) and 4 (Дизайнерский) confirmed
#     live (checked the URL after selecting each in the UI); "новый ремонт"
#     isn't a literal option here, so require_new_renovation maps to "the two
#     good tiers", not an exact label match.
#   - "Удобства" checkboxes -> `internet` (term=1), `tv` (term=1), `wm`
#     (term=1, washing machine) - each confirmed the same way.
# These can't be cross-checked against the returned offer data (no field
# reflects them back), unlike price/room which DO show up in the response and
# got verified that way - trusted here because they're the site's own
# canonical filter definitions with directionally-sensible result counts at
# every combination tried (26149 -> 20728 with internet -> 8215 adding
# Евроремонт -> 1231 adding tv+wm+Дизайнерский). No client-side re-check is
# possible for these four the way ss.ge/other sources get one - documented as
# a deliberate exception, not an oversight.
_RATE_LIMIT = GlobalRateLimit(data_path(".cian_rate_limit"), interval=2.0)


async def _wait_for_global_rate_limit() -> None:
    await _RATE_LIMIT.wait()


class CianScraper(BaseScraper):
    source_name = "cian"

    def __init__(self, region_id: int) -> None:
        self.region_id = region_id

    @staticmethod
    def _offer_is_plausible(offer) -> bool:
        return (
            isinstance(offer, dict)
            and offer.get("cianId") is not None
            and bool((offer.get("bargainTerms") or {}).get("price"))
        )

    def _extract_offers(self, response) -> list[dict]:
        """The offers of a search response. An empty list means the search really has no more
        results; anything that is not the expected payload raises - Cian answers a blocked client
        with a captcha HTML page and status 200, which used to surface as "Expecting value"."""
        if response.status_code >= 400:
            raise SourceFormatError(Message("msg.scraper.http_error", {"source": "Cian", "status": response.status_code}))
        try:
            payload = response.json()
        except ValueError:
            if "captcha" in response.text[:3000].lower():
                raise SourceBlocked(Message("msg.scraper.cian_captcha")) from None
            raise SourceFormatError(Message("msg.scraper.cian_not_json")) from None
        data = payload.get("data") if isinstance(payload, dict) else None
        offers = data.get("offersSerialized") if isinstance(data, dict) else None
        if not isinstance(offers, list):
            raise SourceFormatError(Message("msg.scraper.cian_no_offers"))
        require_plausible_items("Cian", offers, self._offer_is_plausible)
        return offers

    def _district_of(self, offer: dict) -> str | None:
        # For DISPLAY (Listing.district) - the raion (~65+ seen live) is the
        # more specific, useful-to-a-human level. Matching a search's district
        # filter is a separate, coarser concern - see _district_match_candidates.
        geo = offer.get("geo") or {}
        for item in geo.get("address") or []:
            if item.get("type") == "raion":
                return item.get("name")
        return None

    def _district_match_candidates(self, offer: dict) -> list[str]:
        # Moscow has 125+ raions - too many for a button keyboard (Tbilisi's
        # 25 and Batumi's 12 already push it), so the /search dialog offers
        # the 11 broader okrugs instead (checked live 2026-09-18: a stable,
        # small set). Match against BOTH levels though, not just okrug - a
        # raion name still counts as a hit if it's ever typed/matched some
        # other way, same "match anything plausible" spirit as ss.ge's own
        # district fallback.
        geo = offer.get("geo") or {}
        return [
            item.get("name")
            for item in geo.get("address") or []
            if item.get("type") in ("okrug", "raion") and item.get("name")
        ]

    def _matches_filters(
        self, offer: dict, price_max: int | None, rooms: list[int] | None, district: list[str] | None
    ) -> bool:
        price = (offer.get("bargainTerms") or {}).get("price")
        if not price:
            return False
        if price_max and price > price_max:
            return False
        if rooms and offer.get("roomsCount") not in rooms:
            return False
        if district:
            candidates = [c.lower() for c in self._district_match_candidates(offer)]
            if not candidates or not any(
                any(d.lower() in c or c in d.lower() for c in candidates) for d in district
            ):
                return False
        return True

    def _to_raw_listing(self, offer: dict) -> RawListing:
        bargain = offer.get("bargainTerms") or {}
        geo = offer.get("geo") or {}
        coordinates = geo.get("coordinates") or {}
        description = offer.get("description") or ""

        added_ts = offer.get("addedTimestamp")
        posted_at = datetime.fromtimestamp(added_ts, tz=timezone.utc).replace(tzinfo=None) if added_ts else None

        is_long_term = bargain.get("leaseTermType") == "longTerm"
        full_text = f"{description} {'Долгосрочная аренда.' if is_long_term else ''}".strip()

        return RawListing(
            source=self.source_name,
            source_id=str(offer["cianId"]),
            url=offer.get("fullUrl") or f"https://www.cian.ru/rent/flat/{offer['cianId']}/",
            price=int(bargain.get("price") or 0),
            price_currency="RUB",
            area_m2=float(offer["totalArea"]) if offer.get("totalArea") else None,
            rooms=offer.get("roomsCount"),
            floor=offer.get("floorNumber"),
            floor_total=(offer.get("building") or {}).get("floorsCount"),
            address_raw=geo.get("userInput"),
            district=self._district_of(offer),
            description_text=description or None,
            posted_at=posted_at,
            # Display-only best-effort guess (the real filtering for this
            # happens server-side via `repair`, see search() - the category
            # itself isn't exposed back in the offer data to confirm this
            # against, so don't rely on this field for filtering here).
            renovation="Новый ремонт" if mentions_new_renovation(description) else None,
            raw_json=offer,
            lat=coordinates.get("lat"),
            lon=coordinates.get("lng"),
            full_text=full_text or None,
        )

    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        results: list[RawListing] = []
        new_found = 0  # max_results counts NEW listings only; known ones ride along for free
        seen = seen_ids(self.source_name)
        exhausted = False
        out_of_time = False
        json_query: dict = {
            "_type": "flatrent",
            "engine_version": {"type": "term", "value": 2},
            "region": {"type": "terms", "value": [self.region_id]},
            # Without this, the API defaults to Cian's own "По умолчанию"
            # ranking (checked live 2026-09-18: no `sort` key at all in the
            # site's own searchConditions for that option) - an undocumented
            # mix of paid promotion + relevance, not freshness. With our own
            # max_results cap per source, that risked never reaching genuinely
            # new unpromoted listings. `creation_date_desc` is the exact value
            # the site's own "По дате добавления (сначала новые)" sends.
            "sort": {"type": "term", "value": "creation_date_desc"},
            # `for_day` isn't a boolean "exclude daily rentals" the way "!1"
            # first looks - checked live 2026-09-18 via the site's own "Срок
            # аренды" filter (Неважно/От года/На несколько месяцев): value "2"
            # means "few months only" and came back 28/28 leaseTermType=
            # "fewMonths" - a real server-side equivalent of exclude_year_lease,
            # confirmed by the site's own URL changing to a different `type=`
            # path segment when this option is picked. "!1" (not-daily) alone
            # returns a MIX of longTerm/fewMonths - it only excludes daily
            # rentals, it does NOT mean "long-term only" the way the original
            # code here assumed.
            #
            # exclude_long_term_lease (>6 months) can't be
            # distinguished from exclude_year_lease (>=12 months) here - Cian's
            # own leaseTermType is only ever "longTerm"/"fewMonths", never an
            # actual month count, so there's no finer server-side filter to ask
            # for. Either flag being set sends the same "2" - this source just
            # can't tell a 7-month listing from a 1-month one.
            "for_day": {"type": "term", "value": "2" if (criteria.exclude_year_lease or criteria.exclude_long_term_lease) else "!1"},
        }
        if criteria.price_max:
            json_query["price"] = {"type": "range", "value": {"lte": criteria.price_max}}
        if criteria.rooms:
            json_query["room"] = {"type": "terms", "value": criteria.rooms}
        if criteria.require_new_renovation:
            json_query["repair"] = {"type": "terms", "value": [3, 4]}  # Евроремонт, Дизайнерский
        if criteria.require_internet:
            json_query["internet"] = {"type": "term", "value": 1}
        if criteria.require_tv:
            json_query["tv"] = {"type": "term", "value": 1}
        if criteria.require_washing_machine:
            json_query["wm"] = {"type": "term", "value": 1}

        async with AsyncSession(impersonate="chrome124") as session:
            for page in range(1, MAX_PAGES_SCANNED + 1):
                if new_found >= max_results:
                    break
                if deadline_passed():
                    out_of_time = True
                    break
                await _wait_for_global_rate_limit()
                report("msg.stage.cian_page", page=page, found=new_found, known=len(results) - new_found)

                for attempt in (1, 2):
                    try:
                        response = await session.post(
                            SEARCH_API_URL,
                            json={"jsonQuery": {**json_query, "page": {"type": "term", "value": page}}},
                            timeout=30,
                        )
                        offers = self._extract_offers(response)
                        break
                    except Exception as exc:
                        timed_out = is_timeout_error(exc)
                        # A bot check is about this client, not a hiccup: asking again at once
                        # only adds a request (and Cian's own page says to expect it to persist).
                        if attempt == 2 or isinstance(exc, SourceBlocked):
                            # A ScraperError, not just a log line (same as ss_ge.py):
                            # the search has to say that this source is incomplete.
                            # Whatever was found so far is kept.
                            if timed_out:
                                logger.error(
                                    "TIMEOUT: Cian page %s timed out twice (30s each), stopping scan with %s results so far",
                                    page, new_found,
                                )
                            else:
                                logger.exception(
                                    "Page %s failed twice, stopping scan with %s results so far", page, new_found
                                )
                            reason = (
                                Message("msg.scraper.timeout_twice")
                                if timed_out
                                else Message("msg.scraper.error_with", {"error": reason_of(exc)})
                            )
                            raise ScraperError(
                                Message("msg.scraper.cian_page_failed", {"page": page, "reason": reason, "found": new_found}),
                                partial_results=results,
                            ) from exc
                        else:
                            logger.warning(
                                "%s: Cian page %s failed (%s), retrying once",
                                "TIMEOUT" if timed_out else "ERROR", page, exc,
                            )
                            await asyncio.sleep(3.0)

                if not offers:
                    exhausted = True
                    break

                await warm_geocodes(
                    candidate.address_raw
                    for candidate in (self._to_raw_listing(o) for o in offers if self._matches_filters(o, criteria.price_max, criteria.rooms, criteria.district))
                    if candidate.source_id not in seen and not is_known(self.source_name, candidate.source_id)
                )
                for offer in offers:
                    if not self._matches_filters(offer, criteria.price_max, criteria.rooms, criteria.district):
                        continue
                    # require_new_renovation/internet/tv/washing_machine are
                    # already applied server-side (json_query above) - not
                    # re-checked here, since the offer data doesn't expose a
                    # field to check them against (see the module comment).
                    if criteria.require_balcony and not (offer.get("balconiesCount") or 0) > 0:
                        continue

                    listing = self._to_raw_listing(offer)
                    if listing.source_id in seen:
                        continue
                    seen.add(listing.source_id)

                    # Already stored from an earlier search: returned (flagged) so the pipeline
                    # can refresh its price / last-seen time, but it must not use up a slot of
                    # max_results - same reasoning as ss_ge.py. Stale offers are skipped here too:
                    # no request to save on Cian, but they would burn the same budget.
                    if is_known(self.source_name, listing.source_id):
                        listing.already_known = True
                        results.append(listing)
                        continue
                    if is_too_old(listing.posted_at, criteria.max_listing_age_days):
                        continue
                    if await beyond_commute_reach(listing):
                        continue  # cannot make the commute limit - keep the budget for ones that can

                    results.append(listing)
                    new_found += 1
                    if new_found >= max_results:
                        break

        if out_of_time:
            note_truncation(self.source_name, "", Message("msg.cut.time"), deeper=False)
        elif new_found >= max_results:
            note_truncation(self.source_name, "", Message("msg.cut.budget_new", {"found": new_found, "limit": max_results}), deeper=True)
        elif not exhausted:
            note_truncation(self.source_name, "", Message("msg.cut.pages", {"pages": MAX_PAGES_SCANNED}), deeper=False)
        return results
