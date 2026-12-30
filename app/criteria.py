from pydantic import BaseModel, ConfigDict


class CommutePoint(BaseModel):
    address: str
    # OpenRouteService profile name, not a display label - "foot-walking", "cycling-regular" or
    # "driving-car" (get_commute_minutes() passes it straight through).
    travel_mode: str = "foot-walking"
    max_minutes: int


class SearchCriteria(BaseModel):
    """What a search asks for - the ONE place the list of filters is defined.

    Everything else derives from it or is checked against it: the API input (SearchCreate) and
    output (SearchConfigOut) inherit from it, rerun_search clones a search from it, the scrapers
    take it whole instead of a dozen parameters, and tests/test_search_criteria.py fails when a
    field here has no SearchConfig column. Adding a filter means: a field here, a column in
    db/models.py (+ an ALTER in db/session.py), the scraper logic that applies it, and the UI.
    """

    model_config = ConfigDict(from_attributes=True, frozen=True)

    price_max: int | None = None
    # rooms and district are each an OR - "any of these room counts" / "any of these districts".
    rooms: list[int] | None = None
    district: list[str] | None = None

    # Amenities. Sources check what they can state reliably: ss.ge covers all of them, Cian the
    # ones its API filters on, the Telegram channels only a few (free text proves little).
    require_new_renovation: bool = False
    require_internet: bool = False
    require_washing_machine: bool = False
    require_tv: bool = False
    require_balcony: bool = False
    # Only ss.ge Tbilisi acts on it (its structured `heating` flag); every other scraper accepts and
    # ignores it. Off by default for API callers; the bot/frontend pre-select it for Tbilisi.
    require_central_heating: bool = False

    # Two independent thresholds on the same text, not one filter with a
    # moved goalpost: exclude_year_lease is >= 12 months or "год"/"долгосрочн" wording,
    # exclude_long_term_lease the stricter >= 6 months (text_heuristics). Scrapers apply both BEFORE
    # counting a candidate toward max_results, not only the pipeline afterwards - otherwise a scan
    # can fill its budget with long-term-only matches before reaching a real short-term one.
    exclude_year_lease: bool = True
    exclude_long_term_lease: bool = False

    # Same freshness cutoff the pipeline applies to every source; handed to scrapers too so they
    # can stop early (a Telegram channel is chronological) or skip a stale candidate before paying
    # for its detail page.
    max_listing_age_days: int | None = None

    # A listing must pass ALL of them. Applied by the pipeline (and, as a pre-filter, by scrapers
    # through scan_context) - scrapers never read this field directly.
    commute_points: list[CommutePoint] = []
