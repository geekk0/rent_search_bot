import hmac
from dataclasses import dataclass

from fastapi import Header, HTTPException

from app.access import is_allowed
from app.backend.auth import verify_login_token
from app.config import settings


@dataclass
class Identity:
    # trusted=True: the bot itself, authenticated via the shared X-API-Key -
    # it's the source of truth for which real Telegram user is asking, so it
    # may specify telegram_user_id explicitly per-request.
    # trusted=False: a browser holding a /web login token - telegram_user_id
    # comes from the verified token only, never from anything the browser
    # itself supplies (that's the whole point - see resolve_uid below).
    trusted: bool
    telegram_user_id: int | None


async def resolve_identity(
    x_api_key: str | None = Header(None),
    x_auth_token: str | None = Header(None),
) -> Identity:
    if x_api_key is not None:
        # Constant-time (bytes, since compare_digest rejects non-ASCII str).
        if not hmac.compare_digest(x_api_key.encode(), settings.backend_api_key.encode()):
            raise HTTPException(status_code=401, detail="invalid API key")
        return Identity(trusted=True, telegram_user_id=None)

    if x_auth_token is not None:
        telegram_user_id = verify_login_token(x_auth_token)
        if telegram_user_id is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
        # A login link outlives the user's access (30 days): removing someone from the allowed ids
        # has to cut the web UI off as well, not only the bot.
        if not is_allowed(telegram_user_id):
            raise HTTPException(status_code=401, detail="access revoked")
        return Identity(trusted=False, telegram_user_id=telegram_user_id)

    raise HTTPException(status_code=401, detail="missing credentials")


def resolve_uid(identity: Identity, requested: int | None) -> int:
    """Which telegram_user_id a request acts as - trusted callers (the bot) may
    name anyone; everyone else is pinned to their own verified identity."""
    if identity.trusted:
        if requested is None:
            raise HTTPException(status_code=400, detail="telegram_user_id required")
        return requested
    return identity.telegram_user_id
