import base64
import hashlib
import hmac
import time

from app.config import settings

# A personal convenience link (sent by the bot's /web command), not a bank
# login - long-lived but not forever, and trivially refreshed anytime by
# running /web again.
_TOKEN_TTL_SECONDS = 30 * 24 * 3600


def _sign(payload: str) -> str:
    return hmac.new(settings.backend_api_key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def create_login_token(telegram_user_id: int) -> str:
    expires_at = int(time.time()) + _TOKEN_TTL_SECONDS
    payload = f"{telegram_user_id}.{expires_at}"
    raw = f"{payload}.{_sign(payload)}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def verify_login_token(token: str) -> int | None:
    try:
        padded = token + "=" * (-len(token) % 4)
        uid_str, expires_str, signature = base64.urlsafe_b64decode(padded.encode()).decode().split(".")
    except (ValueError, UnicodeDecodeError):
        return None

    # Constant-time comparison - this gates real per-user data access, not
    # worth leaving open to a timing side-channel for the sake of `==`.
    if not hmac.compare_digest(_sign(f"{uid_str}.{expires_str}"), signature):
        return None
    if int(expires_str) < time.time():
        return None
    return int(uid_str)
