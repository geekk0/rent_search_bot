"""Several people using one instance: shared resources must not be raced, searches queue instead of
colliding, access is an explicit list that the web UI honours too, and nobody sees anyone else's data."""

import asyncio
import time
import types
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app import access
from app.backend import deps
from app.backend.auth import create_login_token
from app.backend.routes import router
from app.db.models import Listing, SearchConfig, SearchRun
from app.scrapers import telegram_session
from app.scrapers.rate_limit import GlobalRateLimit
from app.i18n import render
from app.services import runs, scan_context


class TestGlobalRateLimit:
    def test_concurrent_waiters_go_one_at_a_time(self, tmp_path):
        # Without the lock, waiters that read the same timestamp slept the same time and fired together.
        limiter = GlobalRateLimit(tmp_path / "last", interval=0.15)
        fired: list[float] = []

        async def request():
            await limiter.wait()
            fired.append(time.monotonic())

        async def main():
            await asyncio.gather(*(request() for _ in range(4)))

        asyncio.run(main())
        gaps = [later - earlier for earlier, later in zip(sorted(fired), sorted(fired)[1:], strict=False)]
        assert all(gap >= 0.13 for gap in gaps), gaps

    def test_the_file_makes_separate_limiters_wait_for_each_other(self, tmp_path):
        first, second = GlobalRateLimit(tmp_path / "last", 0.2), GlobalRateLimit(tmp_path / "last", 0.2)

        async def main():
            await first.wait()
            started = time.monotonic()
            await second.wait()  # another "process" sharing the file
            return time.monotonic() - started

        assert asyncio.run(main()) >= 0.18

    def test_usable_from_several_event_loops(self, tmp_path):
        limiter = GlobalRateLimit(tmp_path / "last", 0.0)
        asyncio.run(limiter.wait())
        asyncio.run(limiter.wait())  # a lock bound to the first loop would break here


class TestTelegramSessionIsShared:
    def test_only_one_search_uses_the_connection_at_a_time(self, monkeypatch):
        state = {"inside": 0, "max": 0}

        class FakeClient:
            def __init__(self, *args):
                pass

            async def __aenter__(self):
                state["inside"] += 1
                state["max"] = max(state["max"], state["inside"])
                return self

            async def __aexit__(self, *exc):
                state["inside"] -= 1
                return False

        monkeypatch.setattr(telegram_session, "TelegramClient", FakeClient)
        monkeypatch.setattr(telegram_session.settings, "telegram_api_id", 1)
        monkeypatch.setattr(telegram_session.settings, "telegram_api_hash", "h")

        async def search():
            async with telegram_session.telegram_client():
                await asyncio.sleep(0.02)

        async def main():
            await asyncio.gather(*(search() for _ in range(4)))

        asyncio.run(main())
        assert state["max"] == 1

    def test_missing_credentials_are_reported_before_connecting(self, monkeypatch):
        monkeypatch.setattr(telegram_session.settings, "telegram_api_id", 0)

        async def use():
            async with telegram_session.telegram_client():
                pass

        with pytest.raises(RuntimeError, match="TELEGRAM_API_ID"):
            asyncio.run(use())


class _Config:
    def __init__(self, uid: int) -> None:
        self.telegram_user_id, self.id, self.region = uid, uid, "tbilisi"


@pytest.fixture
def queue(monkeypatch):
    """The run lifecycle with the database and the pipeline replaced; `gates[uid]` lets a test
    decide when that user's search finishes, `started` records the order searches began."""
    finished: dict[int, dict] = {}
    gates: dict[int, asyncio.Event] = {}
    started: list[int] = []
    ids = iter(range(1, 100))

    async def create_row(config):
        return next(ids)

    async def finish(run_id, **fields):
        finished[run_id] = fields

    async def fake_search(config):
        started.append(config.telegram_user_id)
        await gates[config.telegram_user_id].wait()
        return [], [], "ok"

    monkeypatch.setattr(runs, "_create_run_row", create_row)
    monkeypatch.setattr(runs, "_finish", finish)
    monkeypatch.setattr(runs, "run_search", fake_search)
    monkeypatch.setattr(runs.settings, "max_concurrent_searches", 1)
    runs._active.clear()
    runs._waiting.clear()
    return types.SimpleNamespace(finished=finished, gates=gates, started=started)


def _start(uid: int):
    async def create():
        return _Config(uid)

    return runs.start_run(uid, create)


def _run(scenario):
    """Runs a queue scenario with a deadline: a slot that is never freed must fail the test, not hang CI."""

    async def bounded():
        return await asyncio.wait_for(scenario, timeout=5)

    return asyncio.run(bounded())


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


