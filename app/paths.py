from pathlib import Path

from app.config import settings

# State that must survive rebuilding a container lives here: the Telegram userbot session and the
# scrapers' cross-process rate-limit files. Unset (the dev layout) it is next to the scraper modules,
# where the bind-mounted ./app makes it visible to host scripts too; the production compose file points
# DATA_DIR at a mounted volume instead, so none of it is baked into the image.
_DEFAULT_DIR = Path(__file__).parent / "scrapers"


def data_path(name: str) -> Path:
    return (Path(settings.data_dir) if settings.data_dir else _DEFAULT_DIR) / name
