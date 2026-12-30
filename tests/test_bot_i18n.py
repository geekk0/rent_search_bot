"""The bot speaks the language of whoever it is talking to."""

import asyncio
import types

import httpx
import pytest

from app import i18n
from app.bot import language as bot_language
from app.bot.handlers import history, language as language_handlers, results, search
from app.bot.labels import amenity_label, travel_mode_label


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(bot_language, "_cache", {})
    yield
    i18n.current_language.set(None)


def _user(uid=1, language_code="ru"):
    return types.SimpleNamespace(id=uid, language_code=language_code)


def _through_middleware(monkeypatch, user, chosen):
    """Which language a handler sees for `user` when the backend says they chose `chosen`."""
    from app import access

    monkeypatch.setattr(access.settings, "telegram_admin_id", 1)
    calls = {"backend": 0}

    async def get_me(uid):
        calls["backend"] += 1
        if isinstance(chosen, Exception):
            raise chosen
        return {"language": chosen}

    monkeypatch.setattr(bot_language, "get_me", get_me)
    seen = []

    async def handler(event, data):
        seen.append(i18n.current_language.get())

    asyncio.run(bot_language.LanguageMiddleware()(handler, object(), {"event_from_user": user}))
    return seen[0], calls["backend"]


class TestLanguageMiddleware:
    def test_a_chosen_language_wins_over_the_telegram_app_language(self, monkeypatch):
        assert _through_middleware(monkeypatch, _user(language_code="ru"), "en")[0] == "en"

    def test_without_a_choice_the_telegram_language_is_used(self, monkeypatch):
        assert _through_middleware(monkeypatch, _user(language_code="ru"), None)[0] == "ru"
        assert _through_middleware(monkeypatch, _user(language_code="en"), None)[0] == "en"

    def test_an_unsupported_telegram_language_gets_the_default(self, monkeypatch):
        assert _through_middleware(monkeypatch, _user(language_code="de"), None)[0] == i18n.default_language()

    def test_a_backend_outage_does_not_stop_the_bot(self, monkeypatch):
        language, _ = _through_middleware(monkeypatch, _user(language_code="ru"), httpx.ConnectError("down"))
        assert language == "ru"

    def test_the_backend_is_asked_once_per_minute_not_per_message(self, monkeypatch):
        _, first = _through_middleware(monkeypatch, _user(), "ru")
        _, second = _through_middleware(monkeypatch, _user(), "ru")
        assert (first, second) == (1, 0)  # the cache served the second message

    def test_strangers_cost_no_backend_call(self, monkeypatch):
        _, backend_calls = _through_middleware(monkeypatch, _user(uid=999), "en")
        assert backend_calls == 0

    def test_the_language_does_not_leak_into_the_next_update(self, monkeypatch):
        _through_middleware(monkeypatch, _user(), "ru")
        assert i18n.current_language.get() is None


class _Callback:
    def __init__(self, data, uid=1):
        self.data, self.from_user = data, types.SimpleNamespace(id=uid)
        self.message = types.SimpleNamespace(edited=[])

        async def edit_text(text, reply_markup=None):
            self.message.edited.append(text)

        self.message.edit_text = edit_text
        self.answered = []

    async def answer(self, text=None, show_alert=False):
        self.answered.append(text)


class TestLanguageCommand:
    @pytest.fixture(autouse=True)
    def admin(self, monkeypatch):
        from app import access

        monkeypatch.setattr(access.settings, "telegram_admin_id", 1)

    def test_it_offers_every_available_language_by_its_own_name(self):
        sent = {}

        class Message:
            from_user = types.SimpleNamespace(id=1)

            async def answer(self, text, reply_markup=None):
                sent["text"], sent["buttons"] = text, [b.text for row in reply_markup.inline_keyboard for b in row]

        asyncio.run(language_handlers.cmd_language(Message()))
        assert "Русский" in sent["buttons"] and "English" in sent["buttons"]

    def test_choosing_saves_it_and_confirms_in_the_new_language(self, monkeypatch):
        saved = []

        async def set_language(uid, code):
            saved.append((uid, code))

        monkeypatch.setattr(language_handlers, "set_language", set_language)
        callback = _Callback("lang_set:ru")
        asyncio.run(language_handlers.process_language(callback))
        assert saved == [(1, "ru")] and callback.message.edited == ["Язык: Русский"]
        assert bot_language._cache[1][0] == "ru"

    def test_an_unknown_language_is_ignored(self, monkeypatch):
        async def set_language(uid, code):
            raise AssertionError("must not be saved")

        monkeypatch.setattr(language_handlers, "set_language", set_language)
        callback = _Callback("lang_set:xx")
        asyncio.run(language_handlers.process_language(callback))
        assert callback.message.edited == []

    def test_strangers_are_ignored(self, monkeypatch):
        callback = _Callback("lang_set:ru", uid=999)
        asyncio.run(language_handlers.process_language(callback))
        assert callback.message.edited == [] and callback.answered == []


