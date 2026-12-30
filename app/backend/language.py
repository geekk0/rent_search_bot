from fastapi import Header, Query, Request
from sqlalchemy.exc import SQLAlchemyError

from app import i18n
from app.backend.auth import verify_login_token
from app.db.models import UserSetting
from app.db.session import async_session


async def stored_language(telegram_user_id: int | None) -> str | None:
    if telegram_user_id is None:
        return None
    try:
        async with async_session() as session:
            row = await session.get(UserSetting, telegram_user_id)
    except SQLAlchemyError:
        return None  # rendering in a default language beats failing the request
    return row.language if row else None


async def use_request_language(
    request: Request,
    lang: str | None = Query(None),
    accept_language: str | None = Header(None),
    x_auth_token: str | None = Header(None),
    telegram_user_id: int | None = Query(None),
) -> None:
    """Sets the language this request's texts are rendered in: an explicit ?lang=, else the language
    the person chose (looked up by their login token, or by the id the bot names), else the browser's
    Accept-Language, else the default. Never fails - a request without credentials is rejected by its
    own authentication, not here."""
    uid = telegram_user_id
    if x_auth_token:
        uid = verify_login_token(x_auth_token) or uid
    explicit = lang if lang in i18n.language_codes() else None
    i18n.current_language.set(
        explicit or i18n.pick_language(await stored_language(uid), *i18n.parse_accept_language(accept_language))
    )
