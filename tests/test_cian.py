from datetime import datetime

from app.scrapers.cian import CianScraper

scraper = CianScraper(region_id=1)

# An invented offer in the shape api.cian.ru returns (checked live 2026-09-18), trimmed.
REAL_OFFER = {
    "cianId": 100000001,
    "fullUrl": "https://www.cian.ru/rent/flat/100000001/",
    "roomsCount": 2,
    "totalArea": "40.7",
    "floorNumber": 14,
    "balconiesCount": 0,
    "building": {"floorsCount": 23},
    "description": (
        "Сдаётся двухкомнатная квартира. Свежий дизайнерский ремонт.\n"
        "Из техники есть всё необходимое: кондиционер, холодильник, посудомоечная машина, "
        "телевизор и стиральная машина.\nПроведен интернет (WiFi)."
    ),
    "addedTimestamp": 1789731003,  # 2026-09-18 14:30:03 Moscow time, checked live against the human "added" field
    "creationDate": "2025-08-03T19:49:55.277",  # deliberately NOT what posted_at should use - see module comment
    "bargainTerms": {"price": 110000, "leaseTermType": "longTerm"},
    "geo": {
        "coordinates": {"lat": 55.835786, "lng": 37.49524},
        "userInput": "Россия, Москва, Выборгская улица, 900",
        "address": [
            {"type": "location", "name": "Москва"},
            {"type": "okrug", "name": "САО"},
            {"type": "raion", "name": "Войковский"},
            {"type": "metro", "name": "Водный стадион"},
            {"type": "street", "name": "Выборгская"},
        ],
    },
}


class TestToRawListing:
    def test_parses_a_real_offer(self):
        listing = scraper._to_raw_listing(REAL_OFFER)

        assert listing.source_id == "100000001"
        assert listing.url == REAL_OFFER["fullUrl"]
        assert listing.price == 110000
        assert listing.price_currency == "RUB"
        assert listing.area_m2 == 40.7
        assert listing.rooms == 2  # roomsCount is total already, no +1 needed
        assert listing.floor == 14
        assert listing.floor_total == 23
        assert listing.address_raw == "Россия, Москва, Выборгская улица, 900"
        assert listing.district == "Войковский"  # the "raion"-typed geo.address entry
        assert listing.lat == 55.835786
        assert listing.lon == 37.49524

    def test_uses_addedTimestamp_not_creationDate_for_posted_at(self):
        # The real freshness trap this scraper was built around - creationDate
        # here is over a year old, addedTimestamp is what actually reflects
        # the listing's last bump.
        listing = scraper._to_raw_listing(REAL_OFFER)
        assert listing.posted_at == datetime(2026, 9, 18, 11, 30, 3)

    def test_renovation_hint_from_description(self):
        listing = scraper._to_raw_listing(REAL_OFFER)
        assert listing.renovation == "Новый ремонт"

    def test_long_term_lease_feeds_the_shared_cross_source_heuristic(self):
        # leaseTermType="longTerm" has no analogue in RawListing's own fields -
        # it's folded into full_text as a recognizable phrase so pipeline.py's
        # existing _is_long_term_lease() (which already matches "долгосрочн")
        # picks it up without a source-specific code path.
        listing = scraper._to_raw_listing(REAL_OFFER)
        assert "Долгосрочная аренда." in listing.full_text

    def test_few_months_lease_does_not_add_the_long_term_phrase(self):
        offer = {**REAL_OFFER, "bargainTerms": {"price": 110000, "leaseTermType": "fewMonths"}}
        listing = scraper._to_raw_listing(offer)
        assert "Долгосрочная аренда" not in listing.full_text


class TestDistrictOf:
    def test_no_raion_entry_is_none(self):
        offer = {"geo": {"address": [{"type": "location", "name": "Москва"}]}}
        assert scraper._district_of(offer) is None

    def test_missing_geo_is_none(self):
        assert scraper._district_of({}) is None


class TestMatchesFilters:
    def test_price_max(self):
        assert scraper._matches_filters(REAL_OFFER, 100000, None, None) is False
        assert scraper._matches_filters(REAL_OFFER, 110000, None, None) is True

    def test_rejects_missing_price(self):
        offer = {**REAL_OFFER, "bargainTerms": {"price": None}}
        assert scraper._matches_filters(offer, None, None, None) is False

    def test_rooms_is_an_or(self):
        assert scraper._matches_filters(REAL_OFFER, None, [1, 3], None) is False
        assert scraper._matches_filters(REAL_OFFER, None, [2, 3], None) is True

    def test_district_substring_match(self):
        assert scraper._matches_filters(REAL_OFFER, None, None, ["Хамовники"]) is False
        assert scraper._matches_filters(REAL_OFFER, None, None, ["Войковский"]) is True

    def test_district_matches_at_okrug_level_too(self):
        # The /search dialog only offers okrug-level buttons (Moscow has 125+
        # raions, too many for a keyboard) - a filter set to the okrug must
        # still match, not just the more specific raion.
        assert scraper._matches_filters(REAL_OFFER, None, None, ["САО"]) is True
        assert scraper._matches_filters(REAL_OFFER, None, None, ["ЦАО"]) is False

    def test_balcony_is_not_part_of_matches_filters(self):
        # Unlike price/rooms/district, balcony is checked directly in search()
        # against balconiesCount, not routed through _matches_filters - a
        # balcony-less offer still "matches" here, search() applies the extra
        # check itself. Nothing to assert beyond confirming the method
        # doesn't error on an offer with balconiesCount=0.
        assert scraper._matches_filters(REAL_OFFER, None, None, None) is True
