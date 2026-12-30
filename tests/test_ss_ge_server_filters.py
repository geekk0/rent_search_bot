"""ss.ge applies the amenity / renovation filters itself (advancedSearch); a listing's own page is
needed only to double-check the filters on the first result and to label the listings that are kept."""

import asyncio
import types
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.criteria import SearchCriteria
from app.db.models import Listing, ListingDetail
from app.scrapers import ss_ge
from app.scrapers.base import ScraperError
from app.scrapers.ss_ge import AMENITY_FILTER_KEYS, TBILISI_CITY_ID, TBILISI_DISTRICT_IDS, SsGeScraper
from app.services import detail_cache, pipeline, scan_context
from tests.test_scan_loops import _FakeSsGeSession, _item, _scan

scraper = SsGeScraper(city_id=TBILISI_CITY_ID, district_ids=TBILISI_DISTRICT_IDS)
EVERYTHING = dict(
    require_new_renovation=True, require_internet=True, require_washing_machine=True, require_tv=True,
    require_balcony=True, require_central_heating=True,
)
ALL_FLAGS = {"internet": True, "washingMachine": True, "tv": True, "balcony": True, "heating": True, "state": "Новый ремонт"}


class TestAdvancedSearch:
    def test_nothing_asked_nothing_sent(self):
        assert scraper._advanced_search(SearchCriteria()) == {}

    def test_every_amenity_maps_to_the_sites_own_flag(self):
        assert scraper._advanced_search(SearchCriteria(**EVERYTHING)) == {
            "realEstateStates": [16], "internet": True, "washingMachine": True, "tv": True, "balcony": True, "heating": True,
        }

    def test_only_the_requested_ones(self):
        assert scraper._advanced_search(SearchCriteria(require_tv=True, require_central_heating=True)) == {
            "tv": True, "heating": True,
        }

    def test_every_amenity_criterion_is_covered(self):
        # A new require_* filter must be mapped here (or consciously left to another layer).
        amenity_fields = {f for f in SearchCriteria.model_fields if f.startswith("require_") and f != "require_new_renovation"}
        assert amenity_fields == set(AMENITY_FILTER_KEYS)

    def test_search_sends_one_advanced_search_param_with_everything(self, monkeypatch):
        fake = _FakeSsGeSession({1: [[_item(1)]]})
        monkeypatch.setattr(ss_ge, "AsyncSession", lambda **kwargs: fake)
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always(ALL_FLAGS))
        asyncio.run(scraper.search(SearchCriteria(rooms=[1], **EVERYTHING), 5))
        import json

        sent = json.loads(fake.params[0]["advancedSearch"])
        assert sent == scraper._advanced_search(SearchCriteria(**EVERYTHING))


def _always(details, fetched=None):
    async def fetch(self, session, url):
        if fetched is not None:
            fetched.append(url)
        return dict(details) if details is not None else None

    return fetch


class TestScansDoNotFetchPages:
    def test_no_request_per_candidate_whatever_the_filters(self, monkeypatch):
        fetched: list[str] = []
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always(ALL_FLAGS, fetched))
        found = _scan(_FakeSsGeSession({None: [[_item(i) for i in range(1, 9)]]}), **EVERYTHING)
        assert len(found) == 8
        assert len(fetched) == 1  # only the check of the first result, not one per candidate

    def test_without_amenity_filters_there_is_no_page_request_at_all(self, detail_fetches):
        _scan(_FakeSsGeSession({None: [[_item(1), _item(2)]]}))
        assert detail_fetches == []

    def test_a_renovation_filter_labels_the_listings_without_a_request(self, monkeypatch):
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always(ALL_FLAGS))
        found = _scan(_FakeSsGeSession({None: [[_item(1)]]}), require_new_renovation=True)
        assert found[0].renovation == "Новый ремонт"


