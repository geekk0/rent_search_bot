from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.access import is_allowed
from app.bot.api_client import clear_listings
from app.i18n import t
from app.scrapers.registry import RESOURCE_SETS

router = Router()


def _region_keyboard() -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=region, callback_data=f"clear_region:{region}")] for region in RESOURCE_SETS]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("clear"))
async def cmd_clear(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    # Region-scoped, same reasoning as /top - clearing Tbilisi
    # shouldn't also wipe Batumi.
    await message.answer(t("bot.clear.prompt"), reply_markup=_region_keyboard())


@router.callback_query(F.data.startswith("clear_region:"))
async def process_clear_region(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    region = callback.data.removeprefix("clear_region:")
    telegram_user_id = callback.from_user.id

    await clear_listings(telegram_user_id, region)

    await callback.message.edit_text(t("bot.clear.done", region=region))
    await callback.answer()
