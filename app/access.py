from app.config import settings


def allowed_user_ids() -> frozenset[int]:
    """Who may use the bot and the web UI: the admin plus TELEGRAM_ALLOWED_IDS (comma-separated)."""
    ids = {settings.telegram_admin_id}
    for part in settings.telegram_allowed_ids.split(","):
        if part.strip():
            ids.add(int(part))  # a typo fails loudly instead of silently locking someone out
    return frozenset(ids)


def is_allowed(user_id: int | None) -> bool:
    return user_id is not None and user_id in allowed_user_ids()
