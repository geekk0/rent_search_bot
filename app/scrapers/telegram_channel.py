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

# Reading a public channel's message history via Telethon (MTProto) is a normal,
# non-adversarial operation - unlike site scraping, Telegram doesn't fight this.
# BUT this needs a userbot session (your own phone number, not the bot token), created
# once interactively - see README (Setup) - and shared by every search through
# telegram_session.telegram_client(), which also makes searches take turns on it.

# @tbilisi_rent_ge posts one apartment per *album* (several photo messages sharing
# one caption), so only ~1 in 10 messages in the raw history actually carries the
# structured listing text - the rest are bare photos. A naive iter_messages()
# over everything wastes ~90% of its fetching on photos we'll immediately throw
# away, and burning through thousands of messages that way is what triggers
# Telegram's flood-wait throttling (confirmed live 2026-09-17: three back-to-back
# full-depth scans in one debugging session went 8s -> 29s -> 32s, Telethon's own
# automatic flood-wait backoff kicking in and growing each time).
#
# Fixed by using Telegram's own server-side text search (`search="ID:"`, every
# real listing post contains this) instead of iterating raw history - confirmed
# live: 500/500 messages returned this way were genuine listing posts (vs ~1/10
# scanning raw history), in 1.6s. This is why MAX_MESSAGES_SCANNED can stay
# modest despite needing to reach a multi-day cutoff - it's now counting
# listings, not 90%-wasted raw messages.
#
# Bounded by AGE, not just count: this channel's own
# listings are typically stale/rented within about a week regardless of the
# "СДАНО" edit (which isn't always applied promptly) - so scanning deep into
# older history mostly just burns time on posts not worth surfacing anyway.
# Reuses SearchConfig.max_listing_age_days - the same "объявления не старше N
# дней" value the user already sets in the /search dialog - rather than a
# second, separate age knob; DEFAULT_MAX_MESSAGE_AGE_DAYS only applies when
# that search didn't set one at all (max_listing_age_days=None, "не важно").
# iter_messages() returns newest-first, so once one message is older than the
# cutoff, everything after it is guaranteed older too - safe to stop entirely
# rather than only skip that one message. MAX_MESSAGES_SCANNED stays as an
# outer safety net (a very high-volume day, or a bug in the age check).
DEFAULT_MAX_MESSAGE_AGE_DAYS = 7
MAX_MESSAGES_SCANNED = 1500

