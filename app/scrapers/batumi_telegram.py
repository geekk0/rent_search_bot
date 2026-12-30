import logging
import re
from datetime import datetime, timedelta, timezone

from telethon.tl.custom.message import Message

from app.criteria import SearchCriteria
from app.scrapers.telegram_session import telegram_client
from app.scrapers.base import BaseScraper, RawListing
from app.services.scan_context import note_message_scan
from app.services.text_heuristics import is_long_term_lease, is_year_lease, mentions_new_renovation

logger = logging.getLogger(__name__)

# Separate session file, separate class from TelegramChannelScraper - checked
# live 2026-09-17: @rentflat_batumi1's posts follow a COMPLETELY different
# template from @tbilisi_rent_ge (different agency, not just different
# wording), so reusing the same regexes would have silently matched nothing
# (no "ID:", no "Район:" hashtag, no "Цена: $" prefix, no map link at all).
# Sharing one TelegramChannelScraper with conditional parsing branches would
# have been harder to read than two small dedicated classes - same call this
# project already made for cian.py vs ss_ge.py being separate scrapers.

# Post template, checked live (2026-09-17):
#
#   #сдаю <internal id>
#   📍<address>[ (<floor> этаж)]
#   ▫️ <rooms as "N+1" or "Студио"> , <area>м2 [, <floor> этаж]
#   ▫️ <free-text amenities/description, no fixed structure at all>
#   ▫️ сдаётся/сдача на <N> месяцев | сдаётся на год
#   💵/💳 <price>$
#   ...
#   [🔒/🔐/🔑 квартира сдана]   <- edited in once rented, same trick as
#                                  @tbilisi_rent_ge's "СДАНО", different marker
#
# No map link here (unlike @tbilisi_rent_ge) - lat/lon stay None, pipeline.py
# geocodes address_raw the normal way. No district tag either - district
# filtering can't be confirmed for this source at all (see _matches_filters).
#
# "N+1" is the local convention for room count: N bedrooms + 1 living room,
# e.g. "1+1" = a 1-bedroom with a separate living room = 2 total rooms - same
# "+1 for the living room" idea as ss.ge's numberOfBedrooms, just written
# directly in the ad instead of needing to be derived.
_ID_RE = re.compile(r"#сдаю\s*(\d+)")
_TAKEN_RE = re.compile(r"квартира\s+сдана", re.IGNORECASE)
_PRICE_RE = re.compile(r"(\d{2,6})\s*\$")
_ADDRESS_RE = re.compile(r"📍\s*([^\n(]+)")
_STUDIO_RE = re.compile(r"студио", re.IGNORECASE)
_ROOMS_RE = re.compile(r"(\d+)\s*\+\s*1\b")
_AREA_RE = re.compile(r"(\d+)\s*(?:м2|кв\.?\s*м)", re.IGNORECASE)
_FLOOR_RE = re.compile(r"(\d+)\s*этаж", re.IGNORECASE)

DEFAULT_MAX_MESSAGE_AGE_DAYS = 7
MAX_MESSAGES_SCANNED = 1500


class BatumiTelegramScraper(BaseScraper):
    source_name = "telegram_batumi"
    # What the channel history is searched for - only posts containing it are read (and what
    # scripts/check_sources.py uses to look at the same posts).
    search_term = "сдаю"

    def __init__(self, channel: str) -> None:
        self.channel = channel

    def is_taken(self, text: str) -> bool:
        return bool(_TAKEN_RE.search(text))

    def _parse_message(self, message: Message) -> RawListing | None:
        text = message.text
        if not text:
            return None

        # Same trick as @tbilisi_rent_ge's "СДАНО" - the channel edits the post
        # in place once the apartment is rented, rather than deleting it.
        if self.is_taken(text):
            return None

        id_match = _ID_RE.search(text)
        price_match = _PRICE_RE.search(text)
        address_match = _ADDRESS_RE.search(text)
        if not id_match or not price_match or not address_match:
            return None

        if _STUDIO_RE.search(text):
            rooms = 1
        else:
            rooms_match = _ROOMS_RE.search(text)
            rooms = int(rooms_match.group(1)) + 1 if rooms_match else None

        area_match = _AREA_RE.search(text)
        floor_match = _FLOOR_RE.search(text)

        return RawListing(
            source=self.source_name,
            source_id=id_match.group(1),
            url=f"https://t.me/{self.channel}/{message.id}",
            price=int(price_match.group(1)),
            price_currency="USD",
            area_m2=float(area_match.group(1)) if area_match else None,
            rooms=rooms,
            floor=int(floor_match.group(1)) if floor_match else None,
            floor_total=None,  # this template never gives a "X/Y этаж" total
            address_raw=address_match.group(1).strip(" ,"),
            district=None,  # no structured district tag on this source at all
            description_text=text,
            posted_at=message.date.replace(tzinfo=None) if message.date else None,
            renovation="Новый ремонт" if mentions_new_renovation(text) else None,
            raw_json={"telegram_message_id": message.id, "text": text},
            full_text=text,
        )

    def _has_tv(self, text: str) -> bool:
        lowered = text.lower()
        return "телевизор" in lowered or "smart tv" in lowered

    def _has_balcony(self, text: str) -> bool:
        return "балкон" in text.lower()

    def _has_washing_machine(self, text: str) -> bool:
        return "стиральн" in text.lower()

    def _has_internet(self, text: str) -> bool:
        lowered = text.lower()
        return "wifi" in lowered or "wi-fi" in lowered or "интернет" in lowered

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
            # This source never tags a district at all - can't confirm a
            # match, exclude rather than guess (same as every other source).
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

                text = message.text
                # First pass at checking these for this source -
                # everything here is unstructured free text, no tagged
                # amenity list like ss.ge or even @tbilisi_rent_ge's "✅ ..."
                # line. Unlike @tbilisi_rent_ge, NOT skipping these outright -
                # there wasn't yet a live search showing they reject nearly
                # everything for THIS channel. If that turns out to be the
                # case here too, treat it the same way (see telegram_channel.py).
                if criteria.require_tv and not self._has_tv(text):
                    continue
                if criteria.require_balcony and not self._has_balcony(text):
                    continue
                if criteria.require_washing_machine and not self._has_washing_machine(text):
                    continue
                if criteria.require_internet and not self._has_internet(text):
                    continue
                if criteria.require_new_renovation and listing.renovation is None:
                    continue

                # Checked BEFORE counting toward max_results - see
                # BaseScraper.search()'s docstring for why (pipeline.py's own
                # post-scrape filter alone can starve on a small max_results,
                # exactly what happened live on Cian for this same reason -
                # this channel is dominated by year-long leases too).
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
