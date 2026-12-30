import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.services import geocode, scan_context


def _run(coro):
    return asyncio.run(coro)


def _yandex_response(members: list[dict]) -> dict:
    return {"response": {"GeoObjectCollection": {"featureMember": members}}}


def _member(kind: str, pos: str) -> dict:
    return {"GeoObject": {"metaDataProperty": {"GeocoderMetaData": {"kind": kind}}, "Point": {"pos": pos}}}


def _patch_geocoder_response(monkeypatch, payload: dict) -> None:
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: FakeClient())
    monkeypatch.setattr(geocode.settings, "yandex_geocoder_api_key", "test-key")


class TestGeocodeAddress:
    def test_no_results_returns_none(self, monkeypatch):
        _patch_geocoder_response(monkeypatch, _yandex_response([]))
        assert _run(geocode.geocode_address("нигде")) is None

    def test_exact_house_match_returns_coordinates(self, monkeypatch):
        # Real response captured live 2026-09-22 for a normal, correctly
        # spelled street address.
        _patch_geocoder_response(
            monkeypatch, _yandex_response([_member("house", "44.706502 41.720622")])
        )
        assert _run(geocode.geocode_address("Тбилиси, улица Анны Политковской 34")) == (41.720622, 44.706502)

    def test_locality_fallback_is_treated_as_unknown_not_a_real_match(self, monkeypatch):
        # The actual live bug (2026-09-22): "Тбилиси, улица А. Политковская 20"
        # (an abbreviated first name Yandex couldn't resolve) came back with
        # its top result silently downgraded to just the city itself
        # (kind=locality, at the city's own center point) instead of failing -
        # a listing at that address then got a *confident-looking* distance
        # computed against central Tbilisi instead of its real location.
        _patch_geocoder_response(
            monkeypatch, _yandex_response([_member("locality", "44.801561 41.693083")])
        )
        assert _run(geocode.geocode_address("Тбилиси, улица А. Политковская 20")) is None

    def test_park_landmark_kind_is_accepted_not_rejected_as_vague(self, monkeypatch):
        # A commute point naming a park/district legitimately isn't a house
        # address - `kind` here reflects a specific real place Yandex found
        # (not a "gave up" fallback), so this must NOT be treated like the
        # locality-fallback case above.
        _patch_geocoder_response(
            monkeypatch, _yandex_response([_member("vegetation", "44.80449 41.700718")])
        )
        assert _run(geocode.geocode_address("парк Деда Эна")) == (41.700718, 44.80449)

    def test_district_landmark_kind_is_accepted_not_rejected_as_vague(self, monkeypatch):
        _patch_geocoder_response(
            monkeypatch, _yandex_response([_member("district", "44.805712 41.692726")])
        )
        assert _run(geocode.geocode_address("район Старый Тбилиси")) == (41.692726, 44.805712)


class _Row:
    def __init__(self, lat=41.7, lon=44.8, age_days=0):
        self.lat, self.lon = lat, lon
        self.resolved_text, self.kind, self.precision = "Грузия, Тбилиси", "house", "exact"
        self.created_at = datetime.utcnow() - timedelta(days=age_days)


class _SessionWith:
    def __init__(self, row):
        self.row = row

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, model, key):
        return self.row


class TestGeocodeCacheStorage:
    def test_a_stored_match_is_a_hit_forever(self, monkeypatch):
        monkeypatch.setattr(geocode, "async_session", _SessionWith(_Row(age_days=400)))
        assert _run(geocode._cache_get("k")) == (
            True, {"lat": 41.7, "lon": 44.8, "text": "Грузия, Тбилиси", "kind": "house", "precision": "exact"}
        )

    def test_a_stored_no_match_expires(self, monkeypatch):
        monkeypatch.setattr(geocode, "async_session", _SessionWith(_Row(lat=None, lon=None, age_days=1)))
        assert _run(geocode._cache_get("k")) == (True, None)
        monkeypatch.setattr(geocode, "async_session", _SessionWith(_Row(lat=None, lon=None, age_days=30)))
        assert _run(geocode._cache_get("k")) == (False, None)  # old enough to ask again

    def test_unknown_address_is_a_miss(self, monkeypatch):
        monkeypatch.setattr(geocode, "async_session", _SessionWith(None))
        assert _run(geocode._cache_get("k")) == (False, None)


@pytest.fixture
def fake_cache(monkeypatch):
    """An in-memory stand-in for the DB cache plus a counting stand-in for the Yandex request."""
    store: dict = {}
    calls = {"requests": 0, "answers": []}

    async def get(key):
        return (True, store[key]) if key in store else (False, None)

    async def put(key, value):
        store[key] = value

    async def request(address):
        calls["requests"] += 1
        answer = calls["answers"].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(geocode, "_cache_get", get)
    monkeypatch.setattr(geocode, "_cache_put", put)
    monkeypatch.setattr(geocode, "_request_geocode", request)
    scan_context.reset()
    yield store, calls
    scan_context.reset()


_FOUND = {"lat": 41.7, "lon": 44.8, "text": "t", "kind": "house", "precision": "exact"}


class TestGeocodeCached:
    def test_second_lookup_is_free_and_the_key_ignores_case_and_spacing(self, fake_cache):
        store, calls = fake_cache
        calls["answers"] = [_FOUND]
        assert _run(geocode.geocode_cached("ул.  Тест 5, Тбилиси")) == _FOUND
        assert _run(geocode.geocode_cached("УЛ. тест 5,  тбилиси")) == _FOUND
        assert calls["requests"] == 1 and list(store) == ["ул. тест 5, тбилиси"]

    def test_no_match_is_cached_too(self, fake_cache):
        store, calls = fake_cache
        calls["answers"] = [None]
        assert _run(geocode.geocode_cached("нигде")) is None
        assert _run(geocode.geocode_cached("нигде")) is None
        assert calls["requests"] == 1 and store["нигде"] is None

    def test_a_failed_request_is_not_cached_so_the_next_try_asks_again(self, fake_cache):
        store, calls = fake_cache
        calls["answers"] = [geocode.GeocodeUnavailable("quota"), _FOUND]
        assert _run(geocode.geocode_cached("адрес")) is None
        assert store == {}
        assert _run(geocode.geocode_cached("адрес")) == _FOUND
        assert calls["requests"] == 2

    def test_the_run_memo_answers_without_touching_the_database(self, fake_cache, monkeypatch):
        store, calls = fake_cache
        calls["answers"] = [_FOUND]
        context = scan_context.start()

        async def forbidden(key):
            raise AssertionError("the DB must not be asked again within a run")

        _run(geocode.geocode_cached("адрес"))
        monkeypatch.setattr(geocode, "_cache_get", forbidden)
        assert _run(geocode.geocode_cached("адрес")) == _FOUND
        assert context.geocodes == {"адрес": _FOUND}

    def test_a_broken_cache_never_breaks_the_lookup(self, fake_cache, monkeypatch):
        _, calls = fake_cache
        calls["answers"] = [_FOUND]

        async def broken(*args):
            raise SQLAlchemyError("db down")

        monkeypatch.setattr(geocode, "_cache_get", broken)
        monkeypatch.setattr(geocode, "_cache_put", broken)
        assert _run(geocode.geocode_cached("адрес")) == _FOUND

    def test_address_cached_returns_a_coordinate_pair(self, fake_cache):
        _, calls = fake_cache
        calls["answers"] = [_FOUND]
        assert _run(geocode.geocode_address_cached("адрес")) == (41.7, 44.8)
