"""A listing whose address the geocoder cannot place may use the lister's own map pin, marked as
approximate ("по булавке") - but never because the geocoder is down, and never for an implausible pin."""

import asyncio
import types
from datetime import datetime

import pytest

from app.backend.schemas import ListingOut
from app.db.models import Listing
from app.scrapers import ss_ge
from app.scrapers.ss_ge import BATUMI_CITY_ID, TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.services import pipeline, scan_context
from tests.test_pipeline_core import HOME, NEAR, WALK, make_config, raw, world  # noqa: F401


def _scraper(city=TBILISI_CITY_ID):
    return SsGeScraper(city_id=city, district_ids=TBILISI_DISTRICT_IDS)


def _pin(monkeypatch, details, city=TBILISI_CITY_ID, fetched=None):
    async def fetch(self, session, url):
        if fetched is not None:
            fetched.append(url)
        return details

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(SsGeScraper, "_fetch_application_data", fetch)
    monkeypatch.setattr(ss_ge, "AsyncSession", lambda **kwargs: Session())
    return asyncio.run(_scraper(city).fallback_coordinates(raw("1", None)))


class TestSsGePin:
    def test_a_plausible_pin_is_returned(self, monkeypatch):
        assert _pin(monkeypatch, {"locationLatitude": 41.71, "locationLongitude": 44.79}) == (41.71, 44.79)

    @pytest.mark.parametrize(
        "details",
        [
            None,
            {},
            {"locationLatitude": None, "locationLongitude": None},
            {"locationLatitude": 0, "locationLongitude": 0},
            {"locationLatitude": 55.7, "locationLongitude": 37.6},  # not in Tbilisi
            {"locationLatitude": "41.7", "locationLongitude": "44.8"},  # not numbers
        ],
    )
    def test_a_missing_or_implausible_pin_is_not_used(self, monkeypatch, details):
        assert _pin(monkeypatch, details) is None

    def test_each_city_has_its_own_box(self, monkeypatch):
        tbilisi_pin = {"locationLatitude": 41.71, "locationLongitude": 44.79}
        assert _pin(monkeypatch, tbilisi_pin, city=BATUMI_CITY_ID) is None

    def test_the_page_is_read_once_ever(self, monkeypatch):
        fetched: list[str] = []
        pin = {"locationLatitude": 41.71, "locationLongitude": 44.79}
        _pin(monkeypatch, pin, fetched=fetched)
        _pin(monkeypatch, pin, fetched=fetched)
        assert len(fetched) == 1  # the second call came from the cache


class _Source:
    source_name = "ss_ge"

    def __init__(self, pin=NEAR):
        self.pin, self.asked = pin, []

    async def fallback_coordinates(self, listing):
        self.asked.append(listing.source_id)
        return self.pin


def _apply(world, scrapers, raws):  # noqa: F811
    asyncio.run(pipeline._apply_fallback_coordinates(scrapers, raws))


class TestApplyFallback:
    def test_an_unresolved_address_gets_the_pin_and_is_marked(self, world):  # noqa: F811
        unresolved, resolved = raw("1", None), raw("2", None)
        world.places["addr-2"] = (41.69, 44.80)
        source = _Source()
        _apply(world, [source], [unresolved, resolved])
        assert (unresolved.lat, unresolved.lon, unresolved.coordinates_source) == (*NEAR, "pin")
        assert resolved.lat is None and resolved.coordinates_source is None  # the geocoder knows it: no pin
        assert source.asked == ["1"]

    def test_exact_and_known_listings_are_left_alone(self, world):  # noqa: F811
        exact, known = raw("1", NEAR), raw("2", None, already_known=True)
        source = _Source()
        _apply(world, [source], [exact, known])
        assert source.asked == [] and exact.coordinates_source is None and known.lat is None

    def test_a_source_without_a_pin_changes_nothing(self, world):  # noqa: F811
        listing = raw("1", None)
        _apply(world, [_Source(pin=None)], [listing])
        assert listing.lat is None and listing.coordinates_source is None

    def test_a_geocoder_outage_does_not_turn_into_a_page_request_per_candidate(self, world):  # noqa: F811
        context = scan_context.start()
        scan_context.note_service_problem("yandex", "HTTP 403", key="a")
        source = _Source()
        _apply(world, [source], [raw("1", None), raw("2", None)])
        assert source.asked == [] and context.service_problems

    def test_a_failing_source_is_skipped(self, world):  # noqa: F811
        class Broken:
            source_name = "ss_ge"

            async def fallback_coordinates(self, listing):
                raise RuntimeError("site down")

        listing = raw("1", None)
        _apply(world, [Broken()], [listing])  # must not raise
        assert listing.lat is None

    def test_stops_when_the_search_is_out_of_time(self, world):  # noqa: F811
        import time

        context = scan_context.start()
        context.deadline = time.monotonic() - 1
        source = _Source()
        _apply(world, [source], [raw("1", None)])
        assert source.asked == []


class TestStoredAndFiltered:
    def test_the_marker_is_stored_and_the_commute_filter_uses_the_pin(self, world):  # noqa: F811
        pinned_near, pinned_far, exact = raw("n", NEAR, coordinates_source="pin"), raw("f", (41.75, 44.9), coordinates_source="pin"), raw("e", NEAR, price=800)
        new, dropped = world.process(make_config(commute_points=[WALK]), [pinned_near, pinned_far, exact])
        assert {item.source_id for item in new} == {"n", "e"} and dropped["too_far"] == 1
        stored = {item.source_id: item.coordinates_source for item in world.fetch(Listing)}
        assert stored == {"n": "pin", "e": None}

    def test_end_to_end_a_pinned_listing_is_kept_with_its_marker(self, world, monkeypatch):  # noqa: F811
        source = _Source()

        async def search(criteria, max_results):
            return [raw("1", None)]

        source.search = search
        source.enrich = lambda listings: _done()

        async def no_limits(points):
            return None

        monkeypatch.setattr(pipeline, "get_resource_set", lambda region: [source])
        monkeypatch.setattr(pipeline, "install_commute_limits", no_limits)
        scan_context.start()
        new, _, funnel = asyncio.run(pipeline.run_search(make_config(commute_points=[WALK])))
        assert [(item.source_id, item.coordinates_source) for item in new] == [("1", "pin")]
        assert "адрес не удалось определить" not in funnel


async def _done():
    return None


def test_the_api_exposes_the_marker():
    out = ListingOut.model_validate(
        types.SimpleNamespace(
            id=1, source="ss_ge", price=1, price_currency="USD", area_m2=None, rooms=1, address_raw="a", district=None,
            renovation=None, posted_at=datetime.utcnow(), commute_details=[], score=None, url="u", lat=1.0, lon=1.0,
            coordinates_source="pin",
        )
    )
    assert out.coordinates_source == "pin"
