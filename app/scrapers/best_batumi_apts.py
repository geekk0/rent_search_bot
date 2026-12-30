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

# A third, again-different Batumi Telegram template (checked live 2026-09-18) -
# separate class from BatumiTelegramScraper (@rentflat_batumi1) for the same
# reason that one is separate from TelegramChannelScraper: different agency,
# genuinely different post shape, not just different wording.

# Post template, checked against 12 live samples (2026-09-18), very consistent:
#
#   [Первая аренда❤️‍🔥]
#   #сдам на год <free-text intro mentioning the area/complex>
#
#   ✔️[<address> OR straight into the fields below - address is often just
#       omitted, checked live: roughly half the samples had no address bullet]
#   ✔️<area>м2
#   [✔️<N>+1]                      <- rooms, same "+1 for the living room"
#                                     convention as @rentflat_batumi1; often
#                                     absent too
#   [✔️<floor> этаж]
#   ✔️<free-text amenities, one per bullet - Центральное (heating), Духовка,
#      посудомойка, Балкон, Паркинг, ...>
#   ✔️<price>$ (первый и последний месяц / etc.)
#   Работаем по договору без комиссии🤝
#   [❌**СДАНА**❌]                 <- edited in once rented, same trick as
#                                     every other source's own "taken" marker
#
#   [Еще больше ... вариантов ...](https://t.me/bestbatumiapts)
#   Все детали в лс или по ...
#   #аренда
#
# No internal id anywhere (unlike @rentflat_batumi1's "#сдаю <n>" or
# @tbilisi_rent_ge's "ID: <n>") - source_id falls back to the Telegram message
# id, so a bumped repost of the same apartment will be treated as a new
# listing rather than caught by the exact source+source_id dedup fast-path.
# Accepted tradeoff for now: the fuzzy geo+area+price dedup in dedup.py still
# has a shot at catching it when an address is present.
#
# "#сдам на год" is baked into almost every post's own first line - this
# channel is, like @rentflat_batumi1, dominated by year-long-only leases
# (12/12 checked samples said so) - exactly what the user's exclude_year_lease
# filter (pipeline.py) is for; no special-casing needed here since it already
# reads RawListing.full_text generically.
_TAKEN_RE = re.compile(r"сдана", re.IGNORECASE)
_PRICE_RE = re.compile(r"(\d{2,6})\s*\$")
_AREA_RE = re.compile(r"(\d+)\s*м2", re.IGNORECASE)
_FLOOR_RE = re.compile(r"(\d+)\s*этаж", re.IGNORECASE)
_ROOMS_RE = re.compile(r"^(\d+)\s*\+\s*1$")
_STUDIO_RE = re.compile(r"студи", re.IGNORECASE)
_BULLET_PREFIX = "✔️"

DEFAULT_MAX_MESSAGE_AGE_DAYS = 7
MAX_MESSAGES_SCANNED = 1500


def _extract_bullets(text: str) -> list[str]:
    bullets = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(_BULLET_PREFIX):
            content = line.removeprefix(_BULLET_PREFIX).strip()
            if content:
                bullets.append(content)
    return bullets


def _looks_like_a_field(bullet: str) -> bool:
    """True if a bullet is area/floor/rooms/price, i.e. NOT a plausible address."""
    return bool(
        _AREA_RE.search(bullet)
        or _FLOOR_RE.search(bullet)
        or _ROOMS_RE.match(bullet.replace(" ", ""))
        or re.match(r"^\d+\s*\$", bullet)
    )


class BestBatumiAptsScraper(BaseScraper):
    source_name = "telegram_batumi_best"
    # What the channel history is searched for - only posts containing it are read (and what
    # scripts/check_sources.py uses to look at the same posts).
    search_term = "сдам"

    def __init__(self, channel: str) -> None:
        self.channel = channel

    def is_taken(self, text: str) -> bool:
        return bool(_TAKEN_RE.search(text))

    def _parse_message(self, message: Message) -> RawListing | None:
        text = message.text
        if not text:
            return None

        if self.is_taken(text):
            return None

        price_match = _PRICE_RE.search(text)
        area_match = _AREA_RE.search(text)
        if not price_match or not area_match:
            # Missing the two fields every real post here has - not a listing
            # (or a template drift this hasn't been updated for). Skip.
            return None

        floor_match = _FLOOR_RE.search(text)
        rooms = 1 if _STUDIO_RE.search(text) else None
        for bullet in _extract_bullets(text):
            rooms_match = _ROOMS_RE.match(bullet.replace(" ", ""))
            if rooms_match:
                rooms = int(rooms_match.group(1)) + 1
                break

        address_raw = None
        bullets = _extract_bullets(text)
        if bullets and not _looks_like_a_field(bullets[0]):
            address_raw = bullets[0]

        return RawListing(
            source=self.source_name,
            source_id=str(message.id),  # no internal id on this source - see module comment
            url=f"https://t.me/{self.channel}/{message.id}",
            price=int(price_match.group(1)),
            price_currency="USD",
            area_m2=float(area_match.group(1)),
            rooms=rooms,
            floor=int(floor_match.group(1)) if floor_match else None,
            floor_total=None,
            address_raw=address_raw,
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