class TestFiltersAreChecked:
    def test_a_site_that_ignores_the_filters_is_caught_on_the_first_result(self, monkeypatch):
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always({"internet": False, "tv": True}))
        with pytest.raises(ScraperError, match="filters did not work") as caught:
            _scan(_FakeSsGeSession({None: [[_item(1)]]}), require_internet=True, require_tv=True)
        assert "internet" in str(caught.value) and "tv" not in str(caught.value).split("нет")[-1]

    def test_a_wrong_renovation_state_is_caught_too(self, monkeypatch):
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always({"state": "Старый ремонт"}))
        with pytest.raises(ScraperError, match="state"):
            _scan(_FakeSsGeSession({None: [[_item(1)]]}), require_new_renovation=True)

    def test_an_unreadable_page_skips_the_check_instead_of_failing_the_scan(self, monkeypatch):
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always(None))
        assert len(_scan(_FakeSsGeSession({None: [[_item(1)]]}), require_internet=True)) == 1

    def test_the_check_reads_the_page_fresh_not_from_the_cache(self, monkeypatch, memory_detail_cache):
        memory_detail_cache[("ss_ge", "1")] = {"internet": False}  # stale: the lister has since added it
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always({"internet": True}))
        assert len(_scan(_FakeSsGeSession({None: [[_item(1)]]}), require_internet=True)) == 1
        assert memory_detail_cache[("ss_ge", "1")]["internet"] is True  # and the cache now knows

    def test_only_the_first_page_is_checked(self, monkeypatch):
        fetched: list[str] = []
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always({"internet": True}, fetched))
        _scan(_FakeSsGeSession({None: [[_item(1)], [_item(2)], [_item(3)]]}), require_internet=True)
        assert len(fetched) == 1


def _stored(**fields):
    return types.SimpleNamespace(**{"id": 1, "source": "ss_ge", "source_id": "1", "url": "https://x/1", "renovation": None, **fields})


class TestEnrich:
    def _enrich(self, monkeypatch, listings, details, fetched=None):
        monkeypatch.setattr(SsGeScraper, "_fetch_application_data", _always(details, fetched))

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(ss_ge, "AsyncSession", lambda **kwargs: Session())
        asyncio.run(scraper.enrich(listings))

    def test_fills_the_renovation_state_of_listings_that_made_it(self, monkeypatch):
        listing = _stored()
        self._enrich(monkeypatch, [listing], {"state": "Свежий ремонт"})
        assert listing.renovation == "Свежий ремонт"

    def test_a_listing_costs_one_request_ever(self, monkeypatch):
        fetched: list[str] = []
        self._enrich(monkeypatch, [_stored()], {"state": "Свежий ремонт"}, fetched)
        self._enrich(monkeypatch, [_stored()], {"state": "other"}, fetched)  # a later search, same listing
        assert len(fetched) == 1

    def test_other_sources_and_already_labelled_listings_are_left_alone(self, monkeypatch):
        fetched: list[str] = []
        other, labelled = _stored(source="telegram"), _stored(source_id="2", renovation="Новый ремонт")
        self._enrich(monkeypatch, [other, labelled], {"state": "x"}, fetched)
        assert fetched == [] and other.renovation is None and labelled.renovation == "Новый ремонт"

    def test_an_unreadable_page_leaves_the_label_empty_and_is_not_cached(self, monkeypatch, memory_detail_cache):
        listing = _stored()
        self._enrich(monkeypatch, [listing], None)
        assert listing.renovation is None and memory_detail_cache == {}

    def test_stops_when_the_search_is_out_of_time(self, monkeypatch):
        import time

        context = scan_context.start()
        context.deadline = time.monotonic() - 1
        fetched: list[str] = []
        self._enrich(monkeypatch, [_stored()], {"state": "x"}, fetched)
        assert fetched == []


