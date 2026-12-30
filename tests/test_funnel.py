import json

import pytest

from app.i18n import Message
from app.services.funnel import build_funnel, render_funnel
from app.services.scan_context import Truncation


def _line(lang, *args, **kwargs):
    funnel = build_funnel(*args, **kwargs)
    return render_funnel(json.loads(json.dumps(funnel)), lang)  # through JSON, as it is stored


class TestFunnel:
    def test_nothing_scraped(self):
        assert _line("ru", 0, 0, {}) == "Источники не вернули ни одного объявления."
        assert _line("en", 0, 0, {}) == "The sources returned no listings."

    def test_lists_only_nonzero_reasons_in_pipeline_order(self):
        dropped = {"too_far": 31, "duplicate": 6, "no_coordinates": 0, "too_old": 2}
        assert _line("ru", 61, 5, dropped) == (
            "Найдено источниками: 61, новых после фильтров: 5. "
            "Отсеяно: старше срока давности — 2, дубли — 6, далеко от точек — 31."
        )
        assert _line("en", 61, 5, dropped) == (
            "Found by the sources: 61, new after the filters: 5. "
            "Dropped: older than the age limit — 2, duplicates — 6, too far from the points — 31."
        )

    def test_nothing_dropped(self):
        assert _line("ru", 5, 5, {}) == "Найдено источниками: 5, новых после фильтров: 5."

    def test_the_stored_form_is_plain_data(self):
        funnel = build_funnel(81, 9, {"too_far": 50, "bogus": 0}, [], rounds=2)
        assert funnel == {"scraped": 81, "kept": 9, "dropped": {"too_far": 50}, "cuts": [], "rounds": 2}
        json.dumps(funnel)


class TestFunnelLimits:
    CUTS = [
        Truncation("ss_ge", "rooms=1", Message("msg.cut.budget_new", {"found": 20, "limit": 20}), deeper=True),
        Truncation("telegram", "", Message("msg.cut.messages_scanned", {"scanned": 1500}), deeper=False),
    ]

    def test_lists_what_a_limit_cut_short_and_the_number_of_rounds_in_russian(self):
        line = _line("ru", 81, 9, {"too_far": 50}, self.CUTS, rounds=2)
        assert "Лимит оборвал скан, могли остаться ещё объявления — " in line
        assert "ss_ge (rooms=1): набрано 20 новых (лимит 20)" in line
        assert "telegram: просмотрено 1500 сообщений" in line
        assert line.endswith("Раундов поиска: 2.")

    def test_and_in_english(self):
        line = _line("en", 81, 9, {"too_far": 50}, self.CUTS, rounds=2)
        assert "A limit cut the scan short, more listings may remain — " in line
        assert "ss_ge (rooms=1): collected 20 new (limit 20)" in line
        assert "telegram: viewed 1500 messages (limit)" in line and line.endswith("Search rounds: 2.")

    @pytest.mark.parametrize("lang", ["ru", "en"])
    def test_single_round_without_limits_adds_nothing(self, lang):
        line = _line(lang, 5, 5, {}, [], rounds=1)
        assert "Раундов" not in line and "rounds" not in line and "Лимит" not in line and "limit" not in line
