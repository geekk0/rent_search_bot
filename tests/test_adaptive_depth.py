import asyncio
import time
import types

import pytest

from app.i18n import Message, render
from app.scrapers import ss_ge
from app.services.funnel import render_funnel
from app.services import pipeline, scan_context
from app.services.scan_context import note_message_scan, note_truncation
from tests.test_scan_loops import (
    _FakeSsGeSession, _cian_search, _item, _offer, _scan,
)


class TestScanTruncationNotes:
    def test_budget_reached_is_a_deeper_truncation(self, detail_fetches):
        context = scan_context.start()
        _scan(_FakeSsGeSession({None: [[_item(1), _item(2), _item(3)]]}), max_results=2)
        assert [(t.source, t.scan, t.deeper) for t in context.truncations] == [("ss_ge", "rooms=1", True)]
        assert "лимит 2" in render(context.truncations[0].detail, "ru")

    def test_page_limit_is_reported_but_cannot_be_deepened(self, detail_fetches, monkeypatch):
        monkeypatch.setattr(ss_ge, "MAX_PAGES_SCANNED", 2)
        context = scan_context.start()
        pages = [[_item(1)], [_item(2)], [_item(3)]]
        _scan(_FakeSsGeSession({None: pages}), max_results=10)
        assert [(t.deeper, "2 страниц" in render(t.detail, "ru")) for t in context.truncations] == [(False, True)]

    def test_a_scan_that_runs_out_of_listings_is_not_truncated(self, detail_fetches):
        context = scan_context.start()
        _scan(_FakeSsGeSession({None: [[_item(1), _item(2)]]}), max_results=10)
        assert context.truncations == []

    def test_second_round_skips_what_the_first_round_handled(self, detail_fetches):
        scan_context.start()
        first = _FakeSsGeSession({None: [[_item(1), _item(2)], [_item(3), _item(4)]]})
        seen = scan_context.seen_ids("ss_ge")
        _scan(first, max_results=2, seen=seen)  # round 1 keeps listings 1 and 2
        detail_fetches.clear()

        second = _scan(_FakeSsGeSession({None: [[_item(1), _item(2)], [_item(3), _item(4)]]}), max_results=2, seen=seen)
        assert [r.source_id for r in second] == ["3", "4"]  # went past what round 1 did, no repeats
        assert detail_fetches == []


class TestTelegramNotes:
    def _notes(self, **kwargs):
        context = scan_context.start()
        note_message_scan("telegram", limit=1500, **kwargs)
        return context.truncations

    def test_message_limit_hit_before_the_age_cutoff(self):
        (note,) = self._notes(scanned=1500, reached_age_cutoff=False, found=21, max_results=40)
        assert not note.deeper and "1500 сообщений" in render(note.detail, "ru")

    def test_age_cutoff_reached_means_complete(self):
        assert self._notes(scanned=1500, reached_age_cutoff=True, found=21, max_results=40) == []

    def test_history_shorter_than_the_limit_means_complete(self):
        assert self._notes(scanned=300, reached_age_cutoff=False, found=21, max_results=40) == []

    def test_results_cap_is_reported(self):
        (note,) = self._notes(scanned=200, reached_age_cutoff=False, found=40, max_results=40)
        assert "лимит 40" in render(note.detail, "ru")


def ru(funnel) -> str:
    return render_funnel(funnel, "ru")


class _Scraper:
    def __init__(self, name: str) -> None:
        self.source_name = name


@pytest.fixture
def rounds(monkeypatch):
    """Drives run_search() with scripted scrapes/processing so only the round logic is under test."""
    calls = {"scanned": [], "scripts": []}

    async def fake_known(config):
        return {}

    async def fake_scrape(scrapers, config, max_results):
        calls["scanned"].append([s.source_name for s in scrapers])
        script = calls["scripts"].pop(0)
        for source, deeper in script["truncations"]:
            note_truncation(source, "", Message("msg.cut.budget_new", {"found": 5, "limit": 5}), deeper=deeper)
        return ["raw"] * script["raw"], script.get("warnings", [])

    async def fake_process(config, raw):
        script_new = calls["new_per_round"].pop(0)
        return [object()] * script_new, {"too_far": len(raw) - script_new}

    monkeypatch.setattr(pipeline, "get_resource_set", lambda region: [_Scraper("ss_ge"), _Scraper("telegram")])
    async def no_limits(points):
        return None

    monkeypatch.setattr(pipeline, "install_commute_limits", no_limits)

    async def no_enrich(scrapers, listings):
        return None

    monkeypatch.setattr(pipeline, "_enrich", no_enrich)
    monkeypatch.setattr(pipeline, "_apply_fallback_coordinates", no_enrich)
    monkeypatch.setattr(pipeline, "_load_known", fake_known)
    monkeypatch.setattr(pipeline, "_scrape", fake_scrape)
    monkeypatch.setattr(pipeline, "_process", fake_process)
    monkeypatch.setattr(pipeline.settings, "target_results", 10)
    monkeypatch.setattr(pipeline.settings, "max_search_rounds", 3)
    monkeypatch.setattr(pipeline.settings, "max_search_seconds", 900)
    scan_context.reset()
    return calls


def _run(calls, scripts, new_per_round):
    calls["scripts"], calls["new_per_round"] = list(scripts), list(new_per_round)
    config = types.SimpleNamespace(
        region="tbilisi", commute_points=[{"address": "x", "travel_mode": "foot-walking", "max_minutes": 10}]
    )
    return asyncio.run(pipeline.run_search(config))