def _in(code, call):
    token = i18n.current_language.set(code)
    try:
        return call()
    finally:
        i18n.current_language.reset(token)


class TestWizardTexts:
    def test_buttons_and_labels_follow_the_language(self):
        assert _in("ru", lambda: travel_mode_label("foot-walking")) == "Пешком"
        assert _in("en", lambda: travel_mode_label("foot-walking")) == "On foot"
        assert _in("ru", lambda: amenity_label("washing_machine", inline=True)) == "стиральная машина"
        assert _in("en", lambda: amenity_label("washing_machine", inline=True)) == "washing machine"
        assert _in("en", lambda: travel_mode_label("some-new-profile")) == "some-new-profile"  # unknown: shown as it is

    def test_the_commute_menu_in_both_languages(self):
        points = [{"address": "Rustaveli <1>", "travel_mode": "cycling-regular", "max_minutes": 15}]
        ru = _in("ru", lambda: search._commute_points_menu_text(points))
        en = _in("en", lambda: search._commute_points_menu_text(points))
        assert "до 15 мин (на велосипеде)" in ru and "up to 15 min (by bike)" in en
        assert "&lt;1&gt;" in ru and "&lt;1&gt;" in en  # addresses are escaped for Telegram's HTML

    def test_the_wizard_keyboards_use_the_language(self):
        def texts(markup):
            return [button.text for row in markup.inline_keyboard for button in row]

        assert "❌ Отмена" in _in("ru", lambda: texts(search._region_keyboard()))
        assert "❌ Cancel" in _in("en", lambda: texts(search._region_keyboard()))
        assert "✅ Internet" in _in("en", lambda: texts(search._amenities_keyboard(["internet"], "tbilisi")))
        assert "✅ Интернет" in _in("ru", lambda: texts(search._amenities_keyboard(["internet"], "tbilisi")))


class TestPlurals:
    def test_days_ago_in_russian(self):
        from datetime import datetime, timedelta

        def ago(days):
            iso = (datetime.utcnow() - timedelta(days=days, hours=1)).isoformat()
            return _in("ru", lambda: results._posted_ago(iso))

        assert ago(1) == "опубликовано 1 день назад" and ago(3) == "опубликовано 3 дня назад"
        assert ago(5) == "опубликовано 5 дней назад" and ago(21) == "опубликовано 21 день назад"

    def test_days_ago_in_english(self):
        from datetime import datetime, timedelta

        iso = lambda days: (datetime.utcnow() - timedelta(days=days, hours=1)).isoformat()  # noqa: E731
        assert _in("en", lambda: results._posted_ago(iso(1))) == "posted 1 day ago"
        assert _in("en", lambda: results._posted_ago(iso(2))) == "posted 2 days ago"


class TestHistorySummary:
    CONFIG = {
        "region": "tbilisi", "created_at": "2026-10-15T10:00:00", "price_max": 800, "rooms": [1, 2], "district": ["Ваке"],
        "require_new_renovation": True, "require_internet": False, "require_washing_machine": False, "require_tv": False,
        "require_balcony": False, "require_central_heating": True, "exclude_year_lease": True, "exclude_long_term_lease": False,
        "commute_points": [{"address": "Delisi", "travel_mode": "foot-walking", "max_minutes": 10}], "max_listing_age_days": 21,
    }

    def test_russian(self):
        text = _in("ru", lambda: history._summarize(self.CONFIG))
        assert "Удобства: новый ремонт, центральное отопление" in text and "Объявления не старше: 21 день" in text
        assert "Время в пути: до 10 мин от Delisi (пешком)" in text and "Искл. аренду на год: да" in text

    def test_english(self):
        text = _in("en", lambda: history._summarize(self.CONFIG))
        assert "Amenities: new renovation, central heating" in text and "Listings not older than: 21 days" in text
        assert "Travel time: up to 10 min from Delisi (on foot)" in text and "Exclude year-long leases: yes" in text
        assert "Exclude long leases (>6 mo): no preference" in text

    def test_the_summary_is_safe_for_telegram_html(self):
        config = {**self.CONFIG, "district": ["<b>"], "commute_points": [{"address": "a<b", "travel_mode": "driving-car", "max_minutes": 5}]}
        text = _in("en", lambda: history._summarize(config))
        assert "<b>" not in text and "a<b" not in text
