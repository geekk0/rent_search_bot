"""The outside world misbehaving: blocked / changed pages must raise instead of looking like "no
results", and a failing geocoder or router must be visible instead of silently weakening filters."""

import asyncio
import json
import types

import httpx
import pytest

from app.criteria import SearchCriteria
from app.scrapers import cian, ss_ge
from app.scrapers.base import ScraperError, SourceBlocked, SourceFormatError
from app.scrapers.cian import CianScraper
from app.scrapers.ss_ge import TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.i18n import render
from app.services import geocode, pipeline, scan_context, source_checks
from app.services.source_checks import FAIL, OK, UNVERIFIED
from tests.test_scan_loops import (
    _Response, _item, _scan,
)

scraper = SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS)


def _next_data(page_props: dict) -> str:
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": page_props}})}</script></html>'


def _results_page(items) -> str:
    return _next_data({"applicationList": {"realStateItemModel": items, "totalCount": len(items)}})


CLOUDFLARE_PAGE = "<html><head><title>Just a moment...</title></head><body>cf-chl challenge-platform</body></html>"


class TestSsGeResponses:
    def test_a_cloudflare_challenge_is_blocked_not_an_empty_page(self):
        with pytest.raises(SourceBlocked, match="Cloudflare"):
            scraper._extract_items(CLOUDFLARE_PAGE)

    def test_a_page_without_the_data_script_means_the_format_changed(self):
        with pytest.raises(SourceFormatError, match="__NEXT_DATA__"):
            scraper._extract_items("<html><body>hello</body></html>")

    def test_a_renamed_list_key_is_an_error_not_zero_results(self):
        with pytest.raises(SourceFormatError, match="realStateItemModel"):
            scraper._extract_items(_next_data({"applicationList": {"items": [_item(1)]}}))
        with pytest.raises(SourceFormatError, match="applicationList"):
            scraper._extract_items(_next_data({}))

    def test_a_genuinely_empty_list_is_just_empty(self):
        assert scraper._extract_items(_results_page([])) == []
        assert scraper._extract_items(_next_data({"applicationList": {"realStateItemModel": None}})) == []

    def test_items_without_id_or_price_mean_the_format_changed(self):
        broken = [{"title": "x", "address": {"cityId": TBILISI_CITY_ID}} for _ in range(5)]
        with pytest.raises(SourceFormatError, match="no id or price"):
            scraper._extract_items(_results_page(broken + [_item(1)]))

    def test_a_few_odd_items_are_tolerated(self):
        assert len(scraper._extract_items(_results_page([_item(1), _item(2), _item(3), {"applicationId": 9}]))) == 4

    def test_a_detail_page_without_data_is_an_error_not_an_empty_dict(self):
        # An empty dict used to read as "no internet / no washing machine" and silently reject the listing.
        with pytest.raises(SourceBlocked):
            scraper._extract_application_data(CLOUDFLARE_PAGE)
        with pytest.raises(SourceFormatError, match="applicationData"):
            scraper._extract_application_data(_next_data({"applicationData": {}}))
        assert scraper._extract_application_data(_next_data({"applicationData": {"internet": True}})) == {"internet": True}


class _PagesSession:
    """Serves one fixed body (and status) for every request."""

    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text, self.status_code, self.requests = text, status_code, 0

    async def get(self, url, params=None, timeout=None):
        self.requests += 1
        return _Response(self.text, self.status_code)


@pytest.fixture
def no_retry_pause(monkeypatch):
    async def instant(seconds):
        return None

    monkeypatch.setattr(ss_ge.asyncio, "sleep", instant)


class TestSsGeScan:
    def test_a_challenge_page_stops_the_scan_loudly_after_one_retry(self, no_retry_pause):
        session = _PagesSession(CLOUDFLARE_PAGE)
        with pytest.raises(ScraperError, match="Cloudflare") as caught:
            _scan(session)
        assert session.requests == 2 and caught.value.partial_results == []

    def test_an_http_error_page_is_not_read_as_an_empty_result(self, no_retry_pause):
        with pytest.raises(ScraperError, match="HTTP 503"):
            _scan(_PagesSession(_results_page([]), status_code=503))


