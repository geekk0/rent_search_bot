import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.criteria import SearchCriteria
from app.scrapers import cian, ss_ge
from app.scrapers.base import ScraperError
from app.scrapers.cian import CianScraper
from app.scrapers.ss_ge import TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.services import scan_context
from tests.test_cian import REAL_OFFER

scraper = SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS)


# ---------------------------------------------------------------- ss.ge fakes

def _item(app_id: int, rooms: int = 1, price: int = 500, age_days: int = 1) -> dict:
    created = (datetime.now(timezone.utc) - timedelta(days=age_days)).astimezone(timezone(timedelta(hours=4)))
    return {
        "applicationId": app_id,
        "address": {"cityId": TBILISI_CITY_ID, "subdistrictTitle": "Сабуртало", "streetTitle": "ул. Тест"},
        "price": {"priceUsd": price},
        "title": f"Аренда {rooms}-комнатная Квартира. Сабуртало",
        "detailUrl": f"Аренда-{app_id}",
        "createDate": created.isoformat(),
        "description": "",
    }


class _Response:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


class _FakeSsGeSession:
    """pages_by_rooms: {rooms_param: [items_on_page_1, items_on_page_2, ...]} (None = no rooms param)."""

    def __init__(self, pages_by_rooms: dict) -> None:
        self.pages_by_rooms = pages_by_rooms
        self.requests: list[tuple] = []
        self.params: list[dict] = []  # the full query of every request

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, timeout=None):
        rooms, page = params.get("rooms"), params["page"]
        self.requests.append((rooms, page))
        self.params.append(dict(params))
        pages = self.pages_by_rooms.get(rooms, [])
        items = pages[page - 1] if page - 1 < len(pages) else []
        data = {"props": {"pageProps": {"applicationList": {"realStateItemModel": items}}}}
        return _Response(f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>')


def _scan(session, **overrides):
    """Runs one scan. Keyword overrides that name a SearchCriteria field go into the criteria (the
    defaults ask for one-room listings and no amenity filters), the rest are the scan's own parameters."""
    criteria_overrides = {name: overrides.pop(name) for name in list(overrides) if name in SearchCriteria.model_fields}
    criteria = SearchCriteria(
        **{"rooms": [1], "exclude_year_lease": False, **criteria_overrides}
    )
    params = dict(scan_label="rooms=1", expected_rooms=1, seen=set(), max_results=10)
    params.update(overrides)
    return asyncio.run(scraper._scan_pages(session, {"cityIdList": TBILISI_CITY_ID}, criteria=criteria, **params))


def _ids(listings):
    return [listing.source_id for listing in listings]


class TestSsGeKnownListings:
    def test_known_listing_is_flagged_and_is_free(self, detail_fetches):
        scan_context.start().stored = {"ss_ge": {"2"}}
        session = _FakeSsGeSession({None: [[_item(1), _item(2), _item(3)]]})

        results = _scan(session, max_results=2)

        assert _ids(results) == ["1", "2", "3"]
        assert [r.already_known for r in results] == [False, True, False]
        assert detail_fetches == []  # no candidate costs a page request any more
        assert session.requests == [(None, 1)]  # budget of 2 NEW listings reached on page 1

    def test_scan_goes_past_known_listings_to_find_new_ones(self, detail_fetches):
        scan_context.start().stored = {"ss_ge": {"1", "2", "3"}}
        session = _FakeSsGeSession({None: [[_item(1), _item(2), _item(3)], [_item(4), _item(5)]]})

        results = _scan(session, max_results=2)

        assert [r.already_known for r in results] == [True, True, True, False, False]
        assert session.requests == [(None, 1), (None, 2)]
        assert detail_fetches == []

    def test_known_only_applies_to_the_same_source(self, detail_fetches):
        scan_context.start().stored = {"cian": {"1"}}
        results = _scan(_FakeSsGeSession({None: [[_item(1)]]}))
        assert [r.already_known for r in results] == [False]


class TestSsGeScanHygiene:
    def test_listing_repeated_on_a_later_page_is_handled_once(self, detail_fetches):
        session = _FakeSsGeSession({None: [[_item(1)], [_item(1), _item(2)]]})
        assert _ids(_scan(session)) == ["1", "2"]
        assert detail_fetches == []

    def test_stale_listing_is_skipped_before_its_detail_request(self, detail_fetches):
        session = _FakeSsGeSession({None: [[_item(1, age_days=45), _item(2, age_days=2)]]})
        results = _scan(session, max_listing_age_days=30)
        assert _ids(results) == ["2"]
        assert detail_fetches == []

    def test_empty_page_ends_the_scan(self, detail_fetches):
        session = _FakeSsGeSession({None: [[_item(1)]]})
        assert _ids(_scan(session)) == ["1"]
        assert session.requests == [(None, 1), (None, 2)]

    def test_wrong_room_count_on_the_first_page_is_reported_loudly(self, detail_fetches):
        # Regression: ss.ge once changed what its `rooms` parameter means and every scan
        # silently fetched the wrong room count.
        session = _FakeSsGeSession({None: [[_item(1, rooms=2), _item(2, rooms=2)]]})
        with pytest.raises(ScraperError, match="different number of rooms"):
            _scan(session, expected_rooms=1)


class TestSsGeSearchAcrossRoomCounts:
    def test_each_room_count_gets_an_equal_share_and_known_listings_do_not_use_it(self, detail_fetches, monkeypatch):
        scan_context.start().stored = {"ss_ge": {"11"}}
        fake = _FakeSsGeSession({
            1: [[_item(11), _item(12), _item(13), _item(14)]],
            2: [[_item(21, rooms=2), _item(22, rooms=2), _item(23, rooms=2), _item(24, rooms=2)]],
        })
        monkeypatch.setattr(ss_ge, "AsyncSession", lambda **kwargs: fake)

        results = asyncio.run(scraper.search(SearchCriteria(rooms=[1, 2], exclude_year_lease=False), max_results=4))

        new = [r for r in results if not r.already_known]
        assert sorted(_ids(new)) == ["12", "13", "21", "22"]  # 2 new per room count despite the known one
        assert [r.source_id for r in results if r.already_known] == ["11"]


# ---------------------------------------------------------------- Cian fakes

def _offer(cian_id: int, age_days: int = 1) -> dict:
    added = datetime.now(timezone.utc) - timedelta(days=age_days)
    return {**REAL_OFFER, "cianId": cian_id, "addedTimestamp": int(added.timestamp())}


class _CianResponse:
    status_code = 200
    text = ""

    def __init__(self, offers) -> None:
        self._offers = offers

    def json(self):
        return {"data": {"offersSerialized": self._offers}}


class _FakeCianSession:
    def __init__(self, pages: list[list[dict]]) -> None:
        self.pages = pages
        self.requests: list[int] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, timeout=None):
        page = json["jsonQuery"]["page"]["value"]
        self.requests.append(page)
        return _CianResponse(self.pages[page - 1] if page - 1 < len(self.pages) else [])


def _cian_search(monkeypatch, pages, max_results=10, **criteria_overrides):
    fake = _FakeCianSession(pages)
    monkeypatch.setattr(cian, "AsyncSession", lambda **kwargs: fake)
    criteria = SearchCriteria(**{"exclude_year_lease": False, **criteria_overrides})
    results = asyncio.run(CianScraper(region_id=1).search(criteria, max_results))
    return results, fake


class TestCianLimits:
    def test_known_offers_are_flagged_and_do_not_use_the_budget(self, monkeypatch):
        scan_context.start().stored = {"cian": {"1", "2"}}
        results, fake = _cian_search(monkeypatch, [[_offer(1), _offer(2)], [_offer(3), _offer(4)]], max_results=2)

        assert [r.already_known for r in results] == [True, True, False, False]
        assert fake.requests == [1, 2]

    def test_stale_offers_are_skipped(self, monkeypatch):
        results, _ = _cian_search(monkeypatch, [[_offer(1, age_days=50), _offer(2, age_days=1)]], max_listing_age_days=30)
        assert [r.source_id for r in results] == ["2"]
