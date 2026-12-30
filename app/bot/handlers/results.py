import html
from datetime import datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.access import is_allowed
from app.bot.api_client import get_top_listings
from app.i18n import t
from app.scrapers.registry import RESOURCE_SETS

router = Router()

_CURRENCY_SYMBOLS = {"RUB": "₽", "USD": "$", "GEL": "₾"}

# One page at a time, "Показать ещё" fetches the next with an increasing offset.
_PAGE_SIZE = 10

# Keys are the same OpenRouteService profile names as handlers/search.py's
# _TRAVEL_MODES - used just for display here, so kept as its own small map
# rather than importing that FSM-specific module. Falls back to the walking
# icon for None (rows written before commute_details stored travel_mode at
# all, see CommuteResult.travel_mode) or any future/unrecognized profile.
_TRAVEL_MODE_ICONS = {"foot-walking": "🚶", "cycling-regular": "🚲", "driving-car": "🚗"}


def _posted_ago(posted_at_iso: str | None) -> str:
    if posted_at_iso is None:
        return t("bot.results.posted_unknown")
    days = (datetime.utcnow() - datetime.fromisoformat(posted_at_iso)).days
    if days <= 0:
        return t("bot.results.posted_today")
    return t("bot.results.posted_days_ago", count=days)


def _region_keyboard() -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=region, callback_data=f"top_region:{region}")] for region in RESOURCE_SETS]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("top"))
async def cmd_top(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    # Region-scoped, not a global top-N - Tbilisi and
    # Batumi listings aren't comparable against each other (different search
    # criteria entirely each time), mixing them into one ranked list was
    # never actually useful, just confusing once a second region existed.
    await message.answer(t("bot.common.region_prompt"), reply_markup=_region_keyboard())


@router.callback_query(F.data.startswith("top_region:"))
async def process_top_region(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    region = callback.data.removeprefix("top_region:")
    await callback.message.edit_text(t("bot.common.region_chosen", region=region))
    await _send_top(callback.message, callback.from_user.id, region, offset=0)
    await callback.answer()


@router.callback_query(F.data.startswith("top_more:"))
async def process_top_more(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    region, _, offset_str = callback.data.removeprefix("top_more:").partition(":")
    await callback.message.edit_reply_markup(reply_markup=None)
    await _send_top(callback.message, callback.from_user.id, region, offset=int(offset_str))
    await callback.answer()


async def _send_top(message: Message, telegram_user_id: int, region: str, offset: int) -> None:
    listings = await get_top_listings(telegram_user_id, region, limit=_PAGE_SIZE, offset=offset)

    if not listings:
        if offset == 0:
            await message.answer(t("bot.common.nothing_found"))
        else:
            await message.answer(t("bot.results.end"))
        return

    for listing in listings:
        currency = _CURRENCY_SYMBOLS.get(listing["price_currency"], listing["price_currency"])
        # A listing whose own address never geocoded (lat/lon None) is excluded by
        # pipeline.py's too_far filter whenever the search has commute_points
        # configured: showing one that cannot be placed on the map would defeat
        # the point of filtering by distance.
        address_line = html.escape(listing["address_raw"] or "")
        if listing.get("coordinates_source") == "pin":
            address_line += "\n" + t("bot.results.by_pin")
        commute_line = "".join(
            f"{_TRAVEL_MODE_ICONS.get(d['travel_mode'], '🚶')} "
            + (
                t("bot.results.commute_minutes", address=html.escape(d["address"]), minutes=d["minutes"])
                if d["minutes"] is not None
                else t("bot.results.commute_unchecked", address=html.escape(d["address"]))
            )
            + "\n"
            for d in listing["commute_details"]
        )
        renovation_line = (
            t("bot.results.renovation", renovation=html.escape(listing["renovation"])) + "\n" if listing["renovation"] else ""
        )
        headline = t(
            "bot.results.headline", price=f"{listing['price']:,}", currency=currency, area=listing["area_m2"],
            count=listing["rooms"] or 0,
        )
        await message.answer(
            f"{headline}\n"
            f"{address_line}\n"
            f"{_posted_ago(listing['posted_at'])}\n"
            f"{renovation_line}"
            f"{commute_line}"
            f"{t('bot.results.score', score=format(listing['score'], '.2f'))}\n"
            f"{html.escape(listing['url'])}"
        )

    if len(listings) == _PAGE_SIZE:
        next_offset = offset + _PAGE_SIZE
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=t("bot.results.more_button"), callback_data=f"top_more:{region}:{next_offset}")]]
        )
        await message.answer(t("bot.results.more_hint"), reply_markup=keyboard)
