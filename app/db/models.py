from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.criteria import SearchCriteria


class Base(DeclarativeBase):
    pass


class Listing(Base):
    __tablename__ = "listings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Results are per-user, not shared globally - the same
    # real-world apartment found by two different users is stored twice, one
    # row per user, rather than deduped across them. Keeps each user's /top
    # and dedup pool fully isolated from everyone else's search criteria.
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    region: Mapped[str] = mapped_column(String(50))
    source: Mapped[str] = mapped_column(String(20))
    source_id: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(Text)
    raw_json: Mapped[dict] = mapped_column(JSON, default=dict)

    address_raw: Mapped[str | None] = mapped_column(Text, nullable=True)
    district: Mapped[str | None] = mapped_column(String(100), nullable=True)
    renovation: Mapped[str | None] = mapped_column(String(50), nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Where lat/lon came from when it is not the geocoder or the source's exact data: "pin" = the
    # lister's own map pin on the source page, used because the geocoder could not resolve the
    # address. Approximate (such pins differ from the geocoder by 0.5-3 km), so it is shown as such.
    coordinates_source: Mapped[str | None] = mapped_column(String(20), nullable=True)

    price: Mapped[int] = mapped_column(Integer)
    price_currency: Mapped[str] = mapped_column(String(3), default="RUB")
    area_m2: Mapped[float | None] = mapped_column(Float, nullable=True)
    rooms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    floor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    floor_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    description_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # One entry per SearchConfig.commute_points point that produced this
    # listing: {"address": str, "max_minutes": int, "minutes": int|None} -
    # the limit travels with the result so scoring/display never need to
    # cross-reference back to the search that found it. Overwritten fresh
    # each pipeline run (see pipeline.py), not accumulated across runs.
    commute_details: Mapped[list[dict]] = mapped_column(JSON, default=list)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)

    posted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Points at the "kept" record when this listing is a duplicate of another source's listing.
    canonical_listing_id: Mapped[int | None] = mapped_column(ForeignKey("listings.id"), nullable=True)


class PriceHistory(Base):
    __tablename__ = "price_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id"))
    price: Mapped[int] = mapped_column(Integer)
    observed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SearchConfig(Base):
    __tablename__ = "search_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    region: Mapped[str] = mapped_column(String(50))

    price_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rooms: Mapped[list[int] | None] = mapped_column(ARRAY(Integer), nullable=True)
    district: Mapped[list[str] | None] = mapped_column(ARRAY(String(100)), nullable=True)
    require_new_renovation: Mapped[bool] = mapped_column(Boolean, default=False)
    require_internet: Mapped[bool] = mapped_column(Boolean, default=False)
    require_washing_machine: Mapped[bool] = mapped_column(Boolean, default=False)
    require_tv: Mapped[bool] = mapped_column(Boolean, default=False)
    require_balcony: Mapped[bool] = mapped_column(Boolean, default=False)
    # Only ss.ge Tbilisi acts on it (its structured `heating` flag) - the Telegram
    # channels and every other region's scrapers accept and ignore it. Column default is off (what an API
    # caller gets by omission); the bot/frontend pre-select it for Tbilisi.
    require_central_heating: Mapped[bool] = mapped_column(Boolean, default=False)
    # Cross-source filter, unlike the require_* flags above - checked against
    # RawListing.full_text in pipeline.py (a heuristic, not a scraper-level
    # detail fetch), since no source tags rental term as a clean field.
    exclude_year_lease: Mapped[bool] = mapped_column(Boolean, default=True)
    # A stricter, independent second threshold (>6 months)
    # - not a replacement for exclude_year_lease. Defaults False (opt-in) -
    # unlike exclude_year_lease, this narrows results further than what
    # existing users were already getting, so it shouldn't turn on for
    # everyone just by adding the column.
    exclude_long_term_lease: Mapped[bool] = mapped_column(Boolean, default=False)
    # Dynamic list of commute checkpoints a listing must satisfy ALL of -
    # each entry {"address": str, "travel_mode": str, "max_minutes": int}.
    # travel_mode is an OpenRouteService profile name, not a display label -
    # "foot-walking" or "driving-car" (get_commute_minutes() passes it
    # straight through). Replaces the old single commute_address/travel_mode/
    # max_commute_minutes columns - those stay in the DB,
    # unmapped, see the migration in app/db/session.py.
    commute_points: Mapped[list[dict]] = mapped_column(JSON, default=list)
    max_listing_age_days: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    def clone(self) -> "SearchConfig":
        """A new, unsaved config for the same user and region with the same search criteria (used to
        re-run a past search). The criteria are copied through SearchCriteria, so a filter added there
        is carried over without anyone remembering to touch this method."""
        return SearchConfig(
            telegram_user_id=self.telegram_user_id,
            region=self.region,
            **SearchCriteria.model_validate(self).model_dump(),
        )


class SearchRun(Base):
    """One execution of a search, tracked so it can run in the background (a real
    search takes minutes - far longer than an HTTP request should stay open).
    Created together with its SearchConfig on POST /searches; the live stage text
    is kept in memory by app/services/runs.py, only the outcome is persisted."""

    __tablename__ = "search_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    search_config_id: Mapped[int] = mapped_column(ForeignKey("search_configs.id"))
    region: Mapped[str] = mapped_column(String(50))
    # running | done | failed | cancelled
    status: Mapped[str] = mapped_column(String(20), default="running")
    new_listings_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    # Where the candidates went (see services/funnel.py): data, rendered in the reader's language.
    # funnel_summary is the older, plain-text form - rows written before it was structured only have that.
    funnel: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    funnel_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UserSetting(Base):
    """Per-person preferences (the language, so far), shared by the bot and the web UI. A person
    without a row has not chosen anything yet."""

    __tablename__ = "user_settings"

    telegram_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    language: Mapped[str | None] = mapped_column(String(16), nullable=True)


class ListingDetail(Base):
    """What a source's own page for one listing said (ss.ge: amenity flags, renovation state, the
    lister's map pin), kept across searches. A listing's facts do not depend on who searches or with
    which filters, so this is shared by everyone; entries older than settings.detail_cache_days are
    ignored and overwritten."""

    __tablename__ = "listing_details"

    source: Mapped[str] = mapped_column(String(20), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GeocodeCache(Base):
    """Yandex geocoding results, kept across searches. Addresses are looked up for every
    candidate a scan evaluates (to skip those that cannot be within commute range before
    paying for their detail page), and rejected candidates come back on every search - without
    this the free quota would be burnt re-asking the same questions. A row with NULL coordinates
    is a cached "no usable match" (re-asked after a while); request failures are never cached."""

    __tablename__ = "geocode_cache"

    address_key: Mapped[str] = mapped_column(Text, primary_key=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    resolved_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str | None] = mapped_column(String(40), nullable=True)
    precision: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
