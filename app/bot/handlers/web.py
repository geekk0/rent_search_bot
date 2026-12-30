from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from app.access import is_allowed
from app.bot.api_client import create_login_link
from app.config import settings
from app.i18n import t

router = Router()


@router.message(Command("web"))
async def cmd_web(message: Message) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    telegram_user_id = message.from_user.id
    token = await create_login_link(telegram_user_id)
    url = f"{settings.public_backend_url}/?token={token}"
    await message.answer(t("bot.web.link", url=url))
