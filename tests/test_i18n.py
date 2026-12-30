"""The translation machinery, and a guard that keeps every language file consistent so a new
language cannot quietly break messages."""

import ast
import asyncio
import json
import re
import string
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app import i18n
from app.backend import language
from app.backend.auth import create_login_token
from app.backend.routes import router
from app.i18n import LOCALES_DIR, Message, encode, plural_categories, render, t

# Languages that must be complete (every key of the reference language translated). A language being
# added may stay partial - missing keys fall back to English - but must never be inconsistent.
COMPLETE = {"en", "ru"}
REFERENCE = "en"


def _locales() -> dict[str, dict]:
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(LOCALES_DIR.glob("*.json"))}


def _placeholders(entry) -> set[str]:
    texts = entry.values() if isinstance(entry, dict) else [entry]
    return {name for text in texts for _, name, _, _ in string.Formatter().parse(text) if name}


def _messages(catalog: dict) -> dict:
    return {key: value for key, value in catalog.items() if key != "_meta"}


class TestRendering:
    def test_placeholders_and_plurals(self):
        assert t("i18n.test.hello", "ru", name="Олег") == "Привет, Олег!"
        assert [t("i18n.test.listings", "ru", count=n) for n in (1, 2, 5, 11, 21, 22, 25)] == [
            "1 объявление", "2 объявления", "5 объявлений", "11 объявлений", "21 объявление", "22 объявления", "25 объявлений",
        ]
        assert [t("i18n.test.listings", "en", count=n) for n in (0, 1, 2)] == ["0 listings", "1 listing", "2 listings"]

    def test_the_language_of_the_current_request_is_the_default(self):
        token = i18n.current_language.set("ru")
        try:
            assert t("i18n.test.hello", name="x") == "Привет, x!"
        finally:
            i18n.current_language.reset(token)

    def test_gaps_fall_back_instead_of_failing(self):
        assert t("i18n.test.hello", "de", name="x") == "Hello, x!"  # no German: English
        assert t("i18n.test.hello", "ru-RU", name="x") == "Привет, x!"  # regional tag: its base language
        assert t("no.such.key", "ru") == "no.such.key"

    def test_a_missing_parameter_does_not_crash(self):
        assert t("i18n.test.hello", "en") == "Hello, {name}!"
        assert t("i18n.test.listings", "en") == "i18n.test.listings"  # plural without a count

    def test_a_message_inside_a_message_is_rendered_in_the_same_language(self):
        inner = Message("i18n.test.hello", {"name": "W"})
        outer = Message("i18n.test.nested", {"inner": inner, "parts": [inner, Message("i18n.test.hello", {"name": "V"})]})
        assert render(outer, "ru") == "[Привет, W!] [Привет, W!; Привет, V!]"
        stored = json.loads(json.dumps(outer.to_dict()))  # as it goes through the database
        assert render(stored, "en") == "[Hello, W!] [Hello, W!; Hello, V!]"
        assert render(encode(outer), "en") == "[Hello, W!] [Hello, W!; Hello, V!]"

    def test_structured_messages_render_in_the_readers_language(self):
        message = Message("i18n.test.hello", {"name": "W"})
        assert render(message, "ru") == "Привет, W!" and render(message.to_dict(), "en") == "Hello, W!"
        assert render("text stored before messages were structured", "ru") == "text stored before messages were structured"
        assert render(None) is None


class TestLanguagePicking:
    def test_best_supported_match(self):
        assert i18n.pick_language("ru-RU", "en") == "ru"
        assert i18n.pick_language("de", "en_US") == "en"
        assert i18n.pick_language(None, "") == i18n.default_language()

    def test_nothing_supported_gives_the_default(self):
        assert i18n.pick_language("de", "fr") == i18n.default_language()

    def test_accept_language_is_ordered_by_quality(self):
        assert i18n.parse_accept_language("de;q=0.5, ru-RU,en;q=0.9") == ["ru-RU", "en", "de"]
        assert i18n.parse_accept_language(None) == [] and i18n.parse_accept_language("*") == []

    def test_plural_categories_follow_the_language(self):
        assert plural_categories("en") == {"one", "other"}
        assert plural_categories("ru") == {"one", "few", "many", "other"}
        assert plural_categories("ar") == {"zero", "one", "two", "few", "many", "other"}
        assert plural_categories("xx") == {"other"}


