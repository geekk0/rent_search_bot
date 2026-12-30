import asyncio
from contextlib import asynccontextmanager

from telethon import TelegramClient

from app.config import settings
from app.paths import data_path
from app.scrapers.rate_limit import LoopLocal

SESSION_PATH = data_path("rent_bot_userbot")

_lock = LoopLocal(asyncio.Lock)


@asynccontextmanager
async def telegram_client():
    """The one Telegram userbot connection, used by one search at a time.

    Every Telegram source of every running search shares a single userbot session. Its file is
    SQLite ("database is locked" when two clients use it at once) and Telegram does not like two
    simultaneous connections on one session, so searches take turns - each source only needs the
    connection for the few seconds of reading a channel.
    """
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        raise RuntimeError("TELEGRAM_API_ID / TELEGRAM_API_HASH not set - see README (Setup).")
    async with _lock.get():
        async with TelegramClient(str(SESSION_PATH), settings.telegram_api_id, settings.telegram_api_hash) as client:
            yield client
