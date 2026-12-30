import asyncio

import httpx
import pytest

from app import i18n
from app.bot.handlers import search


class _Progress:
    def __init__(self) -> None:
        self.edits: list[str] = []

    async def edit_text(self, text, reply_markup=None):
        self.edits.append(text)


class _Message:
    def __init__(self) -> None:
        self.answers: list[str] = []
        self.progress = _Progress()

    async def answer(self, text, reply_markup=None):
        self.answers.append(text)
        return self.progress if len(self.answers) == 1 else _Progress()


@pytest.fixture(autouse=True)
def russian():
    """These tests assert on the Russian wording; tests of the other languages live in test_bot_i18n.py."""
    token = i18n.current_language.set("ru")
    yield
    i18n.current_language.reset(token)


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(search.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(search, "_PROGRESS_EDIT_INTERVAL_SECONDS", 0)


def _script_get_run(monkeypatch, responses):
    calls = iter(responses)

    async def fake_get_run(run_id, telegram_user_id):
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(search, "get_run", fake_get_run)


async def _start(run):
    return run


def _run(message, run=None, uid=1):
    asyncio.run(search.run_search_and_notify(_start(run or {"id": 7}), message, uid))


class TestRunSearchAndNotify:
    def test_progress_is_edited_then_the_result_is_reported(self, monkeypatch):
        _script_get_run(monkeypatch, [
            {"status": "running", "stage": "ss.ge (rooms=1): страница 2, найдено 5"},
            {"status": "running", "stage": "Время в пути до «<метро>»"},
            {"status": "done", "new_listings_count": 3, "source_warnings": ["⚠️ ss_ge: <неполные>"],
             "funnel_summary": "Найдено 10, новых 3."},
        ])
        message = _Message()
        _run(message)

        assert "страница 2" in message.progress.edits[0]
        assert "&lt;метро&gt;" in message.progress.edits[1]  # stage text is HTML-escaped
        assert message.progress.edits[-1] == "🔍 Поиск завершён."
        final = message.answers[-1]
        assert "новых объявлений: 3" in final and "📊 Найдено 10, новых 3." in final
        assert "&lt;неполные&gt;" in final

    def test_already_running_search_is_attached_to(self, monkeypatch):
        _script_get_run(monkeypatch, [{"status": "done", "new_listings_count": 0, "source_warnings": [],
                                       "funnel_summary": None}])
        message = _Message()
        _run(message, {"id": 7, "already_running": True})
        assert "уже идёт" in message.answers[0]
        assert "Новых объявлений не нашлось" in message.answers[-1]

    def test_cancelled(self, monkeypatch):
        _script_get_run(monkeypatch, [{"status": "cancelled"}])
        message = _Message()
        _run(message)
        assert message.progress.edits[-1] == "🔍 Поиск отменён."
        assert len(message.answers) == 1  # no result message

    def test_failed_reports_the_escaped_error(self, monkeypatch):
        _script_get_run(monkeypatch, [{"status": "failed", "error": "ValueError: <boom>"}])
        message = _Message()
        _run(message)
        assert message.progress.edits[-1] == "🔍 Поиск не удался."
        assert "ValueError: &lt;boom&gt;" in message.answers[-1]

    def test_a_few_failed_polls_are_tolerated(self, monkeypatch):
        flaky = httpx.ConnectError("backend restarting")
        _script_get_run(monkeypatch, [flaky, flaky, {"status": "done", "new_listings_count": 1,
                                                      "source_warnings": [], "funnel_summary": None}])
        message = _Message()
        _run(message)
        assert "новых объявлений: 1" in message.answers[-1]

    def test_giving_up_after_too_many_failed_polls(self, monkeypatch):
        _script_get_run(monkeypatch, [httpx.ConnectError("down")] * search._MAX_CONSECUTIVE_POLL_FAILURES)
        message = _Message()
        _run(message)
        assert "Потерял связь" in message.progress.edits[-1]

    def test_start_failure_is_reported(self):
        async def failing_start():
            raise httpx.ConnectError("backend down")

        message = _Message()
        asyncio.run(search.run_search_and_notify(failing_start(), message, 1))
        assert message.answers == ["Что-то сломалось при поиске - смотрите логи бота."]
