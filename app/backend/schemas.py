from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.criteria import CommutePoint, SearchCriteria  # noqa: F401 - CommutePoint is re-exported


class CommuteResult(BaseModel):
    address: str
    max_minutes: int
    minutes: int | None
    # Optional, not str with a default - old rows written before this field
    # existed have no "travel_mode" key in their stored JSON at all, and
    # model_validate would otherwise choke on that instead of just leaving it
    # None (see pipeline.py's comment on the same field).
    travel_mode: str | None = None


class SearchCreate(SearchCriteria):
    # None when called by the frontend (identity comes from its login token
    # instead) - required in practice only for the bot's trusted calls, see
    # deps.resolve_uid. Every search filter comes from SearchCriteria.
    telegram_user_id: int | None = None
    region: str


class RerunRequest(BaseModel):
    telegram_user_id: int | None = None


class RunOut(BaseModel):
    """State of one search execution. POST /searches returns it immediately
    (status "running"); clients poll GET /runs/{id} until status != "running"."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    search_config_id: int
    region: str
    # running | done | failed | cancelled
    status: str
    # What the search is doing right now (only while running; kept in memory).
    stage: str | None = None
    new_listings_count: int | None = None
    # Human-readable "source X's results may be incomplete" messages -
    # empty when every source scraped cleanly.
    source_warnings: list[str] = []
    # One line on where the scraped candidates went (see pipeline._format_funnel).
    funnel_summary: str | None = None
    error: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class SearchConfigOut(SearchCriteria):
    id: int
    region: str
    created_at: datetime


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source: str
    price: int
    price_currency: str
    area_m2: float | None
    rooms: int | None
    address_raw: str | None
    district: str | None
    renovation: str | None
    posted_at: datetime | None
    commute_details: list[CommuteResult]
    score: float | None
    url: str
    lat: float | None
    lon: float | None
    coordinates_source: str | None = None  # "pin" = approximate, from the lister's map pin


class MapResponse(BaseModel):
    html: str
    included_count: int
    skipped_count: int


class MetaResponse(BaseModel):
    regions: list[str]
    districts: dict[str, list[str]]
    currency: dict[str, str]


class LanguageOut(BaseModel):
    code: str
    name: str


class LanguageChoice(BaseModel):
    language: str
    telegram_user_id: int | None = None  # only the bot names a person; a browser is pinned to its login


class MeOut(BaseModel):
    telegram_user_id: int
    language: str | None  # what the person chose, None = nothing chosen yet
    effective_language: str


class CatalogOut(BaseModel):
    language: str
    plural_rules: list[str]
    messages: dict


class LoginLinkRequest(BaseModel):
    telegram_user_id: int


class LoginLinkResponse(BaseModel):
    token: str


class GeocodeCheckResponse(BaseModel):
    found: bool
    # Yandex's own resolved display text, e.g. "Грузия, Тбилиси, улица Анны
    # Политковской, 20" - shown to the user so they can tell a real match from
    # one that happened to land on the right coordinates for the wrong reason
    # (see geocode.py's _TOO_VAGUE_KINDS comment).
    resolved_address: str | None = None
