import types

from sqlalchemy import inspect

from app.backend.schemas import SearchConfigOut, SearchCreate
from app.criteria import CommutePoint, SearchCriteria
from app.db.models import SearchConfig

# Columns of search_configs that are not search criteria.
_NON_CRITERIA_COLUMNS = {"id", "telegram_user_id", "region", "created_at"}


class TestOneListOfFilters:
    def test_every_criteria_field_has_a_database_column(self):
        columns = {column.key for column in inspect(SearchConfig).columns}
        missing = set(SearchCriteria.model_fields) - columns
        assert not missing, f"add a column (and an ALTER in init_db) for: {sorted(missing)}"

    def test_every_criteria_column_is_a_criteria_field(self):
        columns = {column.key for column in inspect(SearchConfig).columns} - _NON_CRITERIA_COLUMNS
        extra = columns - set(SearchCriteria.model_fields)
        assert not extra, f"search_configs columns that SearchCriteria does not know: {sorted(extra)}"

    def test_the_api_schemas_inherit_every_filter(self):
        for schema in (SearchCreate, SearchConfigOut):
            assert set(SearchCriteria.model_fields) <= set(schema.model_fields), schema.__name__


def _config_with_every_field_changed() -> SearchConfig:
    """A config where each criteria field holds a non-default value, so a field that gets lost
    anywhere in a copy shows up as a difference."""
    values = {}
    for name, field in SearchCriteria.model_fields.items():
        default = field.default
        if name == "commute_points":
            values[name] = [{"address": "метро Делиси", "travel_mode": "cycling-regular", "max_minutes": 12}]
        elif name == "rooms":
            values[name] = [1, 3]
        elif name == "district":
            values[name] = ["Сабуртало", "Ваке"]
        elif isinstance(default, bool):
            values[name] = not default
        else:
            values[name] = 17  # price_max, max_listing_age_days
    return SearchConfig(telegram_user_id=42, region="tbilisi", **values)


class TestCloneCarriesEveryFilter:
    def test_rerun_copy_loses_nothing(self):
        original = _config_with_every_field_changed()
        clone = original.clone()

        assert (clone.telegram_user_id, clone.region) == (42, "tbilisi")
        assert clone is not original and clone.id is None  # a new, unsaved row
        for name in SearchCriteria.model_fields:
            assert getattr(clone, name) == getattr(original, name), f"{name} was not carried over"

    def test_the_test_data_really_differs_from_the_defaults(self):
        # Guards the guard: if the helper ever produced default values, the copy test proves nothing.
        original = _config_with_every_field_changed()
        for name, field in SearchCriteria.model_fields.items():
            assert getattr(original, name) != field.default, name


class TestSearchCriteria:
    def test_validates_straight_from_an_orm_row_or_any_object_with_the_attributes(self):
        row = types.SimpleNamespace(price_max=800, rooms=[2], commute_points=[
            {"address": "x", "travel_mode": "foot-walking", "max_minutes": 10}
        ])
        criteria = SearchCriteria.model_validate(row)  # missing attributes fall back to defaults
        assert criteria.price_max == 800 and criteria.rooms == [2] and criteria.exclude_year_lease is True
        assert criteria.commute_points == [CommutePoint(address="x", travel_mode="foot-walking", max_minutes=10)]

    def test_is_immutable_so_a_scraper_cannot_change_what_the_next_one_sees(self):
        criteria = SearchCriteria(price_max=500)
        try:
            criteria.price_max = 1  # type: ignore[misc]
        except Exception as error:
            assert "frozen" in str(error).lower()
        else:
            raise AssertionError("SearchCriteria must be frozen")
