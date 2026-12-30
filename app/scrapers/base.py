from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from app.criteria import SearchCriteria
from app.i18n import LocalizedError, Message, reason_of  # noqa: F401 - re-exported for the scrapers


@dataclass
class RawListing:
    source: str
    source_id: str
    url: str
    price: int
    price_currency: str
    area_m2: float | None
    rooms: int | None
    floor: int | None
    floor_total: int | None
    address_raw: str | None
    district: str | None
    description_text: str | None
    posted_at: datetime | None
    renovation: str | None
    raw_json: dict
    # Only set when the source itself hands back precise coordinates (e.g. a
    # Telegram post embedding a map link) - lets pipeline.py skip a redundant
    # Yandex geocode_address() call for that listing. None (the default) means
    # "geocode address_raw as usual", same as every source before this existed.
    lat: float | None = None
    lon: float | None = None
    # "pin" when lat/lon were taken from the lister's map pin because the address could not be
    # geocoded (see BaseScraper.fallback_coordinates); None = exact / geocoded as usual.
    coordinates_source: str | None = None
    # As much raw free text as this source can offer, for generic cross-source
    # heuristics that read prose rather than a structured field - e.g. "excludes
    # year-long-only leases": some sources tag rental term cleanly,
    # others only ever mention it in passing inside a description. Deliberately
    # separate from description_text (which is the human-facing blurb shown in
    # /top) - this can be the whole raw post/description, not just the intro.
    full_text: str | None = None
    # Set by scrapers for a listing that is already stored from an earlier search (see
    # app/services/scan_context.py): it carries only what the search-result item had
    # (enough to refresh price / last-seen), was NOT detail-fetched or amenity-checked, and
    # does not count toward the scraper's max_results - see ss_ge.py's scan loop.
    already_known: bool = False


def is_too_old(posted_at: datetime | None, max_age_days: int | None) -> bool:
    """The freshness cutoff, shared by the scrapers (to skip a stale candidate BEFORE
    paying for its detail page) and pipeline.py (the final say for every source)."""
    if not max_age_days or posted_at is None:
        return False
    return (datetime.utcnow() - posted_at).days > max_age_days


class ScraperError(LocalizedError):
    """Raise instead of silently returning fewer results when a source's own scan
    gave up mid-way (e.g. a page timing out twice against ss.ge/Cian's
    Cloudflare-guarded endpoints) - carries whatever RawListings were already
    collected so pipeline.py can still use them, while recording that this
    source's results may be incomplete (shown to the user through
    RunOut.source_warnings). Without it a source that returned nothing because it
    broke looks the same as one that had nothing to return.
    """

    def __init__(self, message: "str | Message", partial_results: list[RawListing] | None = None) -> None:
        super().__init__(message)
        self.partial_results = partial_results or []


class SourceFormatError(LocalizedError):
    """A response that is not the kind of page/payload the scraper was written for: the site
    changed its format, or served something else (a challenge, an error page). Raised instead of
    returning an empty result - "nothing found" and "could not read the answer" must not look alike."""


class SourceBlocked(SourceFormatError):
    """The site deliberately served a bot check (Cloudflare challenge, captcha). Retrying at once
    does not help - the block is about the client, not a one-off hiccup."""


def require_plausible_items(source: str, items: list, is_valid) -> None:
    """Raise SourceFormatError when most items of a results page lack the fields every listing
    must have (id, price). A site renaming those fields would otherwise make every item fail the
    price/rooms filters one by one and the scan quietly end with "no matches"."""
    if items and sum(1 for item in items if is_valid(item)) * 2 < len(items):
        raise SourceFormatError(Message("msg.scraper.implausible_items", {"source": source}))


class BaseScraper(ABC):
    source_name: str

    async def fallback_coordinates(self, listing: RawListing) -> tuple[float, float] | None:  # noqa: B027
        """Optional: approximate coordinates for a listing whose address the geocoder could not resolve
        (e.g. the lister's own map pin on the source page). None when the source has none."""
        return None

    async def enrich(self, listings: list) -> None:  # noqa: B027 - an optional hook, not abstract
        """Optional: complete the stored listings of this source that made it into the results with
        data the search results did not carry (set attributes on them; the pipeline saves what changed).
        Called once per round for the new listings only, so it may afford a request per listing."""

    @abstractmethod
    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        """Return the raw listings of this source that match `criteria`.

        max_results caps how many NEW listings a single call collects (listings already stored
        for the user are returned flagged `already_known` and do not count - see
        app/services/scan_context.py). Not just for cautious testing: there is no reason a real
        search should ever need to fully drain a listing site.

        The meaning of each filter is documented on SearchCriteria. Two things every scraper
        should respect: the lease and freshness filters must run BEFORE a candidate is counted
        toward max_results (a scan can otherwise exhaust its budget on candidates the pipeline
        then throws away), and a scan that stops early for any reason except "the source ran
        out" should say so through scan_context.note_truncation / note_message_scan, or raise
        ScraperError carrying what it found so far.
        """
