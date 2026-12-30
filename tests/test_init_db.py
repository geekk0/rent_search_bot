"""init_db() is the only migration mechanism (no Alembic): it must work on a database that has never
seen this project, on an old one that predates later columns, and when run again."""

import asyncio

import pytest
from sqlalchemy import text

from app.db import session as db_session
from app.db.models import Base

# Columns init_db adds with ALTER TABLE (everything else comes from create_all).
ALTER_MANAGED = {
    "search_configs": ["commute_points", "exclude_long_term_lease", "require_central_heating"],
    "listings": ["commute_details", "coordinates_source"],
    "search_runs": ["funnel"],
}
LEGACY_COLUMNS = "ADD COLUMN commute_address TEXT, ADD COLUMN travel_mode VARCHAR(30), ADD COLUMN max_commute_minutes INTEGER"


@pytest.fixture
def database(db, monkeypatch):
    """The empty test database wired in as the app's engine; the full schema is restored afterwards
    so the other test modules find their tables."""
    engine = db.kw["bind"]
    monkeypatch.setattr(db_session, "engine", engine)

    async def run(callback):
        async with engine.begin() as conn:
            return await callback(conn)

    def sync(callback):
        return asyncio.run(run(callback))

    sync(lambda conn: conn.run_sync(Base.metadata.drop_all))
    yield sync
    sync(lambda conn: conn.run_sync(Base.metadata.drop_all))
    sync(lambda conn: conn.run_sync(Base.metadata.create_all))


def _columns(sync) -> dict[str, set[str]]:
    async def read(conn):
        rows = await conn.execute(text("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'"))
        found: dict[str, set[str]] = {}
        for table, column in rows:
            found.setdefault(table, set()).add(column)
        return found

    return sync(read)


def _assert_schema_complete(sync) -> None:
    found = _columns(sync)
    for table in Base.metadata.sorted_tables:
        missing = {column.name for column in table.columns} - found.get(table.name, set())
        assert not missing, f"{table.name} lacks {sorted(missing)} after init_db()"


class TestInitDb:
    def test_a_fresh_database_starts_up(self, database):
        # Regression (2026-10-15): the backfill referenced columns only old databases have, so the
        # backend crashed on startup for everyone installing from scratch.
        asyncio.run(db_session.init_db())
        _assert_schema_complete(database)

    def test_running_it_again_changes_nothing(self, database):
        asyncio.run(db_session.init_db())
        asyncio.run(db_session.init_db())
        _assert_schema_complete(database)

    def test_an_old_database_gets_the_columns_added_later(self, database):
        async def make_old_schema(conn):
            await conn.run_sync(Base.metadata.create_all)
            for table, columns in ALTER_MANAGED.items():
                for column in columns:
                    await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))

        database(make_old_schema)
        for table, columns in ALTER_MANAGED.items():
            assert not set(columns) & _columns(database)[table]
        asyncio.run(db_session.init_db())
        _assert_schema_complete(database)

    def test_the_single_point_commute_columns_of_an_old_database_are_carried_over(self, database):
        async def make_old_schema(conn):
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(f"ALTER TABLE search_configs {LEGACY_COLUMNS}"))
            for table, columns in ALTER_MANAGED.items():  # the old schema predates all of these
                for column in columns:
                    await conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
            await conn.execute(text(
                "INSERT INTO search_configs (telegram_user_id, region, created_at, require_new_renovation, require_internet, "
                "require_washing_machine, require_tv, require_balcony, exclude_year_lease, commute_address, travel_mode, "
                "max_commute_minutes) VALUES (1, 'tbilisi', now(), false, false, false, false, false, true, "
                "'метро Делиси', 'foot-walking', 12)"
            ))

        database(make_old_schema)
        asyncio.run(db_session.init_db())

        async def read(conn):
            return (await conn.execute(text("SELECT commute_points FROM search_configs"))).scalar()

        assert database(read) == [{"address": "метро Делиси", "travel_mode": "foot-walking", "max_minutes": 12}]

        # and a second start must not touch what is there now
        asyncio.run(db_session.init_db())
        assert database(read) == [{"address": "метро Делиси", "travel_mode": "foot-walking", "max_minutes": 12}]
