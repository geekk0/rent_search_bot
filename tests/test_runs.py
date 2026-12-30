import asyncio

import pytest

from app.i18n import Message, render
from app.services import runs, scan_context


class _Config:
    def __init__(self, telegram_user_id: int = 1, config_id: int = 10) -> None:
        self.telegram_user_id = telegram_user_id
        self.id = config_id
        self.region = "tbilisi"


@pytest.fixture
def harness(monkeypatch):
    """Replaces the DB writes and the pipeline so the run lifecycle can be tested without
    Postgres or live scraping."""
    finished: dict[int, dict] = {}
    ids = iter(range(1, 100))

    async def fake_create_row(config):
        return next(ids)

    async def fake_finish(run_id, **fields):
        finished[run_id] = fields

    monkeypatch.setattr(runs, "_create_run_row", fake_create_row)
    monkeypatch.setattr(runs, "_finish", fake_finish)
    runs._active.clear()
    return finished


def _create_config(uid: int = 1):
    async def create():
        return _Config(uid)

    return create


class TestRunLifecycle:
    def test_success_records_outcome_and_frees_the_user(self, harness, monkeypatch):
        funnel = {"scraped": 5, "kept": 2, "dropped": {}, "cuts": [], "rounds": 1}

        async def fake_run_search(config):
            return ["a", "b"], [Message("msg.warning.source_failed", {"source": "ss_ge"}), "legacy text"], funnel

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await runs._active[run_id].task
            return run_id

        run_id = asyncio.run(scenario())
        assert harness[run_id] == {
            "status": "done",
            "new_listings_count": 2,
            # warnings are stored as data (a message's key and parameters), not as text in one language
            "source_warnings": [{"key": "msg.warning.source_failed", "params": {"source": "ss_ge"}}, "legacy text"],
            "funnel": {"scraped": 5, "kept": 2, "dropped": {}, "cuts": [], "rounds": 1},
        }
        assert runs.active_run_id(1) is None

    def test_failure_is_recorded_with_the_error(self, harness, monkeypatch):
        async def fake_run_search(config):
            raise ValueError("boom")

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await runs._active[run_id].task
            return run_id

        run_id = asyncio.run(scenario())
        assert harness[run_id] == {"status": "failed", "error": "ValueError: boom"}

    def test_second_start_for_the_same_user_is_refused_until_the_first_ends(self, harness, monkeypatch):
        async def scenario():
            gate = asyncio.Event()

            async def fake_run_search(config):
                await gate.wait()
                return [], [], ""

            monkeypatch.setattr(runs, "run_search", fake_run_search)

            first = await runs.start_run(1, _create_config())
            with pytest.raises(runs.RunAlreadyActive) as conflict:
                await runs.start_run(1, _create_config())
            other_user = await runs.start_run(2, _create_config(2))  # users are independent
            gate.set()
            await asyncio.gather(runs._active[first].task, runs._active[other_user].task)
            third = await runs.start_run(1, _create_config())  # free again
            await runs._active[third].task
            return first, conflict.value.run_id

        first, conflicting_id = asyncio.run(scenario())
        assert conflicting_id == first


class TestCancel:
    def test_user_cancel_is_recorded_as_cancelled(self, harness, monkeypatch):
        async def fake_run_search(config):
            await asyncio.sleep(3600)

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await asyncio.sleep(0)  # let the task start
            task = runs._active[run_id].task
            assert runs.cancel_run(run_id, 1) is True
            await task
            return run_id

        run_id = asyncio.run(scenario())
        assert harness[run_id] == {"status": "cancelled"}
        assert runs.active_run_id(1) is None

    def test_other_users_cannot_cancel(self, harness, monkeypatch):
        async def fake_run_search(config):
            await asyncio.sleep(3600)

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await asyncio.sleep(0)
            task = runs._active[run_id].task
            assert runs.cancel_run(run_id, 999) is False
            assert runs.cancel_run(12345, 1) is False  # unknown run
            runs.cancel_run(run_id, 1)
            await task

        asyncio.run(scenario())

    def test_server_shutdown_cancellation_is_a_failure_not_a_user_cancel(self, harness, monkeypatch):
        async def fake_run_search(config):
            await asyncio.sleep(3600)

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await asyncio.sleep(0)
            task = runs._active[run_id].task
            task.cancel()  # what uvicorn's shutdown does - no cancel_requested flag
            await task
            return run_id

        run_id = asyncio.run(scenario())
        assert harness[run_id]["status"] == "failed"


class TestProgress:
    def test_stage_reported_by_deep_code_is_visible_while_running(self, harness, monkeypatch):
        async def fake_run_search(config):
            scan_context.report("msg.stage.ssge_page", scan="rooms=2", page=3, found=14, known=0)
            await asyncio.sleep(3600)

        monkeypatch.setattr(runs, "run_search", fake_run_search)

        async def scenario():
            run_id = await runs.start_run(1, _create_config())
            await asyncio.sleep(0)
            stage = runs.current_stage(run_id)
            runs.cancel_run(run_id, 1)
            await runs._active[run_id].task
            return stage

        stage = asyncio.run(scenario())
        assert render(stage, "ru") == "ss.ge (rooms=2): страница 3, найдено 14, повторов 0"
        assert render(stage, "en") == "ss.ge (rooms=2): page 3, found 14, repeats 0"

    def test_report_is_a_no_op_without_a_context(self):
        scan_context.reset()
        scan_context.report("msg.stage.saving")  # must not raise
