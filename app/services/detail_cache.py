import logging
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.db.models import ListingDetail
from app.db.session import async_session

logger = logging.getLogger(__name__)

# The parts of a listing page worth keeping (the rest is photos, phone numbers, free text).
KEPT_KEYS = (
    "state", "internet", "wiFi", "washingMachine", "tv", "balcony", "heating", "locationLatitude", "locationLongitude",
)


def trim(page_data: dict) -> dict:
    return {key: page_data.get(key) for key in KEPT_KEYS}


async def get(source: str, source_id: str) -> dict | None:
    """The stored details if they are fresh enough. A broken database is a cache miss, never an error."""
    try:
        async with async_session() as session:
            row = await session.get(ListingDetail, (source, source_id))
    except SQLAlchemyError:
        logger.exception("Detail cache read failed for %s/%s", source, source_id)
        return None
    if row is None or datetime.utcnow() - row.fetched_at > timedelta(days=settings.detail_cache_days):
        return None
    return row.data


async def put(source: str, source_id: str, data: dict) -> None:
    try:
        async with async_session() as session:
            await session.merge(ListingDetail(source=source, source_id=source_id, data=data, fetched_at=datetime.utcnow()))
            await session.commit()
    except SQLAlchemyError:
        logger.exception("Detail cache write failed for %s/%s", source, source_id)
