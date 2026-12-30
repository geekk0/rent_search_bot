"""Prints a login link for the offline demo (see docker-compose.demo.yml).

Normally only the bot hands out login links (/web); the demo runs without Telegram."""

from app.backend.auth import create_login_token
from app.config import settings


def main() -> None:
    if not settings.demo_mode:
        raise SystemExit("DEMO_MODE is off - use /web in the bot to get a login link")
    link = f"{settings.public_backend_url}/?token={create_login_token(settings.telegram_admin_id)}"
    print(f"\n  Demo is starting. Open this link in a few seconds:\n\n  {link}\n", flush=True)


if __name__ == "__main__":
    main()
