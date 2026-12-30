from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base

engine = create_async_engine(settings.database_url)
async_session = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    # No Alembic in this project - create_all only creates missing TABLES, so
    # a column added to an existing model (like commute_points/commute_details,
    # 2026-09-21) needs its own idempotent ALTER here. Old columns are left in
    # place, unmapped - SQLAlchemy ignores columns it doesn't map, so this is
    # zero-risk versus DROP COLUMN.
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text("ALTER TABLE search_configs ADD COLUMN IF NOT EXISTS commute_points JSON DEFAULT '[]'::json")
        )
        await conn.execute(
            text("ALTER TABLE listings ADD COLUMN IF NOT EXISTS commute_details JSON DEFAULT '[]'::json")
        )
        await conn.execute(
            text(
                "ALTER TABLE search_configs ADD COLUMN IF NOT EXISTS exclude_long_term_lease "
                "BOOLEAN DEFAULT false"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE search_configs ADD COLUMN IF NOT EXISTS require_central_heating "
                "BOOLEAN DEFAULT false"
            )
        )
        # One-time backfill so /history's "повторить поиск" on a pre-migration
        # SearchConfig doesn't silently rerun with no commute filter at all -
        # guarded so it's a no-op on later startups. Postgres's `json` type has
        # no `=` operator (unlike `jsonb`), so the guard casts to text instead.
        await conn.execute(text("ALTER TABLE listings ADD COLUMN IF NOT EXISTS coordinates_source VARCHAR(20)"))
        await conn.execute(text("ALTER TABLE search_runs ADD COLUMN IF NOT EXISTS funnel JSON"))
        # Only databases that ever had the old single-point columns (commute_address,
        # travel_mode, max_commute_minutes) can be backfilled - a fresh install does not
        # have them (the models no longer map them), and referencing them there fails.
        has_legacy_columns = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'search_configs' "
                    "AND column_name IN ('commute_address', 'travel_mode', 'max_commute_minutes')"
                )
            )
        ).scalar() == 3
        if has_legacy_columns:
            await conn.execute(
                text(
                    """
                    UPDATE search_configs
                    SET commute_points = json_build_array(
                        json_build_object(
                            'address', commute_address,
                            'travel_mode', travel_mode,
                            'max_minutes', max_commute_minutes
                        )
                    )
                    WHERE commute_address IS NOT NULL AND commute_points::text = '[]'
                    """
                )
            )