# Checked live against ~600 real messages (2026-09-17) - this channel's posts
# from this particular agency (its manager account) follow one consistent
# template, so this is a real structured parse, not free-text guessing:
#
#   ✨ <free-text description>
#   ID: <internal id> (<code>)
#
#   Район: #<District>
#   📍 [<address>](https://yandex.com/maps?ll=<lon>,<lat>&...)
#
#   **Цена: $<price> [~~$<old price>~~]** | #от...до...
#
#   <building type> | <area> м² | <floor>/<floor_total> этаж
#   #<N>комнаты | <M> спальни [| <K> санузла]
#   [<N> кондиционер(а)] | [<N> балкон(а) | Балкон]
#
#   ✅ <amenities, "|"-separated: Smart TV, Телевизор, Посудомойка, Духовка,
#      Микроволновка, Парковка, Сушилка, Центральное отопление, #ванна, ...>
#
#   🐾 Животные: <✖️|#разрешены>
#   🕐 Срок аренды: ...
#   ... (contact/app-link boilerplate, ignored)
#
# The internal "ID: <n>" is used as source_id, NOT the Telegram message id -
# a bumped/reposted listing gets a new message id every time but keeps this
# same internal id, so using it is what makes the pipeline's exact
# source+source_id dedup fast-path actually catch reposts instead of treating
# every bump as a brand new listing.
#
# The 📍 map link already carries exact building-level coordinates
# (ll=<lon>,<lat>) - far more precise than geocoding a street address, and
# free (no extra geocode_address() call). RawListing.lat/lon carries this
# through so pipeline.py skips geocoding entirely for these listings.
#
# What's NOT structured data here, unlike ss.ge's clean `state` field:
# - "Интернет"/Wi-Fi is never mentioned as a tagged amenity in ~600 checked
#   messages (0 hits), and "Стиральная машина" almost never appears either (1
#   hit, and even that was in free text, not the tagged amenity list). Both
#   are baseline-expected in a Tbilisi rental anyway -
#   so unlike ss.ge (where "not confirmed" means "exclude, we don't know"),
#   require_internet/require_washing_machine are deliberately NOT checked at
#   all for this source: treating "word absent from this one post" as "listing
#   fails the filter" would reject almost everything, for no real signal.
# - There's no equivalent of ss.ge's clean "Новый ремонт" tag - the closest
#   signal is the free-text description occasionally saying so in passing
#   ("новый ремонт", "свежий ремонт"). Treated as a best-effort keyword match,
#   weaker than ss.ge's structured field - documented so a future reader
#   doesn't mistake it for equally reliable.
_ID_RE = re.compile(r"ID:\s*(\d+)")
_PRICE_RE = re.compile(r"Цена:\s*\$(\d+)")
_DISTRICT_RE = re.compile(r"Район:\s*#(\S+)")
_ADDRESS_RE = re.compile(r"📍\s*\[([^\]]+)\]\(https://yandex\.com/maps\?ll=([\d.]+)%2C([\d.]+)")
_AREA_FLOOR_RE = re.compile(r"(\d+)\s*м²\s*\|\s*(\d+)/(\d+)\s*этаж")
_ROOMS_RE = re.compile(r"#(\d+)комнат")
_AMENITIES_RE = re.compile(r"✅ (.+)")
_TAKEN_RE = re.compile(r"сдан[оа]", re.IGNORECASE)

_TV_TOKENS = {"smart tv", "телевизор"}