class _CianResponse:
    def __init__(self, *, text: str = "", payload=None, status_code: int = 200) -> None:
        self.text, self._payload, self.status_code = text, payload, status_code

    def json(self):
        if self._payload is None:
            raise ValueError("Expecting value")
        return self._payload


class _CianSession:
    def __init__(self, response: _CianResponse) -> None:
        self.response, self.requests = response, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, timeout=None):
        self.requests += 1
        return self.response


CAPTCHA = _CianResponse(text="<html><title>Captcha - база объявлений ЦИАН</title></html>")
cian_scraper = CianScraper(region_id=1)


class TestCianResponses:
    def test_a_captcha_page_is_named_as_such(self):
        with pytest.raises(SourceBlocked, match="captcha"):
            cian_scraper._extract_offers(CAPTCHA)

    def test_html_that_is_not_a_captcha_means_the_api_changed(self):
        with pytest.raises(SourceFormatError, match="not JSON"):
            cian_scraper._extract_offers(_CianResponse(text="<html>oops</html>"))

    def test_an_http_error_is_an_error(self):
        with pytest.raises(SourceFormatError, match="403"):
            cian_scraper._extract_offers(_CianResponse(payload={}, status_code=403))

    def test_a_renamed_offers_key_is_an_error_not_zero_results(self):
        with pytest.raises(SourceFormatError, match="offersSerialized"):
            cian_scraper._extract_offers(_CianResponse(payload={"data": {"offers": []}}))

    def test_an_empty_offer_list_is_just_empty(self):
        assert cian_scraper._extract_offers(_CianResponse(payload={"data": {"offersSerialized": []}})) == []

    def test_offers_without_id_or_price_mean_the_format_changed(self):
        with pytest.raises(SourceFormatError):
            cian_scraper._extract_offers(_CianResponse(payload={"data": {"offersSerialized": [{"x": 1}] * 4}}))

    def test_a_captcha_stops_the_scan_at_once_without_retrying(self, monkeypatch):
        fake = _CianSession(CAPTCHA)
        monkeypatch.setattr(cian, "AsyncSession", lambda **kwargs: fake)
        with pytest.raises(ScraperError, match="captcha"):
            asyncio.run(cian_scraper.search(SearchCriteria(), 10))
        assert fake.requests == 1  # asking again right away only adds load


