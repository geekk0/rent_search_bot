from datetime import datetime, timezone
from types import SimpleNamespace

from app.scrapers.batumi_telegram import BatumiTelegramScraper

scraper = BatumiTelegramScraper(channel="rentflat_batumi1")

# Invented listings in the exact template of @rentflat_batumi1 (checked 2026-09-17) - a completely
# different template from @tbilisi_rent_ge (different agency), hence a
# separate scraper class and separate regexes.
REAL_LISTING_TEXT = """#сдаю 1376
📍Важа-Пшавела ,900
▫️ 1+1 ,  60м2  , 3 этаж
▫️первая сдача, новый ремонт
▫️в квартире есть:
• стиральная машина
• посудомоечная машина
• центральное отопление
• кондиционер
• отдельное гардеробное пространство
• ⁠паркинг во дворе (входит в стоимость)
▫️ центральное отопление
▫️возможно проживание с животными под залог

Сдача на 12 месяцев

💵1000$
В июле и августе повышение цены -1200$"""

REAL_STUDIO_TEXT = """#сдаю 719
📍 3 тупик ангиса 900 (23 этаж)
▫️ Студио
▫️ вид на море
▫️  кондиционер, стиральная машина, микроволновка,
▫️ центральное отопление
💳  400$

🔐 квартира сдана"""


def _message(text: str | None, message_id: int = 100500, date: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(text=text, id=message_id, date=date or datetime(2026, 9, 17, 14, 25, 2, tzinfo=timezone.utc))


class TestParseMessage:
    def test_parses_a_real_listing_post(self):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))

        assert listing is not None
        assert listing.source_id == "1376"
        assert listing.url == "https://t.me/rentflat_batumi1/100500"
        assert listing.price == 1000  # first $ amount, not the seasonal one
        assert listing.area_m2 == 60.0
        assert listing.rooms == 2  # "1+1" -> 1 bedroom + 1 living room
        assert listing.floor == 3
        assert listing.floor_total is None  # this template never gives a total
        assert listing.address_raw == "Важа-Пшавела ,900"
        assert listing.district is None  # no district tag on this source at all
        assert listing.renovation == "Новый ремонт"
        assert listing.lat is None and listing.lon is None  # no map link - geocoded later

    def test_studio_is_one_room(self):
        listing = scraper._parse_message(_message(REAL_STUDIO_TEXT.replace("🔐 квартира сдана", "")))
        assert listing.rooms == 1

    def test_taken_post_returns_none(self):
        # Same trick as @tbilisi_rent_ge's "СДАНО" - edited in place, different marker.
        assert scraper._parse_message(_message(REAL_STUDIO_TEXT)) is None

    def test_bare_photo_message_returns_none(self):
        assert scraper._parse_message(_message(None)) is None

    def test_texted_but_not_a_listing_returns_none(self):
        assert scraper._parse_message(_message("просто болтаем, тут нет объявления")) is None


class TestAmenityChecks:
    def test_has_washing_machine(self):
        assert scraper._has_washing_machine(REAL_LISTING_TEXT) is True
        assert scraper._has_washing_machine("нет стиралки тут") is False

    def test_has_balcony_absent_in_this_sample(self):
        assert scraper._has_balcony(REAL_LISTING_TEXT) is False


class TestMatchesFilters:
    def _listing(self, **overrides):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))
        for key, value in overrides.items():
            setattr(listing, key, value)
        return listing

    def test_price_max(self):
        listing = self._listing(price=1000)
        assert scraper._matches_filters(listing, 900, None, None) is False
        assert scraper._matches_filters(listing, 1000, None, None) is True

    def test_rooms_is_an_or(self):
        listing = self._listing(rooms=2)
        assert scraper._matches_filters(listing, None, [1, 3], None) is False
        assert scraper._matches_filters(listing, None, [2], None) is True

    def test_district_filter_always_excludes_since_none_is_ever_tagged(self):
        listing = self._listing()
        assert scraper._matches_filters(listing, None, None, ["Старый Батуми"]) is False
        assert scraper._matches_filters(listing, None, None, None) is True
