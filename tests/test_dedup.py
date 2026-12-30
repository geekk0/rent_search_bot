from app.db.models import Listing
from app.services.dedup import haversine_meters, is_duplicate


def _listing(**overrides) -> Listing:
    base = dict(
        telegram_user_id=1,
        region="tbilisi",
        source="ss_ge",
        source_id="1",
        url="https://example.com/1",
        price=500,
        price_currency="USD",
        area_m2=65.0,
        lat=41.688087,
        lon=44.804966,
    )
    base.update(overrides)
    return Listing(**base)


class TestHaversineMeters:
    def test_same_point_is_zero(self):
        assert haversine_meters(41.7, 44.8, 41.7, 44.8) == 0

    def test_farther_points_are_farther(self):
        near = haversine_meters(41.7, 44.8, 41.7001, 44.8)
        far = haversine_meters(41.7, 44.8, 41.71, 44.8)
        assert 0 < near < far


class TestIsDuplicate:
    def test_no_coordinates_never_matches(self):
        candidate = _listing(source="telegram", source_id="2", lat=None, lon=None)
        existing = _listing()
        assert is_duplicate(candidate, existing) is False

    def test_same_spot_same_area_close_price_is_a_duplicate(self):
        candidate = _listing(source="telegram", source_id="2", price=680)
        existing = _listing(price=650)
        assert is_duplicate(candidate, existing) is True

    def test_real_case_price_too_far_apart_is_not_a_duplicate(self):
        # Actual pair caught live 2026-09-17: identical coordinates (to 6
        # decimal places) and area, ул. Або Тбилели, Сололаки - $650 vs $700
        # (7.14%, just over the 7% tolerance) stayed as two separate listings.
        # Confirmed with the user this is the wanted behavior, not a dedup bug
        # - a different asking price is itself meaningful, even for the same
        # unit listed by two agencies.
        candidate = _listing(source="ss_ge", source_id="36751945", area_m2=65.0, price=700)
        existing = _listing(source="ss_ge", source_id="36754189", area_m2=65.0, price=650)
        assert is_duplicate(candidate, existing) is False

    def test_area_too_different_is_not_a_duplicate(self):
        candidate = _listing(source="telegram", source_id="2", area_m2=67.0)  # +2m², over the 1.5m² tolerance
        existing = _listing(area_m2=65.0)
        assert is_duplicate(candidate, existing) is False

    def test_far_apart_coordinates_is_not_a_duplicate(self):
        candidate = _listing(source="telegram", source_id="2", lat=41.70, lon=44.80)  # >50m away
        existing = _listing()
        assert is_duplicate(candidate, existing) is False
