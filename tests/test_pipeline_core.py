"""The persistence core of a search: _process() (filter, dedup, commute hard filter, score, store),
_scrape() (source failures) and run_search() end to end - on a real Postgres, with only the outside
world (scrapers, Yandex, OpenRouteService) faked. Most of the bugs this project has had here lived in
the database interplay (flush order, foreign keys, deletes), which mocks would have hidden."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.criteria import SearchCriteria
from app.db.models import Listing, PriceHistory, SearchConfig
from app.scrapers.base import RawListing, ScraperError
from app.i18n import render
from app.services import pipeline, scan_context
from app.services.funnel import render_funnel

USER, OTHER_USER = 1001, 2002
HOME = (41.7000, 44.8000)  # the commute point
NEAR = (41.7010, 44.8010)
FAR = (41.7500, 44.9000)
ELSEWHERE = (41.6500, 44.7000)

WALK = {"address": "метро Делиси", "travel_mode": "foot-walking", "max_minutes": 10}
BIKE = {"address": "офис", "travel_mode": "cycling-regular", "max_minutes": 15}


def make_config(user: int = USER, **criteria) -> SearchConfig:
    """A transient config with every criteria field set (defaults would only appear on INSERT)."""
    defaults = {"exclude_year_lease": False}
    return SearchConfig(
        telegram_user_id=user, region="tbilisi", **SearchCriteria(**{**defaults, **criteria}).model_dump()
    )


def raw(source_id: str, coords=NEAR, *, source: str = "ss_ge", price: int = 500, area: float = 40.0, **overrides) -> RawListing:
    fields = dict(
        source=source, source_id=source_id, url=f"https://example.test/{source}/{source_id}", price=price,
        price_currency="USD", area_m2=area, rooms=1, floor=3, floor_total=9, address_raw=f"addr-{source_id}",
        district="Saburtalo", description_text="text", posted_at=datetime.utcnow(), renovation=None, raw_json={},
        lat=coords[0] if coords else None, lon=coords[1] if coords else None, full_text="",
    )
    fields.update(overrides)
    return RawListing(**fields)


@pytest.fixture
def world(db, monkeypatch):
    """Postgres plus fake geocoding / routing. `world.minutes[(lat, lon)]` is the travel time to a
    destination (missing = unknown), `world.places[address]` the geocoder's answer."""

    class World:
        factory = db
        places: dict[str, tuple[float, float] | None] = {WALK["address"]: HOME, BIKE["address"]: HOME}
        minutes: dict[tuple[float, float], int | None] = {NEAR: 4, FAR: 40, ELSEWHERE: 25}
        # Per-profile overrides of `minutes`, for tests where the modes must disagree.
        minutes_by_profile: dict[str, dict[tuple[float, float], int | None]] = {}
        geocoded: list[str] = []

        def fetch(self, model, *where, order=None):
            async def go():
                async with self.factory() as session:
                    query = select(model).where(*where)
                    return list((await session.execute(query)).scalars())

            return asyncio.run(go())

        def store(self, **fields) -> Listing:
            defaults = dict(
                telegram_user_id=USER, region="tbilisi", source="ss_ge", source_id="stored", url="u", price=500,
                price_currency="USD", lat=NEAR[0], lon=NEAR[1], area_m2=40.0, first_seen_at=datetime.utcnow(),
                last_seen_at=datetime.utcnow(), is_active=True, commute_details=[], raw_json={},
            )

            async def go():
                async with self.factory() as session:
                    listing = Listing(**{**defaults, **fields})
                    session.add(listing)
                    await session.commit()
                    return listing

            return asyncio.run(go())

        def process(self, config, raws):
            return asyncio.run(pipeline._process(config, raws))

    w = World()
    w.geocoded = []

    async def fake_geocode(address):
        w.geocoded.append(address)
        return w.places.get(address)

    async def fake_minutes(origin, destinations, profile="driving-car"):
        table = w.minutes_by_profile.get(profile, w.minutes)
        return [table.get(dest) for dest in destinations]

    monkeypatch.setattr(pipeline, "async_session", db)
    monkeypatch.setattr(pipeline, "geocode_address_cached", fake_geocode)
    monkeypatch.setattr(pipeline, "get_commute_minutes", fake_minutes)
    scan_context.reset()
    return w


