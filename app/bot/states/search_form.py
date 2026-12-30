from aiogram.fsm.state import State, StatesGroup


class SearchForm(StatesGroup):
    region = State()
    price_currency = State()
    price_max = State()
    rooms = State()
    district = State()
    amenities = State()
    lease_filters = State()
    commute_points_menu = State()
    commute_point_address = State()
    commute_point_travel_mode = State()
    commute_point_max_minutes = State()
    max_listing_age_days = State()
    confirm = State()