class TelegramChannelScraper(BaseScraper):
    source_name = "telegram"
    # What the channel history is searched for - only posts containing it are read (and what
    # scripts/check_sources.py uses to look at the same posts).
    search_term = "ID:"

    def __init__(self, channel: str) -> None:
        self.channel = channel

    def is_taken(self, text: str) -> bool:
        return bool(_TAKEN_RE.search(text))

    def _parse_message(self, message: Message) -> RawListing | None:
        text = message.text
        if not text:
            return None

        # The channel doesn't delete a post once the apartment is rented out -
        # it EDITS the original message to prepend "❗️СДАНО❗️" ("RENTED"),
        # leaving the rest of the structured listing text (price, address,
        # amenities) completely intact. Confirmed live (2026-09-17): 6 of 94
        # checked listing posts carried this marker. Without this check every
        # one of those would parse as a perfectly normal, still-available
        # listing - this must run before any other parsing, not just as a
        # post-filter, since there's no other signal that the unit is gone.
        if self.is_taken(text):
            return None

        id_match = _ID_RE.search(text)
        price_match = _PRICE_RE.search(text)
        address_match = _ADDRESS_RE.search(text)
        if not id_match or not price_match or not address_match:
            # Not a listing post (or a template change this hasn't been
            # updated for) - not a plain photo-only message either, since
            # message.text was non-empty, but missing the fields we need to
            # act on it safely. Skip rather than guess.
            return None

        district_match = _DISTRICT_RE.search(text)
        area_floor_match = _AREA_FLOOR_RE.search(text)
        rooms_match = _ROOMS_RE.search(text)

        description_text = text.split("ID:")[0].strip() or None
        address_raw = address_match.group(1)
        lon, lat = float(address_match.group(2)), float(address_match.group(3))

        return RawListing(
            source=self.source_name,
            source_id=id_match.group(1),
            url=f"https://t.me/{self.channel}/{message.id}",
            price=int(price_match.group(1)),
            price_currency="USD",
            area_m2=float(area_floor_match.group(1)) if area_floor_match else None,
            rooms=int(rooms_match.group(1)) if rooms_match else None,
            floor=int(area_floor_match.group(2)) if area_floor_match else None,
            floor_total=int(area_floor_match.group(3)) if area_floor_match else None,
            address_raw=address_raw,
            district=district_match.group(1).replace("_", " ") if district_match else None,
            description_text=description_text,
            posted_at=message.date.replace(tzinfo=None) if message.date else None,
            # Best-effort free-text hint, not a structured field - see the
            # module-level comment on why this is weaker than ss.ge's `state`.
            renovation="Новый ремонт" if mentions_new_renovation(description_text) else None,
            raw_json={"telegram_message_id": message.id, "text": text},
            lat=lat,
            lon=lon,
            # The rental-term line ("🕐 Срок аренды: ...") comes AFTER "ID:",
            # outside description_text (which is only the intro blurb before
            # it) - the full message is what a cross-source term-length filter
            # needs to see.
            full_text=text,
        )

    def _has_tv(self, amenity_tokens: set[str]) -> bool:
        return bool(amenity_tokens & _TV_TOKENS)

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
            listing_district = (listing.district or "").lower()
            # No district on the post at all -> can't confirm a match, exclude
            # rather than guess (same conservative default as everywhere else
            # a filter can't be verified for this source).
            if not listing_district or not any(
                d.lower() in listing_district or listing_district in d.lower() for d in district
            ):
                return False
        return True

    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        # Use the search's own freshness setting when it has one - no reason to
        # second-guess a user who deliberately asked for e.g. 30 days. Only
        # fall back to the channel-specific default when the search left this
        # "не важно" (max_listing_age_days=None) and so gave no cutoff at all.
        age_cutoff_days = criteria.max_listing_age_days if criteria.max_listing_age_days else DEFAULT_MAX_MESSAGE_AGE_DAYS
        cutoff = datetime.now(timezone.utc) - timedelta(days=age_cutoff_days)

        results: list[RawListing] = []
        async with telegram_client() as client:
            scanned = 0
            reached_age_cutoff = False
            async for message in client.iter_messages(self.channel, search=self.search_term, limit=MAX_MESSAGES_SCANNED):
                scanned += 1
                if message.date and message.date < cutoff:
                    # Newest-first order - everything from here on is only older.
                    reached_age_cutoff = True
                    break

                listing = self._parse_message(message)
                if listing is None:
                    continue

                if not self._matches_filters(listing, criteria.price_max, criteria.rooms, criteria.district):
                    continue

                amenities_match = _AMENITIES_RE.search(message.text)
                amenity_tokens = (
                    {t.strip().lower() for t in amenities_match.group(1).split("|")} if amenities_match else set()
                )
                if criteria.require_tv and not self._has_tv(amenity_tokens):
                    continue
                if criteria.require_balcony and not self._has_balcony(message.text):
                    continue
                # require_central_heating is also deliberately NOT
                # checked: the amenity line only sometimes names it, and a missing
                # mention says nothing - same reasoning as the amenities below.
                # require_internet/require_washing_machine/require_new_renovation
                # are deliberately NOT checked for this source -
                # unlike ss.ge, where an unconfirmed amenity means
                # "we genuinely don't know, so exclude", here a live search
                # showed the free-text "new renovation" heuristic missing every
                # single recent, otherwise-matching Сололаки listing (none of
                # them happened to use that exact phrase) - so this would
                # wrongly reject nearly everything from this source, same
                # reasoning as internet/washing machine below. listing.renovation
                # is still populated and shown in /top when the heuristic DOES
                # catch something - just never used to exclude a listing here.

                # Checked BEFORE counting toward max_results - see
                # BaseScraper.search()'s docstring for why (pipeline.py's own
                # post-scrape filter alone can starve on a small max_results).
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