class TestServiceProblems:
    def test_a_problem_is_counted_once_per_key(self):
        context = scan_context.start()
        scan_context.note_service_problem("yandex", "HTTP 403", key="a")
        scan_context.note_service_problem("yandex", "other", key="a")
        scan_context.note_service_problem("yandex", "other", key="b")
        problem = context.service_problems["yandex"]
        assert (problem.reason, problem.count) == ("HTTP 403", 2)

    def test_without_a_run_context_it_is_a_no_op(self):
        scan_context.reset()
        scan_context.note_service_problem("ors", "x")  # must not raise

    def test_missing_routing_key_is_recorded_and_everything_stays_unknown(self, monkeypatch):
        monkeypatch.setattr(geocode.settings, "openrouteservice_api_key", "")
        context = scan_context.start()
        assert asyncio.run(geocode.get_commute_minutes((1, 1), [(2, 2), (3, 3)])) == [None, None]
        assert context.service_problems["ors"].count == 2
        assert "OPENROUTESERVICE_API_KEY" in render(context.service_problems["ors"].reason, "en")

    def test_a_failed_routing_request_names_the_status_and_never_the_url(self, monkeypatch):
        monkeypatch.setattr(geocode.settings, "openrouteservice_api_key", "secret-key")

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                request = httpx.Request("POST", url + "?api_key=secret-key")
                raise httpx.HTTPStatusError("429 for url " + str(request.url), request=request, response=httpx.Response(429, request=request))

        monkeypatch.setattr(geocode.httpx, "AsyncClient", lambda *a, **k: Client())
        context = scan_context.start()
        assert asyncio.run(geocode.get_commute_minutes((1, 1), [(2, 2)])) == [None]
        reason = context.service_problems["ors"].reason
        assert reason == "HTTP 429" and "secret" not in reason

    def test_a_matrix_of_the_wrong_size_is_a_failure_not_a_partial_result(self, monkeypatch):
        monkeypatch.setattr(geocode.settings, "openrouteservice_api_key", "k")

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                return httpx.Response(200, json={"durations": [[60.0]]}, request=httpx.Request("POST", url))

        monkeypatch.setattr(geocode.httpx, "AsyncClient", lambda *a, **k: Client())
        context = scan_context.start()
        assert asyncio.run(geocode.get_commute_minutes((1, 1), [(2, 2), (3, 3)])) == [None, None]
        assert context.service_problems["ors"].count == 2

    def test_a_geocoder_outage_is_recorded_per_distinct_address_and_not_cached(self, monkeypatch):
        async def miss(key):
            return False, None

        async def stored(key, value):
            raise AssertionError("a failed request must not be cached")

        async def down(address):
            raise geocode.GeocodeUnavailable("HTTP 403")

        monkeypatch.setattr(geocode, "_cache_get", miss)
        monkeypatch.setattr(geocode, "_cache_put", stored)
        monkeypatch.setattr(geocode, "_request_geocode", down)
        context = scan_context.start()
        for address in ("ул. А 1", "ул. А 1", "ул. Б 2"):
            assert asyncio.run(geocode.geocode_cached(address)) is None
        assert context.service_problems["yandex"].count == 2

    def test_a_rejected_geocoder_request_does_not_leak_the_api_key_into_the_warning(self, monkeypatch):
        monkeypatch.setattr(geocode.settings, "yandex_geocoder_api_key", "SECRET")

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None):
                request = httpx.Request("GET", url, params=params)  # the key rides in the query string
                raise httpx.HTTPStatusError(f"403 for url {request.url}", request=request, response=httpx.Response(403, request=request))

        monkeypatch.setattr(geocode.httpx, "AsyncClient", lambda *a, **k: Client())
        with pytest.raises(geocode.GeocodeUnavailable) as caught:
            asyncio.run(geocode._request_geocode("ул. А 1"))
        assert str(caught.value) == "HTTP 403"

    def test_describe_failure_never_includes_a_url(self):
        request = httpx.Request("GET", "https://geocode-maps.yandex.ru/1.x/?apikey=SECRET")
        for exc in (
            httpx.HTTPStatusError("boom SECRET", request=request, response=httpx.Response(403, request=request)),
            httpx.ConnectTimeout("timed out for SECRET"),
            KeyError("SECRET"),
        ):
            assert "SECRET" not in render(geocode.describe_failure(exc), "en")

    def test_run_search_reports_outages_to_the_user(self, monkeypatch):
        class Source:
            source_name = "ss_ge"

            async def search(self, criteria, max_results):
                scan_context.note_service_problem("ors", "HTTP 429", 7)
                scan_context.note_service_problem("yandex", "HTTP 403", key="a")
                return []

        async def nothing(config):
            return {}

        async def empty_round(config, raw):
            return [], {}

        async def no_limits(points):
            return None

        monkeypatch.setattr(pipeline, "get_resource_set", lambda region: [Source()])
        monkeypatch.setattr(pipeline, "install_commute_limits", no_limits)
        monkeypatch.setattr(pipeline, "_load_known", nothing)
        monkeypatch.setattr(pipeline, "_process", empty_round)
        scan_context.start()
        config = types.SimpleNamespace(region="tbilisi", commute_points=[])
        _, warnings, _ = asyncio.run(pipeline.run_search(config))
        ru, en = ("\n".join(render(w, lang) for w in warnings) for lang in ("ru", "en"))
        assert "OpenRouteService не ответил (HTTP 429)" in ru and "7 замеров" in ru
        assert "Yandex Geocoder не ответил (HTTP 403)" in ru and "1 адреса" in ru
        assert "OpenRouteService did not answer (HTTP 429)" in en and "7 measurements" in en
        assert "Yandex Geocoder did not answer (HTTP 403)" in en and "1 address" in en


