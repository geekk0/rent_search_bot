from datetime import datetime, timezone
from types import SimpleNamespace

from app.scrapers.telegram_channel import TelegramChannelScraper

scraper = TelegramChannelScraper(channel="tbilisi_rent_ge")

# An invented listing in the exact template of the channel (checked live 2026-09-17), so
# the regexes in _parse_message are checked against the actual layout, not a
# hand-simplified guess at it.
REAL_LISTING_TEXT = """✨ Сдается просторная квартира в районе Ваке с 2 спальнями, гардеробной, двумя санузлами, большим балконом и двумя полноценными рабочими местами. Квартира полностью меблирована и оснащена всей необходимой техникой для комфортного проживания. Свободна с 10 сентября
ID: 13722 (I0416)

Район: #Ваке
📍 [Шатберашвили 900](https://yandex.com/maps?ll=44.77443903189808%2C41.704579985018334&mode=whatshere&whatshere%5Bpoint%5D=44.77443903189808%2C41.704579985018334&whatshere%5Bzoom%5D=16&z=16)

**Цена: $1100 ~~$1200~~** | #от1001до1200

Новостройка | 120 м² | 5/7 этаж
#3комнаты | 2 спальни | 2 санузла
2 кондиционера | Балкон

✅ Посудомойка | Телевизор | Духовка | Микроволновка | Центральное отопление

🐾 Животные: ✖️
🕐 Срок аренды: 12 месяцев+

📞 Связаться с нами:
👱‍♂️ [Менеджер](https://t.me/example_manager)

**Приложение для поиска прямо в Telegram:**
🏘️ [Поиск с фильтрами](https://t.me/example_bot?startapp)
🗺️ [Карта с квартирами](https://t.me/example_bot?startapp=map)
__(При первом запуске Telegram попросит подтверждение — политика платформы)__"""

# The same template after the channel edits a post because the apartment was rented out -
# everything else about the listing stays intact, only this marker is added.
REAL_TAKEN_TEXT = """❗️**СДАНО**❗️

✨ Сдаётся просторная квартира в Исани в комплексе Дирси.
ID: 19130 (GG0111)

Район: #Исани
Ⓜ️ #Исани
📍 [Улица Шота Надирашвили, 900А](https://yandex.com/maps?ll=44.853935%2C41.67213&mode=whatshere)

**Цена: $700 ** | #от601до800

Новостройка | 70 м² | 5/9 этаж
#2комнаты | 1 спальня

✅ Телевизор | Центральное отопление"""


def _message(text: str | None, message_id: int = 365014, date: datetime | None = None) -> SimpleNamespace:
    """A stand-in for a telethon Message - _parse_message only touches .text/.id/.date."""
    return SimpleNamespace(text=text, id=message_id, date=date or datetime(2026, 9, 17, 13, 49, 54, tzinfo=timezone.utc))


class TestParseMessage:
    def test_parses_a_real_listing_post(self):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))

        assert listing is not None
        assert listing.source_id == "13722"
        assert listing.url == "https://t.me/tbilisi_rent_ge/365014"
        assert listing.price == 1100
        assert listing.price_currency == "USD"
        assert listing.area_m2 == 120.0
        assert listing.rooms == 3
        assert listing.floor == 5
        assert listing.floor_total == 7
        assert listing.district == "Ваке"
        assert listing.address_raw == "Шатберашвили 900"
        # ll=<lon>,<lat> in the map link - opposite order from (lat, lon).
        assert listing.lon == 44.77443903189808
        assert listing.lat == 41.704579985018334
        assert listing.posted_at == datetime(2026, 9, 17, 13, 49, 54)

    def test_no_renovation_hint_leaves_it_none(self):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))
        assert listing.renovation is None

    def test_renovation_hint_is_detected_when_present(self):
        text = REAL_LISTING_TEXT.replace(
            "✨ Сдается просторная квартира",
            "✨ Сдается квартира с новым ремонтом",
        )
        listing = scraper._parse_message(_message(text))
        assert listing.renovation == "Новый ремонт"

    def test_district_underscore_is_normalized_to_space(self):
        text = REAL_LISTING_TEXT.replace("Район: #Ваке", "Район: #Диди_Дигоми")
        listing = scraper._parse_message(_message(text))
        assert listing.district == "Диди Дигоми"

    def test_taken_post_returns_none(self):
        # The critical live-caught bug (2026-09-17): the channel edits a post
        # to prepend "СДАНО" instead of deleting it, so without this check a
        # rented-out apartment would parse as a perfectly normal listing.
        assert scraper._parse_message(_message(REAL_TAKEN_TEXT)) is None

    def test_bare_photo_message_returns_none(self):
        assert scraper._parse_message(_message(None)) is None

    def test_texted_but_not_a_listing_returns_none(self):
        assert scraper._parse_message(_message("just chatting, no listing fields here")) is None


class TestAmenityChecks:
    def test_has_tv_matches_either_token(self):
        assert scraper._has_tv({"телевизор"}) is True
        assert scraper._has_tv({"smart tv"}) is True
        assert scraper._has_tv({"духовка", "парковка"}) is False

    def test_has_balcony_is_a_plain_substring_check(self):
        assert scraper._has_balcony("2 кондиционера | Балкон") is True
        assert scraper._has_balcony("нет балконов тут не встречается") is True  # "балкон" is a substring
        assert scraper._has_balcony("2 кондиционера") is False


class TestMatchesFilters:
    def _listing(self, **overrides):
        listing = scraper._parse_message(_message(REAL_LISTING_TEXT))
        for key, value in overrides.items():
            setattr(listing, key, value)
        return listing

    def test_price_max(self):
        listing = self._listing(price=1100)
        assert scraper._matches_filters(listing, 1000, None, None) is False
        assert scraper._matches_filters(listing, 1200, None, None) is True

    def test_rooms_is_an_or(self):
        listing = self._listing(rooms=3)
        assert scraper._matches_filters(listing, None, [1, 2], None) is False
        assert scraper._matches_filters(listing, None, [3, 4], None) is True

    def test_district_substring_match_either_direction(self):
        listing = self._listing(district="Ваке")
        assert scraper._matches_filters(listing, None, None, ["Сабуртало"]) is False
        assert scraper._matches_filters(listing, None, None, ["Ваке"]) is True

    def test_no_district_on_listing_excludes_when_filter_set(self):
        # Can't confirm a match -> exclude rather than guess, same as ss.ge.
        listing = self._listing(district=None)
        assert scraper._matches_filters(listing, None, None, ["Ваке"]) is False