class TestSearchQueue:
    def test_a_second_user_waits_for_the_first_then_runs(self, queue):
        queue.gates.update({1: asyncio.Event(), 2: asyncio.Event()})

        async def scenario():
            first, second = await _start(1), await _start(2)
            await _settle()
            assert queue.started == [1]
            assert render(runs.current_stage(second), "ru") == "В очереди: впереди поисков — 1"
            assert runs.current_stage(first) != runs.current_stage(second)

            queue.gates[1].set()
            await runs._active[first].task
            await _settle()
            assert queue.started == [1, 2] and not runs._active[second].queued
            queue.gates[2].set()
            await runs._active[second].task
            return first, second

        first, second = _run(scenario())
        assert queue.finished[first]["status"] == queue.finished[second]["status"] == "done"
        assert runs._active == {} and runs._waiting == []

    def test_a_queued_search_can_be_cancelled_and_never_runs(self, queue):
        queue.gates.update({1: asyncio.Event(), 2: asyncio.Event(), 3: asyncio.Event()})

        async def scenario():
            first, second, third = await _start(1), await _start(2), await _start(3)
            await _settle()
            assert render(runs.current_stage(third), "ru") == "В очереди: впереди поисков — 2"
            task = runs._active[second].task
            assert runs.cancel_run(second, 2)
            await task
            assert render(runs.current_stage(third), "en") == "Queued: searches ahead — 1"  # moved up
            queue.gates[1].set()
            await runs._active[first].task
            await _settle()
            queue.gates[3].set()
            await runs._active[third].task
            return second

        second = _run(scenario())
        assert queue.finished[second]["status"] == "cancelled"
        assert queue.started == [1, 3]  # user 2's search was never started

    def test_a_failing_search_frees_its_slot(self, queue, monkeypatch):
        async def boom(config):
            raise RuntimeError("source exploded")

        queue.gates[2] = asyncio.Event()
        queue.gates[2].set()

        async def scenario():
            monkeypatch.setattr(runs, "run_search", boom)
            first = await _start(1)
            await runs._active[first].task
            monkeypatch.setattr(runs, "run_search", lambda config: _ok(config, queue))
            second = await _start(2)
            await runs._active[second].task
            return first, second

        first, second = _run(scenario())
        assert queue.finished[first]["status"] == "failed" and queue.finished[second]["status"] == "done"

    def test_the_slot_count_is_configurable(self, queue, monkeypatch):
        monkeypatch.setattr(runs.settings, "max_concurrent_searches", 2)
        queue.gates.update({1: asyncio.Event(), 2: asyncio.Event(), 3: asyncio.Event()})

        async def scenario():
            ids = [await _start(uid) for uid in (1, 2, 3)]
            await _settle()
            running_now = list(queue.started)
            for uid in (1, 2, 3):
                queue.gates[uid].set()
            await asyncio.gather(*(runs._active[i].task for i in ids))
            return running_now

        assert _run(scenario()) == [1, 2]  # the third waited

    def test_one_user_still_cannot_have_two_searches_even_while_queued(self, queue):
        queue.gates.update({1: asyncio.Event(), 2: asyncio.Event()})

        async def scenario():
            await _start(1)
            await _start(2)
            await _settle()
            with pytest.raises(runs.RunAlreadyActive):
                await _start(2)
            for gate in queue.gates.values():
                gate.set()
            await asyncio.gather(*(state.task for state in list(runs._active.values())))

        _run(scenario())


async def _ok(config, queue):
    queue.started.append(config.telegram_user_id)
    await queue.gates[config.telegram_user_id].wait()
    return [], [], "ok"


class TestAccessList:
    def test_the_admin_is_always_allowed_and_extra_ids_are_added(self, monkeypatch):
        monkeypatch.setattr(access.settings, "telegram_admin_id", 1)
        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "")
        assert access.allowed_user_ids() == {1}
        monkeypatch.setattr(access.settings, "telegram_allowed_ids", " 22, 333 ,,")
        assert access.allowed_user_ids() == {1, 22, 333}
        assert access.is_allowed(22) and not access.is_allowed(4) and not access.is_allowed(None)

    def test_a_typo_fails_loudly(self, monkeypatch):
        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "22,abc")
        with pytest.raises(ValueError):
            access.allowed_user_ids()

    def test_a_login_link_stops_working_when_the_user_is_removed(self, monkeypatch):
        monkeypatch.setattr(access.settings, "telegram_admin_id", 1)
        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "22")
        token = create_login_token(22)
        identity = asyncio.run(deps.resolve_identity(x_api_key=None, x_auth_token=token))
        assert (identity.trusted, identity.telegram_user_id) == (False, 22)

        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "")  # access withdrawn, the link is still valid
        with pytest.raises(HTTPException) as caught:
            asyncio.run(deps.resolve_identity(x_api_key=None, x_auth_token=token))
        assert caught.value.status_code == 401


ALICE, BOB, STRANGER = 111, 222, 333