class TestAdaptiveRounds:
    def test_goes_deeper_only_for_the_capped_source_until_enough_results(self, rounds):
        new, warnings, funnel = _run(
            rounds,
            scripts=[
                {"raw": 30, "truncations": [("ss_ge", True), ("telegram", False)]},
                {"raw": 20, "truncations": []},
            ],
            new_per_round=[4, 8],
        )
        assert len(new) == 12
        assert rounds["scanned"] == [["ss_ge", "telegram"], ["ss_ge"]]  # telegram cannot go deeper
        assert "Раундов поиска: 2." in ru(funnel)
        # round 2 scanned ss_ge to the end, so only telegram's earlier cut is still reported
        assert "telegram" in ru(funnel) and "ss_ge" not in ru(funnel).split("Лимит оборвал скан")[1]

    def test_stops_immediately_when_the_target_is_met(self, rounds):
        new, _, funnel = _run(rounds, [{"raw": 30, "truncations": [("ss_ge", True)]}], [12])
        assert len(new) == 12 and rounds["scanned"] == [["ss_ge", "telegram"]]
        assert "Раундов" not in ru(funnel)

    def test_stops_when_nothing_was_cut_short(self, rounds):
        _run(rounds, [{"raw": 5, "truncations": []}], [2])
        assert len(rounds["scanned"]) == 1

    def test_never_exceeds_the_round_limit(self, rounds):
        scripts = [{"raw": 10, "truncations": [("ss_ge", True)]}] * 5
        _, _, funnel = _run(rounds, scripts, [1] * 5)
        assert len(rounds["scanned"]) == 3 and "Раундов поиска: 3." in ru(funnel)

    def test_no_new_round_after_the_time_budget(self, rounds, monkeypatch):
        monkeypatch.setattr(pipeline.settings, "max_search_seconds", 0)
        _run(rounds, [{"raw": 10, "truncations": [("ss_ge", True)]}] * 3, [1] * 3)
        assert len(rounds["scanned"]) == 1

    def test_warnings_and_totals_accumulate_across_rounds(self, rounds):
        _, warnings, funnel = _run(
            rounds,
            [
                {"raw": 30, "truncations": [("ss_ge", True)], "warnings": [Message("msg.warning.source_failed", {"source": "telegram"})]},
                {"raw": 20, "truncations": []},
            ],
            [4, 3],
        )
        assert [render(w, "ru") for w in warnings] == ["⚠️ telegram: не удалось получить данные (ошибка источника)"]
        assert "Найдено источниками: 50, новых после фильтров: 7." in ru(funnel)


class TestRoundFailures:
    def test_a_failing_later_round_keeps_the_earlier_results(self, rounds, monkeypatch):
        original = pipeline._process
        state = {"calls": 0}

        async def flaky_process(config, raw):
            state["calls"] += 1
            if state["calls"] == 2:
                raise RuntimeError("db hiccup")
            return await original(config, raw)

        monkeypatch.setattr(pipeline, "_process", flaky_process)
        new, warnings, funnel = _run(
            rounds,
            [{"raw": 30, "truncations": [("ss_ge", True)]}, {"raw": 20, "truncations": []}],
            [4, 3],
        )
        assert len(new) == 4  # round 1's listings are reported, not lost
        assert any("Раунд 2" in render(w, "ru") and "RuntimeError" in render(w, "ru") for w in warnings)

    def test_a_failing_first_round_still_fails_the_search(self, rounds, monkeypatch):
        async def boom(config, raw):
            raise RuntimeError("db down")

        monkeypatch.setattr(pipeline, "_process", boom)
        with pytest.raises(RuntimeError, match="db down"):
            _run(rounds, [{"raw": 5, "truncations": []}], [1])


class TestTimeBudget:
    def test_ss_ge_stops_between_pages_when_the_deadline_has_passed(self, detail_fetches):
        context = scan_context.start()
        context.deadline = time.monotonic() - 1
        session = _FakeSsGeSession({None: [[_item(1)], [_item(2)]]})
        assert _scan(session) == []
        assert session.requests == []  # not even the first page
        assert [(t.deeper, render(t.detail, "ru")) for t in context.truncations] == [(False, "достигнут лимит времени поиска")]

    def test_a_deadline_in_the_future_does_not_interfere(self, detail_fetches):
        context = scan_context.start()
        context.deadline = time.monotonic() + 600
        assert [r.source_id for r in _scan(_FakeSsGeSession({None: [[_item(1)]]}))] == ["1"]
        assert context.truncations == []

    def test_cian_stops_when_the_deadline_has_passed(self, monkeypatch):
        context = scan_context.start()
        context.deadline = time.monotonic() - 1
        results, fake = _cian_search(monkeypatch, [[_offer(1)]])
        assert results == [] and fake.requests == []
        assert render(context.truncations[0].detail, "ru") == "достигнут лимит времени поиска"

    def test_pipeline_sets_one_budget_for_the_whole_search(self, rounds, monkeypatch):
        monkeypatch.setattr(pipeline.settings, "max_search_seconds", 600)
        context = scan_context.start()  # created up front: asyncio.run copies the context it starts from
        _run(rounds, [{"raw": 5, "truncations": []}], [1])
        assert 590 < context.deadline - time.monotonic() <= 600

    def test_no_new_round_when_too_little_time_is_left(self, rounds, monkeypatch):
        monkeypatch.setattr(pipeline.settings, "max_search_seconds", pipeline._MIN_SECONDS_FOR_ANOTHER_ROUND - 5)
        _run(rounds, [{"raw": 10, "truncations": [("ss_ge", True)]}] * 3, [1] * 3)
        assert len(rounds["scanned"]) == 1
