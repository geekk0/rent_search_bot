import logging
import xml.etree.ElementTree as ET

import httpx

CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
FALLBACK_RUB_PER_USD = 90.0  # used only if CBR is unreachable - precision doesn't matter here

logger = logging.getLogger(__name__)


async def get_rub_per_usd() -> float:
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(CBR_DAILY_URL, timeout=10)
            response.raise_for_status()
        root = ET.fromstring(response.content)
        for valute in root.findall("Valute"):
            if valute.findtext("CharCode") == "USD":
                nominal = float(valute.findtext("Nominal").replace(",", "."))
                value = float(valute.findtext("Value").replace(",", "."))
                return value / nominal
    except (httpx.HTTPError, ET.ParseError, AttributeError, ValueError):
        logger.exception("Failed to fetch CBR USD rate, using fallback")

    return FALLBACK_RUB_PER_USD


async def convert(amount: int, from_currency: str, to_currency: str) -> int:
    """Rough conversion for filtering purposes - not for anything money actually changes hands over."""
    if from_currency == to_currency:
        return amount

    rub_per_usd = await get_rub_per_usd()
    if from_currency == "$" and to_currency == "₽":
        return round(amount * rub_per_usd)
    if from_currency == "₽" and to_currency == "$":
        return round(amount / rub_per_usd)

    raise ValueError(f"Unsupported currency pair: {from_currency} -> {to_currency}")
