from datetime import datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.access import is_allowed
from app.bot.api_client import get_map
from app.i18n import t
from app.scrapers.registry import RESOURCE_SETS

router = Router()


def _region_keyboard() -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=region, callback_data=f"map_region:{region}")] for region in RESOURCE_SETS]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("map"))
async def cmd_map(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    await message.answer(t("bot.common.region_prompt"), reply_markup=_region_keyboard())


@router.callback_query(F.data.startswith("map_region:"))
async def process_map_region(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    region = callback.data.removeprefix("map_region:")
    telegram_user_id = callback.from_user.id
    await callback.message.edit_text(t("bot.common.region_chosen", region=region))

    result = await get_map(telegram_user_id, region)

    if not result["included_count"] and not result["skipped_count"]:
        await callback.message.answer(t("bot.common.nothing_found"))
        await callback.answer()
        return

    filename = f"map_{region}_{datetime.utcnow():%Y%m%d_%H%M}.html"
    caption = t("bot.map.caption", count=result["included_count"])
    if result["skipped_count"]:
        caption += t("bot.map.caption_skipped", skipped=result["skipped_count"])
    await callback.message.answer_document(
        BufferedInputFile(result["html"].encode("utf-8"), filename=filename), caption=caption
    )
    await callback.answer()
