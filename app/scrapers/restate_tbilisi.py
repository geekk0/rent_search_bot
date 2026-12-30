import logging
import re
from datetime import datetime, timedelta, timezone

from telethon.tl.custom.message import Message

from app.criteria import SearchCriteria
from app.scrapers.telegram_session import telegram_client
from app.scrapers.base import BaseScraper, RawListing
from app.services.scan_context import note_message_scan
from app.services.text_heuristics import (
    is_long_term_lease,
    is_year_lease,
    mentions_new_renovation,
)

logger = logging.getLogger(__name__)


# @restate_tbilisi_arenda (agency @example_realtor) posts one apartment per
# album (photos + one caption), same "~90% of raw history is bare photos"
# shape as @tbilisi_rent_ge - confirmed live 2026-09-21 (1500 raw messages ->
# only 158 actual listing posts). Server-side search="Площадь" (present in
# every real listing, confirmed to actually filter server-side unlike a raw
# scan) is the anchor here instead of tbilisi_rent_ge's "ID:" - this channel
# doesn't use that marker.
#
# Real template, checked live against ~65 listing posts (2026-09-21):
#
#   N <internal id>
#
#   📍 Город: #Тбилиси
#   📍 Район: #<District>
#   📐Площадь: <N> м2
#   💭Описание:
#   <street address, next non-empty line>
#   <N> комнаты , <M> спальни [| <K> санузла]
#   Этаж <F>/<T>
#   [Балкон | 2 балкона | Паркинг | N кондиционер(а/ов) | Терраса | ...]
#   [Посудомоечная машина] [Стиральная , сушильная машина]
#   💰 Цена: <N> $
#   #до<N> [#до<M>]  (auto price-bracket tags, not real data)
#
#   Записаться на просмотр - @example_realtor
#
# "N <id>" is this agency's own internal id, reused on repost (confirmed live:
# id 3698 posted 2026-08-30 at $1700, reposted 2026-09-16 at $1600, otherwise
# identical) - used as source_id so the pipeline's exact-match dedup catches
# reposts as a price update instead of a duplicate new listing, same as every
# other source here.
#
# What's NOT structured/reliable here:
# - No coordinates anywhere (unlike tbilisi_rent_ge's Yandex map link) - only
#   a bare street name, and always without the city ("улица Читая, 21", never
#   "Тбилиси, улица Читая, 21"). Geocoding that street name alone risks
#   resolving to a same-named street in a totally different city (this is
#   exactly what happened live with an old "Дадиани 5" search address that had
#   no city qualifier, producing a wildly wrong distance) - address_raw is
#   built as "Тбилиси, <street>" explicitly to avoid repeating that.
# - No renovation/internet/washing-machine/TV signal worth filtering on,
#   checked live over 65 listing posts: "ремонт" 0 hits, "Интернет" 0 hits,
#   "Стиральная" 1 hit, TV mentioned only twice and only as free text ("2
#   телевизора" / "и телевизор"), never a clean tagged amenity the way
#   tbilisi_rent_ge's "✅ Smart TV | ..." line is - so, same reasoning as
#   tbilisi_rent_ge's require_internet/require_washing_machine, but extended
#   to require_tv too here since this channel has no equivalent clean tag:
#   none of require_new_renovation/require_internet/require_washing_machine/
#   require_tv are checked for this source. renovation is still populated
#   from the free-text heuristic for display when it DOES catch something.
# - No "rented/taken" marker at all (unlike tbilisi_rent_ge's "❗️СДАНО❗️"
#   message edit) - checked live for common Russian equivalents (снят,
#   брониров, сдали, etc.), zero hits across 1500 scanned messages. A repost
#   with an unchanged id is indistinguishable from "still available" here;
#   same accepted limitation as every source without a taken marker.
# - District text isn't always a single hashtag word - "#Сан зона" (with a
#   literal space) was seen live for the same neighborhood registry.py's
#   KNOWN_DISTRICTS lists as "Санзона" (no space, sourced from ss.ge's own
#   data) - _matches_filters() strips ALL whitespace before comparing so this
#   doesn't silently fail to match.
_ID_RE = re.compile(r"N\s*(\d+)")
_PRICE_RE = re.compile(r"Цена:\s*(\d+)\s*\$")
_DISTRICT_RE = re.compile(r"Район:\s*#?(.+)")
_AREA_RE = re.compile(r"Площадь:\s*(\d+)\s*м2")
_FLOOR_RE = re.compile(r"Этаж\s*(\d+)\s*/\s*(\d+)")
_ROOMS_RE = re.compile(r"(\d+)\s*комнат")

DEFAULT_MAX_MESSAGE_AGE_DAYS = 7
MAX_MESSAGES_SCANNED = 1500


