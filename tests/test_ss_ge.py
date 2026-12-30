from app.scrapers.ss_ge import TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper

scraper = SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS)


def _item(**overrides):
    """A minimal but realistic ss.ge search-result item, overridable per test."""
    base = {
        "applicationId": 1,
        "address": {"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Ваке", "districtTitle": "Ваке"},
        "price": {"priceUsd": 500},
        "numberOfBedrooms": 1,
        "title": "Аренда 2-комнатная Квартира. Ваке",
    }
    base.update(overrides)
    return base


class TestRoomsOf:
    def test_title_wins_over_number_of_bedrooms(self):
        # Real regression caught live 2026-09-18: 7 Batumi listings all had
        # numberOfBedrooms=1, but titles alternated between "1-комнатная" and
        # "2-комнатная" - the field is unreliable there, unlike Tbilisi where
        # numberOfBedrooms+1 matched the title 16/16 when this was first
        # written. Title parsing must win whenever a title is present.
        assert scraper._rooms_of({"numberOfBedrooms": 1, "title": "Аренда 1-комнатная Квартира. Батуми"}) == 1
        assert scraper._rooms_of({"numberOfBedrooms": 1, "title": "Аренда 2-комнатная Квартира. Батуми"}) == 2

    def test_falls_back_to_number_of_bedrooms_plus_one_without_a_title(self):
        # Still the best guess when there's no title to parse at all.
        assert scraper._rooms_of({"numberOfBedrooms": 1}) == 2
        assert scraper._rooms_of({"numberOfBedrooms": 0}) == 1

    def test_missing_field_is_none(self):
        assert scraper._rooms_of({}) is None

    def test_non_int_field_is_none(self):
        assert scraper._rooms_of({"numberOfBedrooms": "1"}) is None


class TestDistrictMatches:
    def test_matches_structured_subdistrict_title(self):
        item = _item(address={"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Сабуртало"})
        assert scraper._district_matches(item, "Сабуртало") is True

    def test_case_insensitive(self):
        item = _item(address={"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Сабуртало"})
        assert scraper._district_matches(item, "сабуртало") is True

    def test_falls_back_to_title_when_structured_field_lacks_it(self):
        # Real case: "Сололаки" (colloquial, part of the Мтацминда admin
        # district) never appears in subdistrictTitle/districtTitle, only in
        # the listing's own title - this fallback is why it's still findable.
        item = _item(
            address={"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Мтацминда", "districtTitle": "Мтацминда"},
            title="Аренда 2-комнатная Квартира. Сололаки",
        )
        assert scraper._district_matches(item, "Сололаки") is True

    def test_no_match_anywhere(self):
        item = _item(address={"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Ваке"}, title="Аренда в Ваке")
        assert scraper._district_matches(item, "Сабуртало") is False


class TestMatchesFilters:
    def test_rejects_wrong_city(self):
        item = _item(address={"cityId": 1, "subdistrictTitle": "Ваке"})
        assert scraper._matches_filters(item, None, None, None) is False

    def test_rejects_missing_price(self):
        item = _item(price={"priceUsd": None})
        assert scraper._matches_filters(item, None, None, None) is False

    def test_price_max_enforced(self):
        item = _item(price={"priceUsd": 900})
        assert scraper._matches_filters(item, 800, None, None) is False
        assert scraper._matches_filters(item, 1000, None, None) is True

    def test_rooms_is_an_or_over_room_counts(self):
        item = _item(numberOfBedrooms=1)  # rooms = 2
        assert scraper._matches_filters(item, None, [1, 3], None) is False
        assert scraper._matches_filters(item, None, [2, 3], None) is True

    def test_district_is_an_or_over_districts(self):
        item = _item(
            address={"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Мтацминда"},
            title="Аренда 2-комнатная Квартира. Сололаки",
        )
        assert scraper._matches_filters(item, None, None, ["Ваке"]) is False
        assert scraper._matches_filters(item, None, None, ["Ваке", "Сололаки"]) is True

    def test_no_filters_means_everything_matches(self):
        assert scraper._matches_filters(_item(), None, None, None) is True


class TestParsePostedAt:
    def test_converts_utc_plus_4_to_naive_utc(self):
        # createDate always carries a +04:00 (Georgia) offset - a naive
        # concatenation without astimezone() would be off by 4 hours.
        from datetime import datetime

        result = scraper._parse_posted_at({"createDate": "2026-09-16T18:03:29+04:00"})
        assert result == datetime(2026, 9, 16, 14, 3, 29)
        assert result.tzinfo is None

    def test_missing_date_is_none(self):
        assert scraper._parse_posted_at({}) is None

    def test_malformed_date_is_none(self):
        assert scraper._parse_posted_at({"createDate": "not-a-date"}) is None