class TestLocaleFiles:
    """What makes adding a language safe: any file in app/i18n/locales is checked against English."""

    def test_the_reference_language_exists(self):
        assert REFERENCE in _locales() and COMPLETE <= set(_locales())

    @pytest.mark.parametrize("code", sorted(_locales()))
    def test_every_language_is_named_and_consistent_with_english(self, code):
        locales, reference = _locales(), _messages(_locales()[REFERENCE])
        catalog = locales[code]
        assert catalog.get("_meta", {}).get("name"), f"{code}.json needs _meta.name (the language's own name)"
        for key, entry in _messages(catalog).items():
            assert key in reference, f"{code}.json has a key English does not: {key}"
            assert _placeholders(entry) == _placeholders(reference[key]), f"{code}: placeholders of {key} differ from English"
            if isinstance(reference[key], dict):
                assert isinstance(entry, dict), f"{code}: {key} must be a plural message like in English"
                assert set(entry) == plural_categories(code), f"{code}: {key} needs exactly the plural forms {sorted(plural_categories(code))}"
            else:
                assert isinstance(entry, str), f"{code}: {key} must be a string like in English"

    @pytest.mark.parametrize("code", sorted(COMPLETE))
    def test_complete_languages_translate_everything(self, code):
        reference = set(_messages(_locales()[REFERENCE]))
        missing = reference - set(_messages(_locales()[code]))
        assert not missing, f"{code}.json is missing: {sorted(missing)[:10]}"

    def test_a_language_added_later_is_picked_up(self, tmp_path, monkeypatch):
        monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
        (tmp_path / "en.json").write_text('{"_meta": {"name": "English"}, "a": "A"}')
        (tmp_path / "xx.json").write_text('{"_meta": {"name": "Xx"}, "a": "X-A"}')
        i18n.reload()
        try:
            assert i18n.language_codes() == ["en", "xx"] and t("a", "xx") == "X-A" and i18n.pick_language("xx") == "xx"
        finally:
            monkeypatch.undo()
            i18n.reload()


_KEY_RE = re.compile(r"^(bot|web|msg)\.[a-z0-9_]+(\.[a-z0-9_]+)+$")


