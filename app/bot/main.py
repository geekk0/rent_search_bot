import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError

from app.bot.handlers import clear, history, language, map as map_handler, results, search, web
from app.bot.language import LanguageMiddleware
from app.config import settings
from app.log_filters import SecretMaskingFilter

logger = logging.getLogger(__name__)

RETRY_DELAY_SECONDS = 10


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    for handler in logging.getLogger().handlers:
        handler.addFilter(SecretMaskingFilter())

    # DB schema creation now lives in the backend's own startup (app/backend/main.py) -
    # the bot no longer touches the DB at all, only the backend's HTTP API.
    bot = Bot(token=settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.middleware(LanguageMiddleware())
    dp.callback_query.middleware(LanguageMiddleware())
    dp.include_router(search.router)
    dp.include_router(results.router)
    dp.include_router(clear.router)
    dp.include_router(history.router)
    dp.include_router(map_handler.router)
    dp.include_router(web.router)
    dp.include_router(language.router)

    # watchfiles only restarts this process on a file change, not on crash - a
    # transient network blip at startup (seen live 2026-09-16) would otherwise
    # kill the bot silently until someone notices and manually restarts it.
    while True:
        try:
            await dp.start_polling(bot)
        except TelegramNetworkError:
            logger.exception("Lost connection to Telegram, retrying in %ss", RETRY_DELAY_SECONDS)
            await asyncio.sleep(RETRY_DELAY_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
