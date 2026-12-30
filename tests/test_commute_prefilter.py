import asyncio
import types

import pytest

from app.scrapers import ss_ge
from app.services import commute_prefilter, scan_context
from tests.test_scan_loops import _FakeSsGeSession, _item, _scan

DELISI = (41.7266, 44.7757)  # a commute point
# ~0.2 km, ~2 km, ~6 km east of DELISI (1 degree of longitude is ~83 km at this latitude)
NEAR, MID, FAR = (41.7266, 44.7757 + 0.0024), (41.7266, 44.7757 + 0.0241), (41.7266, 44.7757 + 0.0723)


def _listing(coordinates=None, address="ул. Тест, Тбилиси"):
    lat, lon = coordinates if coordinates else (None, None)
    return types.SimpleNamespace(lat=lat, lon=lon, address_raw=address)


def _install(*points, geocodes=None):
    """points: (mode, max_minutes) pairs for a commute point sitting at DELISI."""
    context = scan_context.start()
    context.commute_limits = [
        scan_context.CommuteLimit("метро Делиси", DELISI[0], DELISI[1], commute_prefilter.reach_radius_km(mode, minutes))
        for mode, minutes in points
    ]
    return context


class TestReachRadius:
    def test_radius_comes_from_the_speed_bound_plus_slack(self):
        assert commute_prefilter.reach_radius_km("foot-walking", 10) == pytest.approx(10 / 60 * 5.5 + 0.5)
        assert commute_prefilter.reach_radius_km("cycling-regular", 15) == pytest.approx(15 / 60 * 25 + 0.5)

    def test_unknown_travel_mode_is_not_guessed(self):
        assert commute_prefilter.reach_radius_km("hovercraft", 10) is None


class TestBeyondCommuteReach:
    def test_without_commute_points_nothing_is_rejected(self):
        scan_context.start()
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(FAR))) is False

    def test_near_is_kept_and_far_is_rejected_and_counted(self):
        context = _install(("foot-walking", 10))  # radius ~1.4 km
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(NEAR))) is False
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(MID))) is True
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(FAR))) is True
        assert context.prefiltered == 2

    def test_the_same_distance_is_fine_for_a_faster_mode(self):
        _install(("cycling-regular", 10))  # radius ~4.7 km
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(MID))) is False
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(FAR))) is True

    def test_every_commute_point_must_be_reachable(self):
        context = _install(("foot-walking", 10))
        far_point = scan_context.CommuteLimit("far away", FAR[0], FAR[1], 1.4)
        context.commute_limits.append(far_point)
        # NEAR is fine for the first point but ~6 km from the second
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(NEAR))) is True

    def test_unresolvable_address_is_never_rejected_here(self, monkeypatch):
        _install(("foot-walking", 10))

        async def nothing(address):
            return None

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", nothing)
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(None))) is False

    def test_address_is_geocoded_when_the_listing_has_no_coordinates(self, monkeypatch):
        _install(("foot-walking", 10))
        asked = []

        async def fake(address):
            asked.append(address)
            return FAR

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", fake)
        assert asyncio.run(commute_prefilter.beyond_commute_reach(_listing(None, "ул. Далёкая 5"))) is True
        assert asked == ["ул. Далёкая 5"]

    def test_install_geocodes_each_point_once_and_skips_what_it_cannot_bound(self, monkeypatch):
        context = scan_context.start()

        async def fake(address):
            return None if address == "нигде" else DELISI

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", fake)
        points = [
            {"address": "метро Делиси", "travel_mode": "foot-walking", "max_minutes": 10},
            {"address": "нигде", "travel_mode": "foot-walking", "max_minutes": 10},       # not geocodable
            {"address": "метро Делиси", "travel_mode": "hovercraft", "max_minutes": 10},  # unknown mode
        ]
        asyncio.run(commute_prefilter.install_commute_limits(points))
        assert [(limit.address, round(limit.radius_km, 2)) for limit in context.commute_limits] == [("метро Делиси", 1.42)]


class TestSsGeScanUsesThePrefilter:
    def test_far_candidates_cost_no_detail_request_and_no_budget(self, detail_fetches, monkeypatch):
        _install(("foot-walking", 10))

        async def fake_geocode(address):
            # ids 1-2 near, 3-6 far: encode it in the address the scraper builds
            return NEAR if "Сабуртало" in address and "near" in address else FAR

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", fake_geocode)
        items = [_item(i) for i in range(1, 7)]
        for i, item in enumerate(items):
            item["address"]["streetTitle"] = "ул. near" if i < 2 else "ул. far"

        results = _scan(_FakeSsGeSession({None: [items]}), max_results=10)

        assert [r.source_id for r in results] == ["1", "2"]
        assert detail_fetches == []
        assert scan_context.current().prefiltered == 4


class TestWarmGeocodes:
    def test_geocodes_each_distinct_address_once_with_bounded_concurrency(self, monkeypatch):
        _install(("foot-walking", 10))
        asked, running = [], {"now": 0, "peak": 0}

        async def slow_geocode(address):
            asked.append(address)
            running["now"] += 1
            running["peak"] = max(running["peak"], running["now"])
            await asyncio.sleep(0.01)
            running["now"] -= 1
            return NEAR

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", slow_geocode)
        addresses = [f"ул. {i}" for i in range(20)] + ["ул. 3", None, ""]
        asyncio.run(commute_prefilter.warm_geocodes(addresses))
        assert sorted(asked) == sorted(f"ул. {i}" for i in range(20))
        assert 1 < running["peak"] <= commute_prefilter._GEOCODE_CONCURRENCY

    def test_does_nothing_without_a_commute_filter(self, monkeypatch):
        scan_context.start()

        async def forbidden(address):
            raise AssertionError("no commute limits - nothing needs these coordinates yet")

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", forbidden)
        asyncio.run(commute_prefilter.warm_geocodes(["ул. Тест"]))

    def test_a_failing_lookup_does_not_abort_the_rest(self, monkeypatch):
        _install(("foot-walking", 10))
        asked = []

        async def flaky(address):
            asked.append(address)
            if address == "bad":
                raise RuntimeError("boom")
            return NEAR

        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", flaky)
        asyncio.run(commute_prefilter.warm_geocodes(["a", "bad", "b"]))
        assert sorted(asked) == ["a", "b", "bad"]


class TestSsGeWarmsOnlyWhatItWillEvaluate:
    def test_known_and_seen_candidates_are_not_geocoded(self, detail_fetches, monkeypatch):
        _install(("foot-walking", 10))
        scan_context.current().stored = {"ss_ge": {"2"}}
        warmed = []

        async def record(addresses):
            warmed.extend(addresses)

        async def near(address):
            return NEAR

        monkeypatch.setattr(ss_ge, "warm_geocodes", record)
        monkeypatch.setattr(commute_prefilter, "geocode_address_cached", near)
        items = [_item(1), _item(2), _item(3)]
        items[0]["address"]["streetTitle"] = "ул. one"
        items[1]["address"]["streetTitle"] = "ул. two"   # known -> must not be warmed
        items[2]["address"]["streetTitle"] = "ул. three"
        _scan(_FakeSsGeSession({None: [items]}), seen={"3"})  # 3 was handled by an earlier round
        assert warmed == ["ул. one, Сабуртало"]
