import os

# Tests exercise code that logs through logfire without configuring it; without this every
# such call prints a "not configured" warning.
os.environ.setdefault("LOGFIRE_IGNORE_NO_CONFIG", "1")


import asyncio  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402


@pytest.fixture(scope="session")
def _test_database_url():
    """A throwaway `<database>_test` on the same Postgres server as DATABASE_URL, created for the
    test session and dropped after it - the pipeline's persistence (flushes, foreign keys, deletes)
    can only be tested against the real thing. Tests that use it are skipped when no Postgres is
    reachable, so the rest of the suite still runs anywhere."""
    from app.config import settings
    from app.db.models import Base

    url = make_url(settings.database_url)
    test_name = f"{url.database}_test"

    async def admin(statement: str) -> None:
        engine = create_async_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                await conn.execute(text(statement))
        finally:
            await engine.dispose()

    async def create() -> None:
        await admin(f'DROP DATABASE IF EXISTS "{test_name}" WITH (FORCE)')
        await admin(f'CREATE DATABASE "{test_name}"')
        engine = create_async_engine(url.set(database=test_name), poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()

    try:
        asyncio.run(create())
    except Exception as exc:  # noqa: BLE001 - any connection problem means "no database here"
        if os.environ.get("REQUIRE_DATABASE"):  # CI: a missing database must not turn into a green run
            pytest.fail(f"REQUIRE_DATABASE is set but Postgres is unreachable ({type(exc).__name__}: {exc})")
        pytest.skip(f"no Postgres to test against ({type(exc).__name__})")
    yield url.set(database=test_name)
    try:
        asyncio.run(admin(f'DROP DATABASE IF EXISTS "{test_name}" WITH (FORCE)'))
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture
def db(_test_database_url):
    """An empty test database for one test, as a session factory (NullPool: every test runs its
    own event loop via asyncio.run, so connections cannot be shared between tests)."""
    engine = create_async_engine(_test_database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def truncate() -> None:
        async with engine.begin() as conn:
            await conn.execute(
                text("TRUNCATE listings, price_history, search_runs, search_configs, geocode_cache, listing_details, user_settings RESTART IDENTITY CASCADE")
            )

    asyncio.run(truncate())
    return factory


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """No scraper politeness sleeps in tests, and every test starts and ends without a run context."""
    from app.scrapers import cian, ss_ge
    from app.services import scan_context

    async def no_wait():
        return None

    monkeypatch.setattr(ss_ge, "_wait_for_global_rate_limit", no_wait)
    monkeypatch.setattr(cian, "_wait_for_global_rate_limit", no_wait)
    scan_context.reset()
    yield
    scan_context.reset()


@pytest.fixture
def detail_fetches(monkeypatch):
    """ss.ge detail pages answer with an amenity-rich listing; the list records which URLs were fetched."""
    from app.scrapers.ss_ge import SsGeScraper

    fetched: list[str] = []

    async def fake_fetch(self, session, url):
        fetched.append(url)
        return {"internet": True, "state": "Новый ремонт"}

    monkeypatch.setattr(SsGeScraper, "_fetch_application_data", fake_fetch)
    return fetched


@pytest.fixture(autouse=True)
def memory_detail_cache(request, monkeypatch):
    """Scraper tests must not need a database: the listing-detail cache is an in-memory dict there.
    Tests of the cache itself (and anything using the `db` fixture) get the real thing."""
    if "db" in request.fixturenames:
        return None
    from app.services import detail_cache

    store: dict[tuple[str, str], dict] = {}

    async def get(source, source_id):
        return store.get((source, source_id))

    async def put(source, source_id, data):
        store[(source, source_id)] = data

    monkeypatch.setattr(detail_cache, "get", get)
    monkeypatch.setattr(detail_cache, "put", put)
    return store
