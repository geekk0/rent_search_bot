from app.config import settings
from app.scrapers.base import BaseScraper
from app.scrapers.batumi_telegram import BatumiTelegramScraper
from app.scrapers.best_batumi_apts import BestBatumiAptsScraper
from app.scrapers.cian import CianScraper
from app.scrapers.demo import DEMO_DISTRICTS, demo_scrapers
from app.scrapers.restate_tbilisi import RestateTbilisiScraper
from app.scrapers.ss_ge import BATUMI_CITY_ID, BATUMI_DISTRICT_IDS, TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.scrapers.telegram_channel import TelegramChannelScraper

# One resource set per region you actually live in / search from. A plain dict is
# enough here - the list of regions is human-curated and small, no need for a
# DB-backed admin UI for a personal tool.
RESOURCE_SETS: dict[str, list[BaseScraper]] = {
    "moscow": [CianScraper(region_id=1)],  # 1 = Москва, confirmed live via Cian's own geo data
    "tbilisi": [
        SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS),
        TelegramChannelScraper(channel="tbilisi_rent_ge"),
        RestateTbilisiScraper(channel="restate_tbilisi_arenda"),
    ],
    "batumi": [
        SsGeScraper(city_id=BATUMI_CITY_ID, district_ids=BATUMI_DISTRICT_IDS),
        BatumiTelegramScraper(channel="rentflat_batumi1"),
        BestBatumiAptsScraper(channel="bestbatumiapts"),
    ],
}


if settings.demo_mode:
    # Only the demo region, so nothing in a demo run can reach a real site.
    RESOURCE_SETS = {"demo": demo_scrapers()}


def get_resource_set(region: str) -> list[BaseScraper]:
    try:
        return RESOURCE_SETS[region]
    except KeyError:
        raise ValueError(f"Unknown region: {region!r}. Known: {list(RESOURCE_SETS)}") from None


# Static, not fetched live - enumerating districts from ss.ge means scanning many
# pages (~30-60s, checked live 2026-09-16), far too slow for a bot dialog. These
# are ss.ge's own subdistrictTitle values seen across Tbilisi listings; admin
# districts don't change often enough to justify keeping this dynamic.
#
# "Сололаки" is the odd one out - it's a colloquial neighborhood (part of the
# Мтацминда admin district) that never appears in subdistrictTitle/districtTitle,
# only in listing titles. Matchable because SsGeScraper falls back to checking
# the title text when the structured address fields don't contain the district.
#
# Batumi's list came straight from ss.ge's own city/district hierarchy data
# (see ss_ge.py's BATUMI_DISTRICT_IDS comment) - real subdistrict names, not
# sampled from live listings the way Tbilisi's were. @rentflat_batumi1 (the
# other Batumi source) has no district tag at all, so this only ever narrows
# down the ss.ge side of a Batumi search.
KNOWN_DISTRICTS: dict[str, list[str]] = {
    "demo": DEMO_DISTRICTS,
    "tbilisi": [
        "Вазисубани", "Ваке", "Варкетили", "Вашлиджвари", "Ведзиси", "Вера",
        "Глдани", "Дигоми", "Диди Дигоми", "Дидубе", "Исани", "Месаме Масиви",
        "Мтацминда", "Мухиани", "Надзаладеви", "Озеро Лиси", "Ортачала",
        "Плато Нуцубидзе", "Важа-Пшавела", "Сабуртало", "Самгори", "Санзона",
        "Сололаки", "Темка", "Чугурети",
    ],
    "batumi": [
        "Район аэропорта", "Район Агмашенебели", "Район Багратиони",
        "Район Бони-Городок", "Поселок Тамар", "Район Кахабери",
        "Район Руставели", "Район Старый Батуми", "Район Химшиашвили",
        "Район Джавахишвили", "Махинджаури", "Пивзаодский район",
    ],
    # Okrugs (administrative districts, ~11), not raions - Moscow has 125+
    # raions (65 already seen live in just 8 scanned pages), way too many for
    # a button keyboard. CianScraper._district_match_candidates() matches
    # against both okrug and raion names either way, so a raion-level string
    # would still work if ever entered some other way.
    "moscow": ["ВАО", "ЗАО", "ЗелАО", "НАО (Новомосковский)", "САО", "СВАО", "СЗАО", "ЦАО", "ЮАО", "ЮВАО", "ЮЗАО"],
}


def get_known_districts(region: str) -> list[str]:
    return KNOWN_DISTRICTS.get(region, [])


# Which currency each region's price filter is actually compared against - must
# match the price_currency each region's scrapers report (ss.ge -> USD, Cian ->
# RUB), or a user's price_min/price_max means something completely different
# from what the bot asked for.
REGION_CURRENCY: dict[str, str] = {
    "demo": "$",
    "tbilisi": "$",
    "batumi": "$",
    "moscow": "₽",
}


def get_region_currency(region: str) -> str:
    return REGION_CURRENCY.get(region, "")