class TestNewListings:
    def test_stored_with_coordinates_and_a_score(self, world):
        new, dropped = world.process(make_config(), [raw("1", NEAR), raw("2", ELSEWHERE, price=700)])
        assert {item.source_id for item in new} == {"1", "2"}
        stored = world.fetch(Listing)
        assert len(stored) == 2 and all(item.score is not None for item in stored)
        assert (stored[0].lat, stored[0].lon) == NEAR
        assert sum(dropped.values()) == 0

    def test_source_coordinates_are_used_without_geocoding(self, world):
        world.process(make_config(), [raw("1", NEAR)])
        assert world.geocoded == []

    def test_an_address_only_listing_gets_geocoded(self, world):
        world.places["addr-1"] = ELSEWHERE
        world.process(make_config(), [raw("1", None)])
        (stored,) = world.fetch(Listing)
        assert (stored.lat, stored.lon) == ELSEWHERE

    def test_without_commute_points_a_listing_that_cannot_be_placed_is_still_kept(self, world):
        new, dropped = world.process(make_config(), [raw("1", None)])  # geocoder knows nothing about addr-1
        assert len(new) == 1 and new[0].lat is None and dropped.get("no_coordinates", 0) == 0
        assert len(world.fetch(Listing)) == 1

    def test_another_users_listing_is_neither_a_repeat_nor_a_duplicate(self, world):
        world.store(telegram_user_id=OTHER_USER, source_id="1")
        new, dropped = world.process(make_config(), [raw("1", NEAR)])
        assert len(new) == 1 and dropped["already_known"] == 0 and dropped["duplicate"] == 0
        assert len(world.fetch(Listing)) == 2


class TestRepeatsAndDuplicates:
    def test_seen_again_at_a_new_price_updates_it_and_logs_the_change(self, world):
        old = world.store(source_id="1", price=500)
        new, dropped = world.process(make_config(), [raw("1", NEAR, price=450)])
        assert new == [] and dropped["already_known"] == 1
        (stored,) = world.fetch(Listing)
        assert stored.price == 450 and stored.last_seen_at > old.last_seen_at
        assert [h.price for h in world.fetch(PriceHistory)] == [450]

    def test_seen_again_at_the_same_price_logs_nothing(self, world):
        world.store(source_id="1", price=500)
        world.process(make_config(), [raw("1", NEAR, price=500)])
        assert world.fetch(PriceHistory) == []

    def test_flagged_known_but_gone_is_not_resurrected(self, world):
        new, dropped = world.process(make_config(), [raw("1", NEAR, already_known=True)])
        assert new == [] and dropped["already_known"] == 1 and world.fetch(Listing) == []

    def test_cross_source_duplicate_is_dropped_and_its_price_change_recorded(self, world):
        canonical = world.store(source="ss_ge", source_id="1", price=500)
        new, dropped = world.process(make_config(), [raw("t1", NEAR, source="telegram", price=520)])
        assert new == [] and dropped["duplicate"] == 1
        (history,) = world.fetch(PriceHistory)
        assert history.listing_id == canonical.id and history.price == 520
        assert len(world.fetch(Listing)) == 1

    def test_same_place_with_a_clearly_different_price_is_not_a_duplicate(self, world):
        world.store(source_id="1", price=500)
        new, dropped = world.process(make_config(), [raw("t1", NEAR, source="telegram", price=700)])
        assert len(new) == 1 and dropped["duplicate"] == 0

    def test_duplicates_within_one_run_reference_a_real_listing_id(self, world):
        # Regression (2026-09-24): the second raw matched the first, still unflushed, and its
        # price_history insert failed with a NULL listing_id.
        new, dropped = world.process(
            make_config(), [raw("1", NEAR, price=500), raw("t1", NEAR, source="telegram", price=520)]
        )
        assert [item.source_id for item in new] == ["1"] and dropped["duplicate"] == 1
        (history,) = world.fetch(PriceHistory)
        assert history.listing_id == new[0].id


class TestPlainFilters:
    @pytest.mark.parametrize(
        ("criteria", "overrides", "reason"),
        [
            ({"max_listing_age_days": 7}, {"posted_at": datetime.utcnow() - timedelta(days=30)}, "too_old"),
            ({"exclude_year_lease": True}, {"full_text": "Срок аренды: 12 месяцев+"}, "year_lease"),
            ({"exclude_long_term_lease": True}, {"full_text": "Срок аренды: 9 месяцев+"}, "long_term_lease"),
        ],
    )
    def test_dropped_and_counted_not_stored(self, world, criteria, overrides, reason):
        new, dropped = world.process(make_config(**criteria), [raw("1", NEAR, **overrides)])
        assert new == [] and dropped[reason] == 1 and world.fetch(Listing) == []

    def test_the_two_lease_filters_are_independent(self, world):
        nine_months = raw("1", NEAR, full_text="Срок аренды: 9 месяцев+")
        new, _ = world.process(make_config(exclude_year_lease=True), [nine_months])
        assert len(new) == 1  # 9 months is not a year; only the stricter filter catches it


