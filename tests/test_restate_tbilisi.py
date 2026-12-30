from datetime import datetime, timezone
from types import SimpleNamespace

from app.scrapers.restate_tbilisi import RestateTbilisiScraper

scraper = RestateTbilisiScraper(channel="restate_tbilisi_arenda")

# An invented listing in the exact template of the channel (checked live 2026-09-21), so
# the regexes in _parse_message are checked against the actual layout, not a
# hand-simplified guess at it.
REAL_LISTING_TEXT = """N 3252

📍 Город: #Тбилиси
📍 Район: #Ваке
📐Площадь: 125 м2
💭Описание:
 ш.Чабуа Амиреджиби 900
4 комнаты , 2 спальни
2 санузла
Этаж 4/18
Балкон
Посудомоечная машина
💰 Цена: 1200 $
#до1500

Записаться на просмотр - @example_realtor"""

# The same template with a multi-word district ("Сан зона", with a literal space) -
# registry.py's KNOWN_DISTRICTS lists the same real neighborhood as
# "Санзона" (no space, sourced from ss.ge's own data instead).
REAL_MULTIWORD_DISTRICT_TEXT = """N 4011

📍 Город: #Тбилиси
📍 Район: #Сан зона
📐Площадь: 80 м2
💭Описание:
улица Гудамакари, 900А
4 комнаты , 2 спальни
Этаж 7/14
Балкон
Посудомоечная машина
💰 Цена: 850 $
#до900 #до1000

Записаться на просмотр - @example_realtor"""


def _message(text: str | None, message_id: int = 20299, date: datetime | None = None) -> SimpleNamespace:
    """A stand-in for a telethon Message - _parse_message only touches .text/.id/.date."""
    return SimpleNamespace(text=text, id=message_id, date=date or datetime(2026, 9, 21, 11, 51, 31, tzinfo=timezone.utc))


class TestParseMessage:
    def test_parses_a_real_listing_post(self):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))

        assert listing is not None
        assert listing.source_id == "3252"
        assert listing.url == "https://t.me/restate_tbilisi_arenda/20299"
        assert listing.price == 1200
        assert listing.price_currency == "USD"
        assert listing.area_m2 == 125.0
        assert listing.rooms == 4
        assert listing.floor == 4
        assert listing.floor_total == 18
        assert listing.district == "Ваке"
        # City always prepended - a bare street name alone risks geocoding to
        # a same-named street in a different city (see module comment).
        assert listing.address_raw == "Тбилиси, ш.Чабуа Амиреджиби 900"
        assert listing.posted_at == datetime(2026, 9, 21, 11, 51, 31)
        assert listing.lat is None
        assert listing.lon is None

    def test_no_renovation_hint_leaves_it_none(self):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))
        assert listing.renovation is None

    def test_renovation_hint_is_detected_when_present(self):
        text = REAL_LISTING_TEXT.replace("Балкон", "Балкон, новый ремонт")
        listing = scraper._parse_message(_message(text))
        assert listing.renovation == "Новый ремонт"

    def test_double_space_before_floor_is_tolerated(self):
        # Real live variant (msg 19942): "Этаж  12/37" - double space.
        text = REAL_LISTING_TEXT.replace("Этаж 4/18", "Этаж  4/18")
        listing = scraper._parse_message(_message(text))
        assert listing.floor == 4
        assert listing.floor_total == 18

    def test_bare_photo_message_returns_none(self):
        assert scraper._parse_message(_message(None)) is None

    def test_texted_but_not_a_listing_returns_none(self):
        assert scraper._parse_message(_message("Записаться на просмотр - @example_realtor")) is None


class TestAmenityChecks:
    def test_has_balcony_is_a_plain_substring_check(self):
        assert scraper._has_balcony("Этаж 4/18\nБалкон ") is True
        assert scraper._has_balcony("нет балконов тут не встречается") is True  # "балкон" is a substring
        assert scraper._has_balcony("Этаж 4/18") is False


class TestMatchesFilters:
    def _listing(self, text: str = REAL_LISTING_TEXT, **overrides):
        listing = scraper._parse_message(_message(text))
        for key, value in overrides.items():
            setattr(listing, key, value)
        return listing

    def test_price_max(self):
        listing = self._listing(price=1200)
        assert scraper._matches_filters(listing, 1000, None, None) is False
        assert scraper._matches_filters(listing, 1500, None, None) is True

    def test_rooms_is_an_or(self):
        listing = self._listing(rooms=4)
        assert scraper._matches_filters(listing, None, [1, 2], None) is False
        assert scraper._matches_filters(listing, None, [3, 4], None) is True

    def test_district_substring_match_either_direction(self):
        listing = self._listing(district="Ваке")
        assert scraper._matches_filters(listing, None, None, ["Сабуртало"]) is False
        assert scraper._matches_filters(listing, None, None, ["Ваке"]) is True

    def test_multiword_district_matches_registrys_no_space_spelling(self):
        # Real live case: this channel writes "Сан зона" (with a space),
        # registry.py's KNOWN_DISTRICTS has "Санзона" (no space) - a plain
        # substring check would silently fail to match either way.
        listing = self._listing(REAL_MULTIWORD_DISTRICT_TEXT)
        assert listing.district == "Сан зона"
        assert scraper._matches_filters(listing, None, None, ["Санзона"]) is True

    def test_no_district_on_listing_excludes_when_filter_set(self):
        listing = self._listing(district=None)
        assert scraper._matches_filters(listing, None, None, ["Ваке"]) is False
