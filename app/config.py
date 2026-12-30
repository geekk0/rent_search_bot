from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    bot_token: str
    database_url: str
    telegram_admin_id: int
    # More Telegram user ids allowed to use the bot and the web UI, comma-separated (see app/access.py).
    telegram_allowed_ids: str = ""
    # How many searches may run at the same time; the rest wait in a queue. Searches share the sites'
    # request-rate limits and the one Telegram session, so running them in parallel mostly makes each
    # one slower (and hit its time budget) rather than finishing sooner.
    max_concurrent_searches: int = 1
    yandex_geocoder_api_key: str = ""
    openrouteservice_api_key: str = ""
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    scrape_max_results_per_source: int = 10
    # Used instead of the above when a search has commute_points set. Same
    # starvation shape as exclude_year_lease (see text_heuristics.py), but
    # commute can't be checked scraper-side the same way (needs geocoding +
    # a batched distance-matrix call, not a per-candidate text check) - so
    # each scraper's own max_results cap is still blind to location, and a
    # source easily satisfies price/rooms/amenities within its first 10 scan
    # hits while none of those happen to be near the commute points, even
    # though plenty of nearby matches exist further down the same scan.
    # Confirmed live 2026-09-22 on tbilisi_rent_ge: capped at 10, only 1
    # passed a 2-point commute filter; scanning 40 candidates surfaced 5.
    scrape_max_results_with_commute_filter: int = 40
    # Adaptive depth (see pipeline.run_search): while fewer than `target_results` NEW listings
    # survived the filters and some source's scan was cut short by its new-listings budget,
    # run another round for those sources - at most `max_search_rounds` rounds. `max_search_seconds`
    # is the time budget of the WHOLE search: scans stop between pages once it is spent.
    target_results: int = 10
    max_search_rounds: int = 3
    max_search_seconds: int = 600
    # Internal Docker Compose DNS name - only resolves inside the compose
    # network, only ever used for bot -> backend calls.
    backend_url: str = "http://backend:8000"
    # What a real browser can actually reach - baked into the login links
    # /web sends. "localhost" is right while everything runs on this one
    # machine; would need to become a LAN IP or real domain to use the
    # frontend from a phone.
    public_backend_url: str = "http://localhost:8001"
    # Required, no default - the backend listens on a host-mapped port
    # (docker-compose.yml's `ports: 8001:8000`), so anything else on the same
    # machine/LAN could otherwise hit these endpoints. Used two ways: as the
    # bot's own trusted service credential (X-API-Key, lets it act as any
    # telegram_user_id explicitly), and as the HMAC signing secret for the
    # per-user login tokens /web issues (app/backend/auth.py) - one secret,
    # two roles, both scoped to this being a single trusted deployment.
    backend_api_key: str
    # Free key from cloud.maptiler.com - vector map tiles with Russian labels
    # (the plain OSM raster tiles used before only render local-language
    # labels, Georgian here, with no way to switch it - see map_html.py).
    # Optional (empty default) so a fresh setup without one degrades to a
    # text notice instead of crashing the whole app.
    maptiler_api_key: str = ""
    # How long what a listing's own page said (amenities, renovation state) is trusted before it is
    # fetched again - see app/services/detail_cache.py.
    detail_cache_days: int = 14
    # Language of people who have not chosen one and whose Telegram/browser language is not available
    # (a code of a file in app/i18n/locales/).
    default_language: str = "en"
    # Offline demo: invented listings instead of the real sources, no API keys needed (app/demo.py).
    demo_mode: bool = False
    # Where the Telegram session and the scrapers' rate-limit files are kept - see app/paths.py.
    # Empty = next to the scraper modules.
    data_dir: str = ""


settings = Settings()
