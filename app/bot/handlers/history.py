import asyncio
import html
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.access import is_allowed
from app.bot.api_client import list_search_history, start_rerun
from app.bot.handlers.search import run_search_and_notify
from app.bot.labels import AMENITY_KEYS, amenity_label, travel_mode_label
from app.i18n import t
from app.scrapers.registry import RESOURCE_SETS, get_region_currency

router = Router()

_TBILISI_TZ = ZoneInfo("Asia/Tbilisi")


def _region_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=region, callback_data=f"history_region:{region}")] for region in RESOURCE_SETS
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _run_again_keyboard(config_id: int) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=t("bot.history.run_again"), callback_data=f"history_run:{config_id}")]]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _summarize(config: dict) -> str:
    currency = get_region_currency(config["region"])
    anything = t("bot.common.any")
    rooms_summary = ", ".join(map(str, config["rooms"] or [])) or anything
    district_summary = html.escape(", ".join(config["district"] or [])) or anything
    amenities_summary = ", ".join(amenity_label(key, inline=True) for key in AMENITY_KEYS if config[f"require_{key}"]) or anything
    commute_lines = "".join(
        t(
            "bot.summary.commute_point", minutes=point["max_minutes"], address=html.escape(point["address"]),
            mode=travel_mode_label(point["travel_mode"], inline=True),
        )
        + "\n"
        for point in config["commute_points"]
    )
    yes, no_preference = t("bot.summary.yes"), t("bot.summary.no_preference")
    age = config["max_listing_age_days"]
    # created_at is a naive UTC timestamp (datetime.utcnow() on the backend) -
    # tag it UTC explicitly before converting, same reasoning as the
    # frontend's formatTbilisiTime.
    created_at_utc = datetime.fromisoformat(config["created_at"]).replace(tzinfo=ZoneInfo("UTC"))
    created_at = created_at_utc.astimezone(_TBILISI_TZ).strftime("%d.%m %H:%M")
    return (
        f"{created_at}\n"
        f"{t('bot.summary.price', price=config['price_max'] or '—', currency=currency)}\n"
        f"{t('bot.summary.rooms', rooms=rooms_summary)}\n"
        f"{t('bot.summary.districts', districts=district_summary)}\n"
        f"{t('bot.summary.amenities', amenities=amenities_summary)}\n"
        f"{t('bot.summary.exclude_year', value=yes if config['exclude_year_lease'] else no_preference)}\n"
        f"{t('bot.summary.exclude_long', value=yes if config['exclude_long_term_lease'] else no_preference)}\n"
        f"{commute_lines}"
        f"{t('bot.summary.age', age=t('bot.summary.age_days', count=age) if age else anything)}"
    )


@router.message(Command("history"))
async def cmd_history(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    await message.answer(t("bot.common.region_prompt"), reply_markup=_region_keyboard())


@router.callback_query(F.data.startswith("history_region:"))
async def process_history_region(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    region = callback.data.removeprefix("history_region:")
    telegram_user_id = callback.from_user.id
    await callback.message.edit_text(t("bot.common.region_chosen", region=region))

    configs = await list_search_history(telegram_user_id, region)

    if not configs:
        await callback.message.answer(t("bot.history.empty"))
        await callback.answer()
        return

    for config in configs:
        await callback.message.answer(_summarize(config), reply_markup=_run_again_keyboard(config["id"]))
    await callback.answer()


@router.callback_query(F.data.startswith("history_run:"))
async def process_history_run(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    config_id = int(callback.data.removeprefix("history_run:"))
    telegram_user_id = callback.from_user.id

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer()
    # Ownership check + clone-and-rerun both happen server-side now (backend's
    # POST /searches/{id}/rerun) - a 404 there (not-owned or missing) surfaces
    # through run_search_and_notify's generic httpx.HTTPError branch below,
    # same as any other backend failure.
    asyncio.create_task(run_search_and_notify(start_rerun(config_id, telegram_user_id), callback.message, telegram_user_id))