@pytest.fixture
def api(db, monkeypatch):
    """The real routes over the real database, called through ASGI like a browser would."""
    from app.backend import routes

    monkeypatch.setattr(routes, "async_session", db)
    from app.backend import language

    monkeypatch.setattr(language, "async_session", db)
    monkeypatch.setattr(runs, "async_session", db)
    monkeypatch.setattr(access.settings, "telegram_allowed_ids", f"{ALICE},{BOB}")
    app = FastAPI()
    app.include_router(router, prefix="/api")

    class Api:
        factory = db

        @asynccontextmanager
        async def client(self, uid: int):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={"X-Auth-Token": create_login_token(uid)}) as client:
                yield client

        def seed(self, *objects):
            async def go():
                async with db() as session:
                    session.add_all(objects)
                    await session.commit()

            asyncio.run(go())

        def run(self, uid, call):
            async def go():
                async with self.client(uid) as client:
                    return await call(client)

            return asyncio.run(go())

    return Api()


def _alice_has_data(api):
    config = SearchConfig(telegram_user_id=ALICE, region="tbilisi", price_max=500, require_new_renovation=False, require_internet=False,
                          require_washing_machine=False, require_tv=False, require_balcony=False, exclude_year_lease=True,
                          exclude_long_term_lease=False, require_central_heating=False, commute_points=[])
    api.seed(config)
    run = SearchRun(telegram_user_id=ALICE, search_config_id=1, region="tbilisi", status="done")
    listing = Listing(telegram_user_id=ALICE, region="tbilisi", source="ss_ge", source_id="a1", url="https://x/1", price=400,
                      price_currency="USD", lat=41.7, lon=44.8, is_active=True, score=0.9, commute_details=[], raw_json={},
                      first_seen_at=datetime.utcnow(), last_seen_at=datetime.utcnow(), address_raw="addr")
    api.seed(run, listing)


class TestUsersAreIsolated:
    def test_each_user_sees_only_their_own_data(self, api):
        _alice_has_data(api)

        async def alice(client):
            return {
                "listings": (await client.get("/api/listings", params={"region": "tbilisi"})).json(),
                "searches": (await client.get("/api/searches", params={"region": "tbilisi"})).json(),
                "map": (await client.get("/api/map", params={"region": "tbilisi"})).json()["included_count"],
            }

        mine = api.run(ALICE, alice)
        assert len(mine["listings"]) == 1 and len(mine["searches"]) == 1 and mine["map"] == 1

        theirs = api.run(BOB, alice)
        assert theirs == {"listings": [], "searches": [], "map": 0}

    def test_a_user_cannot_pretend_to_be_someone_else_with_a_parameter(self, api):
        _alice_has_data(api)

        async def bob(client):
            return (await client.get("/api/listings", params={"region": "tbilisi", "telegram_user_id": ALICE})).json()

        assert api.run(BOB, bob) == []

    def test_other_peoples_searches_and_runs_cannot_be_read_cancelled_or_rerun(self, api):
        _alice_has_data(api)

        async def bob(client):
            return [
                (await client.get("/api/runs/1")).status_code,
                (await client.post("/api/runs/1/cancel")).status_code,
                (await client.post("/api/searches/1/rerun", json={})).status_code,
            ]

        assert api.run(BOB, bob) == [404, 404, 404]

        async def alice(client):
            return (await client.get("/api/runs/1")).status_code

        assert api.run(ALICE, alice) == 200

    def test_clearing_deletes_only_your_own_listings(self, api):
        _alice_has_data(api)
        api.seed(Listing(telegram_user_id=BOB, region="tbilisi", source="ss_ge", source_id="b1", url="u", price=1, price_currency="USD",
                         is_active=True, commute_details=[], raw_json={}, first_seen_at=datetime.utcnow(), last_seen_at=datetime.utcnow()))

        async def bob(client):
            return (await client.delete("/api/listings", params={"region": "tbilisi"})).status_code

        assert api.run(BOB, bob) == 200

        async def remaining():
            async with api.factory() as session:
                from sqlalchemy import select

                return [row.telegram_user_id for row in (await session.execute(select(Listing))).scalars()]

        assert asyncio.run(remaining()) == [ALICE]

    def test_a_person_without_access_gets_nothing_even_with_a_valid_signature(self, api):
        async def stranger(client):
            return (await client.get("/api/listings", params={"region": "tbilisi"})).status_code

        assert api.run(STRANGER, stranger) == 401


def test_two_running_searches_keep_their_own_progress(queue, monkeypatch):
    """Progress is reported through a per-task ContextVar: running side by side, each search must
    show its own stage, not the other's."""
    monkeypatch.setattr(runs.settings, "max_concurrent_searches", 2)
    queue.gates.update({1: asyncio.Event(), 2: asyncio.Event()})

    async def reporting_search(config):
        scan_context.report("msg.stage.source", position=config.telegram_user_id, total=2, name="x")
        await queue.gates[config.telegram_user_id].wait()
        return [], [], "ok"

    monkeypatch.setattr(runs, "run_search", reporting_search)

    async def scenario():
        ids = [await _start(1), await _start(2)]
        await _settle()
        snapshot = {uid: render(runs.current_stage(rid), "en") for uid, rid in zip((1, 2), ids, strict=True)}
        for gate in queue.gates.values():
            gate.set()
        await asyncio.gather(*(runs._active[i].task for i in ids))
        return snapshot

    assert _run(scenario()) == {1: "Source 1/2: x", 2: "Source 2/2: x"}