class _ChecksSession:
    """Answers the requests source_checks makes, in order: a results page, a detail page, then the
    filtered results page and the detail page of its first listing (the filter check)."""

    def __init__(self, results_page: str, detail_page: str, filter_detail_page: str | None = None) -> None:
        filtered_detail = filter_detail_page if filter_detail_page is not None else detail_page
        self.pages = [results_page, detail_page, results_page, filtered_detail]

    async def get(self, url, params=None, timeout=None):
        return _Response(self.pages.pop(0))


class TestSourceChecks:
    def test_ss_ge_ok(self, monkeypatch):
        detail = {key: False for key in source_checks.DETAIL_KEYS}
        equipped = {**{key: True for key in source_checks.DETAIL_KEYS}, "state": "Новый ремонт"}
        session = _ChecksSession(
            _results_page([_item(1), _item(2)]), _next_data({"applicationData": detail}), _next_data({"applicationData": equipped})
        )
        names = [(r.name, r.status) for r in asyncio.run(source_checks.check_ss_ge(session))]
        assert names == [("ss.ge: results page", OK), ("ss.ge: listing page", OK), ("ss.ge: server-side filters", OK)]

    def test_ss_ge_reports_filters_the_site_no_longer_honours(self):
        detail = {key: False for key in source_checks.DETAIL_KEYS}
        page = _next_data({"applicationData": detail})  # a result without internet, tv, ... and the wrong state
        results = asyncio.run(source_checks.check_ss_ge(_ChecksSession(_results_page([_item(1)]), page)))
        assert [r.status for r in results] == [OK, OK, FAIL] and "filters did not work" in results[2].detail

    def test_ss_ge_reports_a_changed_rooms_parameter(self):
        session = _ChecksSession(_results_page([_item(1, rooms=3), _item(2, rooms=3)]), "")
        (result,) = asyncio.run(source_checks.check_ss_ge(session))
        assert result.status == FAIL and "rooms" in result.detail

    def test_ss_ge_reports_missing_detail_fields(self):
        session = _ChecksSession(_results_page([_item(1)]), _next_data({"applicationData": {"internet": True}}))
        results = asyncio.run(source_checks.check_ss_ge(session))
        assert results[1].status == FAIL and "washingMachine" in results[1].detail

    def test_ss_ge_reports_a_challenge(self):
        (result,) = asyncio.run(source_checks.check_ss_ge(_ChecksSession(CLOUDFLARE_PAGE, "")))
        assert result.status == FAIL and "Cloudflare" in result.detail

    def test_cian_captcha_is_a_failure_that_says_so(self):
        (result,) = asyncio.run(source_checks.check_cian(_CianSession(CAPTCHA)))
        assert result.status == FAIL and "captcha" in result.detail

    def test_cian_ok(self):
        offer = {"cianId": 1, "bargainTerms": {"price": 100}, "geo": {"coordinates": {"lat": 55.7, "lng": 37.6}}}
        (result,) = asyncio.run(source_checks.check_cian(_CianSession(_CianResponse(payload={"data": {"offersSerialized": [offer]}}))))
        assert result.status == OK


class _Channel:
    search_term = "x"

    def __init__(self, parses: list[bool], taken: list[bool]) -> None:
        self._parses, self._taken = iter(parses), taken

    def _parse_message(self, message):
        return object() if next(self._parses) else None

    def is_taken(self, text):
        return text == "taken"


def _messages(*texts):
    return [types.SimpleNamespace(text=t) for t in texts]


class TestJudgeChannel:
    def test_parsed_posts_are_ok(self):
        result = source_checks._judge_channel(_Channel([True, False], []), "c", _messages("a", "taken"))
        assert result.status == OK

    def test_only_rented_posts_leave_the_format_unverified(self):
        result = source_checks._judge_channel(_Channel([False, False], []), "c", _messages("taken", "taken"))
        assert result.status == UNVERIFIED

    def test_live_looking_posts_that_do_not_parse_are_a_failure(self):
        result = source_checks._judge_channel(_Channel([False, False], []), "c", _messages("taken", "new format"))
        assert result.status == FAIL and "format" in result.detail

    def test_no_posts_at_all_is_a_failure(self):
        assert source_checks._judge_channel(_Channel([], []), "c", []).status == FAIL
