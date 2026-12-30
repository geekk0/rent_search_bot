"""The offline demo: a whole search over the invented listings, with no keys and no network."""

import asyncio

import httpx
import pytest

from app.criteria import SearchCriteria
from app.scrapers import demo
from app.scrapers.base import ScraperError


def _search(scraper, **criteria):
    return asyncio.run(scraper.search(SearchCriteria(**criteria), 10))


def test_filters_apply():
    board, _, _ = demo.demo_scrapers()
    assert {listing.source_id for listing in _search(board, price_max=600)} == {"b2", "b4"}
    assert {listing.source_id for listing in _search(board, rooms=[1])} == {"b2"}
    assert {listing.source_id for listing in _search(board, district=["Riverside"], require_tv=True)} == {"b4"}


def test_the_flaky_source_keeps_what_it_found():
    flaky = demo.demo_scrapers()[2]
    with pytest.raises(ScraperError) as failure:
        _search(flaky)
    assert [listing.source_id for listing in failure.value.partial_results] == ["f1"]


def test_every_listing_has_coordinates_and_a_known_district():
    # Otherwise the demo would need a geocoder key, or show a district the form does not offer.
    for flat in demo.BOARD + demo.CHANNEL + demo.FLAKY:
        assert flat.lat and flat.lon
        assert flat.district in demo.DEMO_DISTRICTS


def test_nothing_touches_the_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the demo made a network request")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    for scraper in demo.demo_scrapers()[:2]:
        assert _search(scraper)


def test_the_demo_region_is_off_by_default():
    from app.scrapers.registry import RESOURCE_SETS

    assert "demo" not in RESOURCE_SETS