class TestCommuteFilter:
    def test_a_far_candidate_is_not_persisted_and_a_near_one_is(self, world):
        new, dropped = world.process(make_config(commute_points=[WALK]), [raw("near", NEAR), raw("far", FAR)])
        assert [item.source_id for item in new] == ["near"]
        assert [item.source_id for item in world.fetch(Listing)] == ["near"]  # regression 2026-09-24
        assert dropped["too_far"] == 1
        assert world.fetch(Listing)[0].commute_details == [{**WALK, "minutes": 4}]

    def test_unknown_travel_time_never_excludes(self, world):
        world.minutes.pop(NEAR)  # the routing service had no answer for this one
        new, dropped = world.process(make_config(commute_points=[WALK]), [raw("1", NEAR)])
        assert len(new) == 1 and dropped["too_far"] == 0

    def test_a_point_that_cannot_be_geocoded_excludes_nothing(self, world):
        world.places[WALK["address"]] = None
        new, _ = world.process(make_config(commute_points=[WALK]), [raw("far", FAR)])
        assert len(new) == 1

    def test_a_listing_without_coordinates_is_excluded_when_commute_matters(self, world):
        new, dropped = world.process(make_config(commute_points=[WALK]), [raw("1", None)])
        assert new == [] and dropped["no_coordinates"] == 1 and world.fetch(Listing) == []

    def test_must_satisfy_every_point(self, world):
        world.minutes_by_profile = {
            "foot-walking": {NEAR: 4, ELSEWHERE: 6},  # both within 10 min on foot
            "cycling-regular": {NEAR: 5, ELSEWHERE: 20},  # but ELSEWHERE is 20 > 15 by bike
        }
        new, dropped = world.process(make_config(commute_points=[WALK, BIKE]), [raw("1", NEAR), raw("2", ELSEWHERE)])
        assert [item.source_id for item in new] == ["1"] and dropped["too_far"] == 1

    def test_one_point_failing_does_not_hide_the_other_points_verdict(self, world):
        world.places[WALK["address"]] = None  # unresolvable -> unknown, but BIKE still measures
        new, dropped = world.process(make_config(commute_points=[WALK, BIKE]), [raw("far", FAR)])
        assert new == [] and dropped["too_far"] == 1

    def test_dropping_a_candidate_that_owns_price_history_does_not_violate_the_foreign_key(self, world):
        # Regression (2026-10-14): a later duplicate from another source logged a price change on a
        # candidate that then got removed as too far - the DELETE hit price_history's foreign key.
        new, dropped = world.process(
            make_config(commute_points=[WALK]),
            [raw("far", FAR, price=500), raw("t1", FAR, source="telegram", price=520)],
        )
        assert new == [] and dropped["too_far"] == 1 and dropped["duplicate"] == 1
        assert world.fetch(Listing) == [] and world.fetch(PriceHistory) == []

    def test_earlier_finds_are_not_hidden_retroactively(self, world):
        world.store(source_id="old", lat=FAR[0], lon=FAR[1], commute_details=[])
        world.process(make_config(commute_points=[WALK]), [])
        (kept,) = world.fetch(Listing)
        assert kept.is_active and kept.commute_details[0]["minutes"] == 40  # re-measured, not removed

    def test_commute_details_are_replaced_each_search_not_accumulated(self, world):
        world.process(make_config(commute_points=[WALK]), [raw("1", NEAR)])
        world.process(make_config(commute_points=[WALK]), [])
        world.process(make_config(commute_points=[BIKE]), [])
        (stored,) = world.fetch(Listing)
        assert [d["address"] for d in stored.commute_details] == [BIKE["address"]]

    def test_a_closer_listing_scores_higher(self, world):
        world.minutes[ELSEWHERE] = 9
        world.process(make_config(commute_points=[WALK]), [raw("a", NEAR), raw("b", ELSEWHERE)])
        by_id = {item.source_id: item.score for item in world.fetch(Listing)}
        assert by_id["a"] > by_id["b"]


class _Scraper:
    def __init__(self, name, outcome):
        self.source_name, self.outcome, self.seen_criteria = name, outcome, []

    async def search(self, criteria, max_results):
        self.seen_criteria.append((criteria, max_results))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class TestScrape:
    def test_a_failing_source_does_not_stop_the_others(self):
        broken, partial, fine = (
            _Scraper("a", RuntimeError("boom")),
            _Scraper("b", ScraperError("gave up", [raw("p1")])),
            _Scraper("c", [raw("ok")]),
        )
        found, warnings = asyncio.run(pipeline._scrape([broken, partial, fine], SearchCriteria(), 10))
        assert [item.source_id for item in found] == ["p1", "ok"]  # partial results are kept
        texts = [render(w, "ru") for w in warnings]
        assert len(texts) == 2 and "b" in texts[1] and "неполные" in texts[1] and "a" in texts[0]
        assert "gave up" in render(warnings[1], "en")  # the reason travels with the warning, translated with it

    def test_every_scraper_gets_the_criteria_and_the_cap(self):
        scraper, criteria = _Scraper("a", []), SearchCriteria(price_max=700)
        asyncio.run(pipeline._scrape([scraper], criteria, 25))
        assert scraper.seen_criteria == [(criteria, 25)]