def _strings_in(path: Path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def _keys_used_in_code() -> set[str]:
    """Every string in the code that looks like a message key (calls like t("bot.x.y"), but also keys
    kept in tables - see app/bot/labels.py)."""
    return {value for path in Path("app").rglob("*.py") for value in _strings_in(path) if _KEY_RE.match(value)}


def test_every_key_the_code_uses_exists_in_english():
    missing = _keys_used_in_code() - set(_messages(_locales()[REFERENCE]))
    assert not missing, f"keys used in code but missing from en.json: {sorted(missing)}"


def test_every_key_the_web_page_uses_exists_in_english():
    page = Path("app/frontend/index.html").read_text()
    used = set(re.findall(r"""["'](web\.[a-z0-9_.]+)["']""", page)) | set(re.findall(r"data-i18n(?:-html|-title)?=\"(web\.[a-z0-9_.]+)\"", page))
    assert used, "the page should use translated texts"
    missing = used - set(_messages(_locales()[REFERENCE]))
    assert not missing, f"keys used in index.html but missing from en.json: {sorted(missing)}"


def test_the_web_page_has_no_hard_coded_russian_text():
    """Visible text comes from the catalogs; a Cyrillic letter in the page is a string that was missed."""
    page = Path("app/frontend/index.html").read_text()
    leftovers = [line.strip() for line in page.splitlines() if re.search("[А-Яа-яЁё]", line) and not line.strip().startswith(("//", "/*", "*", "<!--"))]
    assert not leftovers, leftovers[:3]


def test_no_message_is_dead():
    """A key nobody uses is a translation somebody pays for in vain (and usually a typo elsewhere)."""
    frontend = Path("app/frontend/index.html").read_text()
    used = _keys_used_in_code() | {key for key in _messages(_locales()[REFERENCE]) if key in frontend}
    dead = {key for key in _messages(_locales()[REFERENCE]) if not key.startswith("i18n.test.")} - used
    assert not dead, f"messages that are never used: {sorted(dead)}"


def _sample_params(entry) -> dict:
    texts = entry.values() if isinstance(entry, dict) else [entry]
    names = {name for text in texts for _, name, _, _ in string.Formatter().parse(text) if name}
    return {name: (3 if name == "count" else "value") for name in names}


@pytest.mark.parametrize("code", sorted(_locales()))
def test_every_message_renders_without_leftovers(code):
    """Rendering with sample values leaves no placeholder behind and never falls back to the key."""
    reference = _messages(_locales()[REFERENCE])
    for key, entry in reference.items():
        if key not in _locales()[code] and code not in COMPLETE:
            continue  # a partial language falls back to English on purpose
        text = t(key, code, **_sample_params(entry))
        assert text != key and "{" not in text and "}" not in text, f"{code}: {key} renders as {text!r}"


@pytest.fixture
def api(db, monkeypatch):
    from app.backend import routes

    monkeypatch.setattr(routes, "async_session", db)
    monkeypatch.setattr(language, "async_session", db)
    app = FastAPI()
    app.include_router(router, prefix="/api")

    def call(method, path, uid=None, **kwargs):
        headers = kwargs.pop("headers", {})
        if uid:
            headers["X-Auth-Token"] = create_login_token(uid)

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                return await client.request(method, path, headers=headers, **kwargs)

        return asyncio.run(go())

    return call


class TestLanguageApi:
    @pytest.fixture(autouse=True)
    def allowed(self, monkeypatch):
        from app import access

        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "101,102")

    def test_languages_and_catalog_are_public(self, api):
        assert {entry["code"] for entry in api("GET", "/api/languages").json()} >= {"en", "ru"}
        catalog = api("GET", "/api/i18n/ru").json()
        assert catalog["language"] == "ru" and catalog["plural_rules"] == ["few", "many", "one", "other"]
        assert api("GET", "/api/i18n/xx").status_code == 404

    def test_the_catalog_only_carries_web_texts(self, api):
        assert all(key.startswith("web.") for key in api("GET", "/api/i18n/en").json()["messages"])

    def test_a_person_chooses_a_language_and_it_is_remembered(self, api):
        assert api("GET", "/api/me", uid=101).json()["language"] is None
        chosen = api("PUT", "/api/me/language", uid=101, json={"language": "ru"}).json()
        assert chosen["language"] == "ru" == chosen["effective_language"]
        assert api("GET", "/api/me", uid=101).json()["language"] == "ru"
        assert api("GET", "/api/me", uid=102).json()["language"] is None  # someone else's choice is theirs

    def test_an_unknown_language_is_refused(self, api):
        assert api("PUT", "/api/me/language", uid=101, json={"language": "xx"}).status_code == 422

    def test_the_browsers_language_is_used_until_one_is_chosen(self, api):
        me = api("GET", "/api/me", uid=101, headers={"Accept-Language": "ru-RU,ru;q=0.9"}).json()
        assert me["language"] is None and me["effective_language"] == "ru"

    def test_a_chosen_language_beats_the_browsers(self, api):
        api("PUT", "/api/me/language", uid=101, json={"language": "en"})
        me = api("GET", "/api/me", uid=101, headers={"Accept-Language": "ru"}).json()
        assert me["effective_language"] == "en"


