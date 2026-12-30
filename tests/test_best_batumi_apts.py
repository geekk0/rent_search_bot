from datetime import datetime, timezone
from types import SimpleNamespace

from app.scrapers.best_batumi_apts import BestBatumiAptsScraper

scraper = BestBatumiAptsScraper(channel="bestbatumiapts")

# Invented listings in the exact template of the channel (checked live 2026-09-18).
REAL_LISTING_WITH_ADDRESS = """#сдам на год просторную квартиру с отдельной спальней в топ локации Батуми рядом с парком 6 мая🔝А

✔️Селим Химшиашвили 900
✔️60 м2
✔️1+1
✔️12 этаж
✔️Центральное
✔️Духовка✔️
✔️Место для рабочей зоны💻
✔️Балкон🍃
✔️650$ (первый и последний месяц)
Работаем по договору без комиссии🤝

[Еще больше вариантов здесь](https://t.me/bestbatumiapts)🏠

Все детали в лс или по 📲+995 555 000 000 (What’s app)
#аренда"""

REAL_LISTING_NO_ADDRESS_TAKEN = """#сдам на год просторную квартиру в топ локации старого Батуми на Руставели 🔝А

✔️55 м2
✔️1+1
✔️Центральное
✔️Духовка✔️
✔️Ванная💦
✔️Балкон🍃
✔️600$ (первый и последний месяц)
Работаем по договору без комиссии🤝
❌**СДАНА**❌

[Еще больше вариантов здесь](https://t.me/bestbatumiapts)🏠"""


def _message(text: str | None, message_id: int = 43851, date: datetime | None = None) -> SimpleNamespace:
    return SimpleNamespace(text=text, id=message_id, date=date or datetime(2026, 9, 17, 12, 41, 6, tzinfo=timezone.utc))


class TestParseMessage:
    def test_parses_a_real_listing_with_an_address_bullet(self):
        listing = scraper._parse_message(_message(REAL_LISTING_WITH_ADDRESS))

        assert listing is not None
        # No internal id on this source at all - falls back to the Telegram message id.
        assert listing.source_id == "43851"
        assert listing.url == "https://t.me/bestbatumiapts/43851"
        assert listing.price == 650
        assert listing.area_m2 == 60.0
        assert listing.rooms == 2  # "1+1"
        assert listing.floor == 12
        assert listing.address_raw == "Селим Химшиашвили 900"
        assert listing.district is None

    def test_first_bullet_being_area_means_no_address(self):
        # This channel omits the address bullet in roughly half its posts
        # (checked live) - when the first bullet is itself area/floor/price/
        # rooms, there's no address to extract, don't guess one.
        listing = scraper._parse_message(_message(REAL_LISTING_NO_ADDRESS_TAKEN.replace("❌**СДАНА**❌", "")))
        assert listing.address_raw is None
        assert listing.rooms == 2

    def test_taken_post_returns_none(self):
        assert scraper._parse_message(_message(REAL_LISTING_NO_ADDRESS_TAKEN)) is None

    def test_bare_photo_message_returns_none(self):
        assert scraper._parse_message(_message(None)) is None

    def test_texted_but_not_a_listing_returns_none(self):
        assert scraper._parse_message(_message("просто болтаем, тут нет объявления")) is None


class TestMatchesFilters:
    def _listing(self, **overrides):
        listing = scraper._parse_message(_message(REAL_LISTING_WITH_ADDRESS))
        for key, value in overrides.items():
            setattr(listing, key, value)
        return listing

    def test_price_max(self):
        listing = self._listing(price=650)
        assert scraper._matches_filters(listing, 600, None, None) is False
        assert scraper._matches_filters(listing, 650, None, None) is True

    def test_district_filter_always_excludes(self):
        listing = self._listing()
        assert scraper._matches_filters(listing, None, None, ["Старый Батуми"]) is False
        assert scraper._matches_filters(listing, None, None, None) is True