class TestLoadKnown:
    def test_only_this_users_active_listings_of_this_region(self, world):
        world.store(source="ss_ge", source_id="mine")
        world.store(source="ss_ge", source_id="inactive", is_active=False)
        world.store(source="ss_ge", source_id="theirs", telegram_user_id=OTHER_USER)
        world.store(source="ss_ge", source_id="elsewhere", region="batumi")
        known = asyncio.run(pipeline._load_known(make_config()))
        assert known == {"ss_ge": {"mine"}}


class TestRunSearchEndToEnd:
    @pytest.fixture
    def scrapers(self, world, monkeypatch):
        """Two fake sources; ss_ge behaves like the real ones: a stored listing comes back flagged."""
        calls = {"scans": 0}

        class SsGe:
            source_name = "ss_ge"

            async def search(self, criteria, max_results):
                calls["scans"] += 1
                out = []
                for source_id, coords, price in (("1", NEAR, 500), ("2", ELSEWHERE, 600), ("3", FAR, 400)):
                    flagged = scan_context.is_known("ss_ge", source_id)
                    out.append(raw(source_id, coords, price=price, already_known=flagged))
                return out

        class Telegram:
            source_name = "telegram"

            async def search(self, criteria, max_results):
                raise RuntimeError("session expired")

        async def no_limits(points):
            return None

        monkeypatch.setattr(pipeline, "get_resource_set", lambda region: [SsGe(), Telegram()])
        monkeypatch.setattr(pipeline, "install_commute_limits", no_limits)
        return calls

    def test_results_warnings_and_funnel(self, world, scrapers):
        world.minutes[ELSEWHERE] = 8
        scan_context.start()
        new, warnings, funnel = asyncio.run(pipeline.run_search(make_config(commute_points=[WALK])))

        assert sorted(item.source_id for item in new) == ["1", "2"]  # 3 is too far and is not stored
        assert sorted(item.source_id for item in world.fetch(Listing)) == ["1", "2"]
        assert len(warnings) == 1 and "telegram" in render(warnings[0], "ru")
        assert "Найдено источниками: 3, новых после фильтров: 2." in render_funnel(funnel, "ru")
        assert "далеко от точек — 1" in render_funnel(funnel, "ru")
        assert "too far from the points — 1" in render_funnel(funnel, "en")

    def test_a_second_search_sees_the_first_ones_listings_as_known(self, world, scrapers):
        world.minutes[ELSEWHERE] = 8
        scan_context.start()
        asyncio.run(pipeline.run_search(make_config(commute_points=[WALK])))
        scan_context.start()
        new, _, funnel = asyncio.run(pipeline.run_search(make_config(commute_points=[WALK])))

        assert new == []  # nothing new: 1 and 2 are repeats, 3 is rejected again
        assert "повторы (уже встречались) — 2" in render_funnel(funnel, "ru")
        assert len(world.fetch(Listing)) == 2
        assert world.fetch(PriceHistory) == []  # no price changed, nothing logged

    def test_new_listings_are_completed_by_their_source_and_saved(self, world, monkeypatch):
        class Source:
            source_name = "ss_ge"

            async def search(self, criteria, max_results):
                return [raw("1", NEAR)]

            async def enrich(self, listings):
                for listing in listings:
                    listing.renovation = "Свежий ремонт"

        async def no_limits(points):
            return None

        monkeypatch.setattr(pipeline, "get_resource_set", lambda region: [Source()])
        monkeypatch.setattr(pipeline, "install_commute_limits", no_limits)
        scan_context.start()
        new, _, _ = asyncio.run(pipeline.run_search(make_config()))
        assert [item.renovation for item in new] == ["Свежий ремонт"]
        assert [item.renovation for item in world.fetch(Listing)] == ["Свежий ремонт"]

    def test_the_commute_filter_raises_the_scan_cap(self, world, scrapers, monkeypatch):
        seen_caps = []
        original = pipeline._scrape

        async def spy(scrapers_, criteria, max_results):
            seen_caps.append(max_results)
            return await original(scrapers_, criteria, max_results)

        monkeypatch.setattr(pipeline, "_scrape", spy)
        monkeypatch.setattr(pipeline.settings, "scrape_max_results_per_source", 10)
        monkeypatch.setattr(pipeline.settings, "scrape_max_results_with_commute_filter", 40)
        scan_context.start()
        asyncio.run(pipeline.run_search(make_config(commute_points=[WALK])))
        scan_context.start()
        asyncio.run(pipeline.run_search(make_config()))
        assert seen_caps == [40, 10]