class TestRunTextsInTheReadersLanguage:
    """What a finished search stored is data; every reader gets it in their own language."""

    @pytest.fixture(autouse=True)
    def allowed(self, monkeypatch):
        from app import access

        monkeypatch.setattr(access.settings, "telegram_allowed_ids", "101")

    def _store(self, db, **run_fields):
        from app.db.models import SearchConfig, SearchRun

        async def go():
            async with db() as session:
                config = SearchConfig(
                    telegram_user_id=101, region="tbilisi", require_new_renovation=False, require_internet=False,
                    require_washing_machine=False, require_tv=False, require_balcony=False, exclude_year_lease=False,
                    exclude_long_term_lease=False, require_central_heating=False, commute_points=[],
                )
                session.add(config)
                await session.flush()
                session.add(SearchRun(telegram_user_id=101, search_config_id=config.id, region="tbilisi", **run_fields))
                await session.commit()

        asyncio.run(go())

    FUNNEL = {"scraped": 81, "kept": 9, "dropped": {"too_far": 50}, "cuts": [], "rounds": 2}
    WARNING = {
        "key": "msg.warning.source_partial",
        "params": {"source": "ss_ge", "detail": {"$message": {"key": "msg.scraper.cian_captcha", "params": {}}}},
    }

    def test_a_stored_run_is_rendered_per_request(self, api, db):
        self._store(db, status="done", new_listings_count=9, funnel=self.FUNNEL, source_warnings=[self.WARNING])
        ru = api("GET", "/api/runs/1?lang=ru", uid=101).json()
        en = api("GET", "/api/runs/1?lang=en", uid=101).json()
        assert ru["funnel_summary"].startswith("Найдено источниками: 81, новых после фильтров: 9.")
        assert en["funnel_summary"].startswith("Found by the sources: 81, new after the filters: 9.")
        assert ru["source_warnings"] == ["⚠️ ss_ge: результаты неполные (Cian показал капчу — запросы с этого IP временно блокируются (повтор сразу не поможет))"]
        assert en["source_warnings"][0].startswith("⚠️ ss_ge: the results are incomplete (Cian showed a captcha")

    def test_the_language_the_person_chose_is_used_without_a_parameter(self, api, db):
        self._store(db, status="done", funnel=self.FUNNEL)
        api("PUT", "/api/me/language", uid=101, json={"language": "ru"})
        assert api("GET", "/api/runs/1", uid=101, headers={"Accept-Language": "en"}).json()["funnel_summary"].startswith("Найдено")

    def test_text_stored_before_messages_were_structured_is_shown_as_it_is(self, api, db):
        self._store(db, status="done", funnel_summary="Найдено источниками: 5", source_warnings=["⚠️ старое предупреждение"])
        out = api("GET", "/api/runs/1?lang=en", uid=101).json()
        assert out["funnel_summary"] == "Найдено источниками: 5" and out["source_warnings"] == ["⚠️ старое предупреждение"]

    def test_an_interrupted_run_explains_itself_in_the_readers_language(self, api, db):
        self._store(db, status="failed", error=encode(Message("msg.run.restarted")))
        assert api("GET", "/api/runs/1?lang=en", uid=101).json()["error"] == "The search was interrupted by a server restart"
        assert api("GET", "/api/runs/1?lang=ru", uid=101).json()["error"] == "Поиск прерван перезапуском сервера"

    def test_a_technical_error_is_left_alone(self, api, db):
        self._store(db, status="failed", error="ValueError: <boom>")
        assert api("GET", "/api/runs/1?lang=ru", uid=101).json()["error"] == "ValueError: <boom>"


class TestTranslatorScript:
    def test_a_scaffolded_language_is_consistent_from_the_first_minute(self, tmp_path, monkeypatch, capsys):
        import shutil

        from scripts import i18n as script

        for source in LOCALES_DIR.glob("*.json"):
            shutil.copy(source, tmp_path / source.name)
        monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
        i18n.reload()
        try:
            assert script.main(["new", "pl", "Polski"]) == 0
            created = json.loads((tmp_path / "pl.json").read_text(encoding="utf-8"))
            assert created["_meta"]["name"] == "Polski" and "pl" in i18n.language_codes()
            # plural messages carry the forms Polish needs (one / few / many / other), not English's two
            plural = created["web.headline"]
            assert set(plural) == plural_categories("pl") == {"one", "few", "many", "other"}
            assert script.main(["missing", "pl"]) == 0
            assert "still identical to English" in capsys.readouterr().out
            assert script.main(["new", "pl", "Polski"]) == 1  # never overwrites a translation
        finally:
            monkeypatch.undo()
            i18n.reload()