def _extract_address(text: str) -> str | None:
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if "Описание" not in line:
            continue
        after_colon = line.split("Описание:", 1)
        if len(after_colon) == 2 and after_colon[1].strip():
            return after_colon[1].strip()
        for next_line in lines[i + 1 :]:
            stripped = next_line.strip()
            if stripped:
                return stripped
    return None


class RestateTbilisiScraper(BaseScraper):
    source_name = "restate_tbilisi"
    # What the channel history is searched for - only posts containing it are read (and what
    # scripts/check_sources.py uses to look at the same posts).
    search_term = "Площадь"

    def __init__(self, channel: str = "restate_tbilisi_arenda") -> None:
        self.channel = channel

    def _parse_message(self, message: Message) -> RawListing | None:
        text = message.text
        if not text:
            return None

        id_match = _ID_RE.search(text)
        price_match = _PRICE_RE.search(text)
        address = _extract_address(text)
        if not id_match or not price_match or not address:
            # Not a listing post (or a template change this hasn't been
            # updated for) - skip rather than guess.
            return None

        district_match = _DISTRICT_RE.search(text)
        area_match = _AREA_RE.search(text)
        floor_match = _FLOOR_RE.search(text)
        rooms_match = _ROOMS_RE.search(text)

        return RawListing(
            source=self.source_name,
            source_id=id_match.group(1),
            url=f"https://t.me/{self.channel}/{message.id}",
            price=int(price_match.group(1)),
            price_currency="USD",
            area_m2=float(area_match.group(1)) if area_match else None,
            rooms=int(rooms_match.group(1)) if rooms_match else None,
            floor=int(floor_match.group(1)) if floor_match else None,
            floor_total=int(floor_match.group(2)) if floor_match else None,
            address_raw=f"Тбилиси, {address}",
            district=district_match.group(1).strip() if district_match else None,
            description_text=text,
            posted_at=message.date.replace(tzinfo=None) if message.date else None,
            # Best-effort free-text hint, not a structured field - see the
            # module-level comment on why this almost never fires here.
            renovation="Новый ремонт" if mentions_new_renovation(text) else None,
            raw_json={"telegram_message_id": message.id, "text": text},
            full_text=text,
        )

    def _has_balcony(self, text: str) -> bool:
        return "балкон" in text.lower()

    def _matches_filters(
        self,
        listing: RawListing,
        price_max: int | None,
        rooms: list[int] | None,
        district: list[str] | None,
    ) -> bool:
        if price_max and listing.price > price_max:
            return False
        if rooms and listing.rooms not in rooms:
            return False
        if district:
            # Whitespace-insensitive - this channel writes some district names
            # with a literal space ("Сан зона") where registry.py's
            # KNOWN_DISTRICTS (sourced from ss.ge) has none ("Санзона") - see
            # module comment.
            listing_district = (listing.district or "").lower().replace(" ", "")
            if not listing_district or not any(
                d.lower().replace(" ", "") in listing_district or listing_district in d.lower().replace(" ", "")
                for d in district
            ):
                return False
        return True

    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        age_cutoff_days = criteria.max_listing_age_days if criteria.max_listing_age_days else DEFAULT_MAX_MESSAGE_AGE_DAYS
        cutoff = datetime.now(timezone.utc) - timedelta(days=age_cutoff_days)

        results: list[RawListing] = []
        async with telegram_client() as client:
            scanned = 0
            reached_age_cutoff = False
            async for message in client.iter_messages(self.channel, search=self.search_term, limit=MAX_MESSAGES_SCANNED):
                scanned += 1
                if message.date and message.date < cutoff:
                    reached_age_cutoff = True
                    break

                listing = self._parse_message(message)
                if listing is None:
                    continue

                if not self._matches_filters(listing, criteria.price_max, criteria.rooms, criteria.district):
                    continue
                if criteria.require_balcony and not self._has_balcony(listing.full_text):
                    continue
                # require_central_heating joins the list below:
                # prose rarely names it, so a missing mention would reject nearly
                # everything (restate returned 0 of 159 messages with it on).
                # require_new_renovation/require_internet/require_washing_machine/
                # require_tv are deliberately NOT checked for this source - see
                # the module-level comment (no clean tagged-amenity signal here,
                # unlike tbilisi_rent_ge).

                # Checked BEFORE counting toward max_results - see
                # BaseScraper.search()'s docstring for why.
                if criteria.exclude_year_lease and is_year_lease(listing.full_text):
                    continue
                if criteria.exclude_long_term_lease and is_long_term_lease(listing.full_text):
                    continue

                results.append(listing)
                if len(results) >= max_results:
                    break

        logger.info("Scanned %s messages, found %s matching listings", scanned, len(results))
        note_message_scan(
            self.source_name, scanned=scanned, limit=MAX_MESSAGES_SCANNED,
            reached_age_cutoff=reached_age_cutoff, found=len(results), max_results=max_results,
        )
        return results
