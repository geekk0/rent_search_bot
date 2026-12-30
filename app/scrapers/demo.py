from dataclasses import dataclass
from datetime import datetime, timedelta

from app.criteria import SearchCriteria
from app.i18n import Message
from app.scrapers.base import BaseScraper, RawListing, ScraperError
from app.services import scan_context

# Invented listings for the offline demo (DEMO_MODE=1): no network, no keys, nobody's real flat.
# The set is chosen to show what the pipeline does, not to look big:
#   - the board and the channel advertise some of the same flats with slightly different prices,
#     areas and coordinates, so de-duplication has work to do;
#   - some are year-long leases or older than the freshness cutoff, so the funnel line shows drops;
#   - one source gives up halfway, so the "results may be incomplete" warning is visible.

DEMO_DISTRICTS = ["Harbour", "Old Town", "Riverside", "University"]


@dataclass(frozen=True)
class DemoFlat:
    id: str
    price: int
    area_m2: float
    rooms: int
    floor: int
    floor_total: int
    street: str
    district: str
    lat: float
    lon: float
    text: str
    days_ago: int = 1
    amenities: frozenset[str] = frozenset()


ALL = frozenset({"internet", "washing_machine", "tv", "balcony"})

BOARD = [
    DemoFlat("b1", 650, 62, 2, 4, 9, "Lantern Street 900", "Old Town", 41.6935, 44.8015, "Quiet two-room flat. Lease from 3 months.", 1, ALL),
    DemoFlat("b2", 480, 38, 1, 2, 5, "Ferry Lane 901", "Harbour", 41.7012, 44.7921, "Studio by the water. Lease from 1 month.", 2, ALL),
    DemoFlat("b3", 900, 84, 3, 7, 12, "Observatory Road 902", "University", 41.7101, 44.7702, "Three rooms, two balconies.", 3, ALL),
    DemoFlat("b4", 550, 51, 2, 3, 5, "Mill Bridge 903", "Riverside", 41.7189, 44.7815, "Долгосрочная аренда.", 1, ALL),
    DemoFlat("b5", 700, 70, 2, 9, 16, "Signal Hill 904", "University", 41.7123, 44.7655, "New building, lift.", 45, ALL),
    DemoFlat("b6", 610, 57, 2, 1, 4, "Paper Mill Yard 905", "Riverside", 41.7206, 44.7788, "Ground floor with a garden.", 4, frozenset({"internet"})),
]
CHANNEL = [
    # The same flats as b1 and b3, as another agency would post them.
    DemoFlat("c1", 670, 61, 2, 4, 9, "Lantern St. 900", "Old Town", 41.69352, 44.80152, "Two rooms in the old town!", 1, ALL),
    DemoFlat("c2", 880, 85, 3, 7, 12, "Observatory Rd 902", "University", 41.71012, 44.77018, "Family flat near the park.", 2, ALL),
    DemoFlat("c3", 520, 44, 2, 5, 8, "Tram Depot 906", "Harbour", 41.7034, 44.7899, "Bright corner flat.", 1, ALL),
    DemoFlat("c4", 1200, 110, 4, 3, 3, "Consulate Garden 907", "Old Town", 41.6951, 44.7988, "House floor, terrace.", 6, ALL),
]
FLAKY = [
    DemoFlat("f1", 590, 49, 2, 6, 9, "Weather Station 908", "Harbour", 41.7049, 44.7867, "View over the port.", 1, ALL),
]


class DemoScraper(BaseScraper):
    def __init__(self, source_name: str, flats: list[DemoFlat], fails_after_first_page: bool = False) -> None:
        self.source_name = source_name
        self._flats = flats
        self._fails = fails_after_first_page

    async def search(self, criteria: SearchCriteria, max_results: int) -> list[RawListing]:
        found: list[RawListing] = []
        new = 0
        for flat in self._flats:
            if new >= max_results:
                break
            listing = self._to_raw_listing(flat)
            if not self._matches(flat, listing, criteria):
                continue
            listing.already_known = scan_context.is_known(self.source_name, flat.id)
            new += not listing.already_known
            found.append(listing)
        if self._fails:
            raise ScraperError(Message("msg.demo.gave_up"), partial_results=found)
        return found

    def _to_raw_listing(self, flat: DemoFlat) -> RawListing:
        return RawListing(
            source=self.source_name,
            source_id=flat.id,
            url=f"https://example.com/{self.source_name}/{flat.id}",
            price=flat.price,
            price_currency="USD",
            area_m2=flat.area_m2,
            rooms=flat.rooms,
            floor=flat.floor,
            floor_total=flat.floor_total,
            address_raw=flat.street,
            district=flat.district,
            description_text=flat.text,
            posted_at=datetime.utcnow() - timedelta(days=flat.days_ago),
            renovation=None,
            raw_json={},
            lat=flat.lat,
            lon=flat.lon,
            full_text=flat.text,
        )

    @staticmethod
    def _matches(flat: DemoFlat, listing: RawListing, criteria: SearchCriteria) -> bool:
        # Lease length and age are left to the pipeline here (a real scraper checks them as well, to
        # save requests), so that its funnel line has something to count.
        if criteria.price_max and flat.price > criteria.price_max:
            return False
        if criteria.rooms and flat.rooms not in criteria.rooms:
            return False
        if criteria.district and flat.district not in criteria.district:
            return False
        wanted = {name for name in ALL if getattr(criteria, f"require_{name}")}
        return wanted <= flat.amenities


def demo_scrapers() -> list[BaseScraper]:
    return [
        DemoScraper("demo_board", BOARD),
        DemoScraper("demo_channel", CHANNEL),
        DemoScraper("demo_flaky", FLAKY, fails_after_first_page=True),
    ]