class TestDetailCache:
    @pytest.fixture
    def cache(self, db, monkeypatch):
        monkeypatch.setattr(detail_cache, "async_session", db)
        return db

    def test_round_trip_keeps_only_what_is_useful(self, cache):
        asyncio.run(detail_cache.put("ss_ge", "7", detail_cache.trim({"state": "S", "internet": True, "applicationPhones": ["+995"], "appImages": [1] * 50})))
        data = asyncio.run(detail_cache.get("ss_ge", "7"))
        assert data["state"] == "S" and data["internet"] is True
        assert "applicationPhones" not in data and "appImages" not in data

    def test_unknown_and_other_sources_miss(self, cache):
        asyncio.run(detail_cache.put("ss_ge", "7", {"state": "S"}))
        assert asyncio.run(detail_cache.get("ss_ge", "8")) is None
        assert asyncio.run(detail_cache.get("cian", "7")) is None

    def test_old_entries_are_ignored_and_overwritten(self, cache, monkeypatch):
        monkeypatch.setattr(detail_cache.settings, "detail_cache_days", 14)

        async def age(days):
            async with cache() as session:
                row = await session.get(ListingDetail, ("ss_ge", "7"))
                row.fetched_at = datetime.utcnow() - timedelta(days=days)
                await session.commit()

        asyncio.run(detail_cache.put("ss_ge", "7", {"state": "old"}))
        asyncio.run(age(13))
        assert asyncio.run(detail_cache.get("ss_ge", "7")) == {"state": "old"}
        asyncio.run(age(15))
        assert asyncio.run(detail_cache.get("ss_ge", "7")) is None
        asyncio.run(detail_cache.put("ss_ge", "7", {"state": "new"}))
        assert asyncio.run(detail_cache.get("ss_ge", "7")) == {"state": "new"}

    def test_a_broken_database_is_a_miss_not_an_error(self, monkeypatch):
        def broken():
            raise SQLAlchemyError("down")

        monkeypatch.setattr(detail_cache, "async_session", broken)
        assert asyncio.run(detail_cache.get("ss_ge", "1")) is None
        asyncio.run(detail_cache.put("ss_ge", "1", {}))  # must not raise


class TestPipelineEnrich:
    @pytest.fixture
    def world(self, db, monkeypatch):
        monkeypatch.setattr(pipeline, "async_session", db)

        def store(**fields):
            async def go():
                async with db() as session:
                    listing = Listing(**{**dict(
                        telegram_user_id=1, region="tbilisi", source="ss_ge", source_id="1", url="u", price=1, price_currency="USD",
                        is_active=True, commute_details=[], raw_json={}, first_seen_at=datetime.utcnow(), last_seen_at=datetime.utcnow(),
                    ), **fields})
                    session.add(listing)
                    await session.commit()
                    return listing

            return asyncio.run(go())

        def renovation_in_db():
            async def go():
                async with db() as session:
                    return [row.renovation for row in (await session.execute(select(Listing).order_by(Listing.id))).scalars()]

            return asyncio.run(go())

        return types.SimpleNamespace(store=store, renovations=renovation_in_db)

    def test_what_a_source_filled_in_is_saved(self, world):
        listing, untouched = world.store(source_id="1"), world.store(source_id="2", renovation="Новый ремонт")

        class Source:
            source_name = "ss_ge"

            async def enrich(self, listings):
                for item in listings:
                    item.renovation = item.renovation or "Свежий ремонт"

        asyncio.run(pipeline._enrich([Source()], [listing, untouched]))
        assert world.renovations() == ["Свежий ремонт", "Новый ремонт"]

    def test_a_failing_source_does_not_fail_the_search(self, world):
        listing = world.store()

        class Broken:
            source_name = "ss_ge"

            async def enrich(self, listings):
                raise RuntimeError("site down")

        asyncio.run(pipeline._enrich([Broken()], [listing]))  # must not raise
        assert world.renovations() == [None]

    def test_nothing_new_nothing_to_do(self, world):
        asyncio.run(pipeline._enrich([], []))
