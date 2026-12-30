import httpx
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import i18n
from app.access import is_allowed
from app.bot.api_client import set_language
from app.bot.language import remember
from app.i18n import t

router = Router()


@router.message(Command("language"))
async def cmd_language(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    buttons = [
        [InlineKeyboardButton(text=language.name, callback_data=f"lang_set:{language.code}")]
        for language in i18n.available_languages()
    ]
    await message.answer(t("bot.language.prompt"), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("lang_set:"))
async def process_language(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    code = callback.data.removeprefix("lang_set:")
    chosen = next((language for language in i18n.available_languages() if language.code == code), None)
    if chosen is None:
        await callback.answer()
        return
    try:
        await set_language(callback.from_user.id, code)
    except httpx.HTTPError:
        await callback.answer(t("bot.run.start_failed"), show_alert=True)
        return
    remember(callback.from_user.id, code)
    i18n.current_language.set(code)  # the confirmation is already in the new language
    await callback.message.edit_text(t("bot.language.changed", language=chosen.name))
    await callback.answer()
