import time

import httpx
from aiogram import BaseMiddleware

from app import i18n
from app.access import is_allowed
from app.bot.api_client import get_me

_CACHE_SECONDS = 60
# person -> (the language they chose or None, valid until). Saves a backend call per message.
_cache: dict[int, tuple[str | None, float]] = {}


def remember(telegram_user_id: int, language: str | None) -> None:
    _cache[telegram_user_id] = (language, time.monotonic() + _CACHE_SECONDS)


async def chosen_language(telegram_user_id: int) -> str | None:
    cached = _cache.get(telegram_user_id)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    try:
        language = (await get_me(telegram_user_id))["language"]
    except httpx.HTTPError:
        return None  # backend trouble: use the Telegram language for now, ask again next time
    remember(telegram_user_id, language)
    return language


class LanguageMiddleware(BaseMiddleware):
    """Makes every handler of an update write in the person's language: the one they chose with
    /language, else the language of their Telegram app, else the default."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        chosen = await chosen_language(user.id) if user and is_allowed(user.id) else None
        token = i18n.current_language.set(i18n.pick_language(chosen, user.language_code if user else None))
        try:
            return await handler(event, data)
        finally:
            i18n.current_language.reset(token)
