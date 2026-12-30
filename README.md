# rent_search_bot

A rental-listing aggregator with pluggable sources (**Tbilisi, Batumi and Moscow** are included).
It reads several sources per city, de-duplicates and scores the listings, optionally filters them by travel
time to places you care about (walking / cycling / driving), and shows the result in a
Telegram bot and a small web UI with a map. The bot and the web UI speak English and Russian
(each person chooses; more languages are one file each - see [Languages](#languages)).

![A finished search on demo data: what was found, what was dropped and why, and which source gave up](docs/results.png)

> You run your own instance with your own API keys - there is no hosted service. The bot
> answers its admin (`TELEGRAM_ADMIN_ID`) and anyone you add to `TELEGRAM_ALLOWED_IDS`; see
> [Several users](#several-users). Scrapers depend on third-party sites that change without
> notice - see [Notes on scraping](#notes-on-scraping).

> **For personal use.** This is a non-commercial project for finding a flat for yourself. The sites and
> channels have their own terms: whoever runs it is responsible for following them. The repository
> contains no collected listings; the ones in the tests and the demo are invented.

## Try it without any keys

```bash
docker compose -f docker-compose.demo.yml up --build
```

The backend prints a login link; open it and press the search button. The demo runs the real pipeline
(filters, de-duplication, scoring, funnel line, warnings) over a dozen invented listings in
`app/scrapers/demo.py` - no Telegram, no API keys, no requests to any listing site. One of its three
sources is made to fail halfway, to show how a partial result is reported. Travel-time filters and
the map need keys and are not part of the demo.

## What it does

- **Sources** (`app/scrapers/registry.py`): ss.ge + two Telegram channels for Tbilisi
  and Batumi, Cian for Moscow.
- **Filters**: price, rooms (several at once), district, amenities (renovation, internet,
  washing machine, TV, balcony, central heating), lease length, listing age, and any number
  of **commute points** ("must be <= 10 min by bike from X *and* <= 30 min on foot from Y").
  Amenity filters are applied per source, as far as the source states them reliably: ss.ge
  and Cian cover most of them, the Telegram channels check only a few (free text proves
  little), and central heating is ss.ge-Tbilisi only.
- **Pipeline** (`app/services/pipeline.py`): scrape every source -> drop stale / long-lease
  / already-known / duplicate listings (geo + area + price tolerance) -> geocode
  (Yandex, cached in Postgres) -> batched travel-time matrix (OpenRouteService) -> hard
  commute filter -> score -> persist. With commute points, scrapers first drop every candidate
  that is farther away in a straight line than the time limit allows - before spending a slot of
  the results cap on it.
- **Visibility**: after every search you get a funnel line ("found 81, new 9; dropped:
  duplicates 4, too far 50, ...") and a warning for any source that failed or gave up
  halfway, instead of a silently smaller result list.
- **UI**: `/search` wizard in Telegram (searches run in the background with live progress and a
  cancel button), paginated `/top`, `/history` with
  re-run, `/map`; plus a single-file web frontend (MapLibre + MapTiler) opened through a
  signed login link from `/web`.

## Architecture

```
Telegram bot (aiogram)  --HTTP-->  FastAPI backend  -->  Postgres
Web UI (one HTML file)  --HTTP-->  (all business logic)
                                       |-- scrapers/   one file per source, common BaseScraper
                                       `-- services/   pipeline, geocoding, dedup, scoring
```

The bot is a thin client: everything lives in the backend (`app/backend`, `app/services`,
`app/scrapers`, `app/db`). Observability goes through [Logfire](https://logfire.pydantic.dev)
(optional): one span per scraped source and per commute point, plus a `search funnel`
record per run.

## Setup

Requirements: Docker (with Compose). [uv](https://docs.astral.sh/uv/) (Python 3.11+) is only needed
for the one-time Telegram login below and for development.

```bash
cp .env.example .env      # then fill it in, see below
docker compose up -d --build
```

That starts the **development** setup (see [Development and deployment](#development-and-deployment)).
On a server use `docker compose -f docker-compose.yml up -d --build` instead.

| Variable | Needed for |
|---|---|
| `BOT_TOKEN`, `TELEGRAM_ADMIN_ID` | the bot (from @BotFather; your numeric Telegram id - this user may always use it) |
| `TELEGRAM_ALLOWED_IDS` | optional; more Telegram ids (comma-separated) who may use the bot and web UI |
| `MAX_CONCURRENT_SEARCHES` | optional; searches running at once, the rest queue (default 1) |
| `BACKEND_API_KEY` | bot -> backend auth and signing of web login links (`openssl rand -hex 32`) |
| `YANDEX_GEOCODER_API_KEY` | address -> coordinates (without it commute filtering cannot work) |
| `OPENROUTESERVICE_API_KEY` | travel-time matrix (free tier is enough) |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | reading the Telegram channel sources (my.telegram.org) |
| `MAPTILER_API_KEY` | map tiles (optional; the map is disabled without it) |
| `LOGFIRE_TOKEN` | hosted dashboard (optional; logs go to the console without it) |
| `POSTGRES_PASSWORD`, `BACKEND_BIND` | optional; set the password **before** the first `up`. The database and backend listen on `127.0.0.1` unless you set `BACKEND_BIND=0.0.0.0` |

The Telegram channel scrapers need a one-time interactive userbot login (your own phone
number, not the bot token):

```bash
uv run python -c "
from telethon.sync import TelegramClient
from app.config import settings
from app.paths import data_path
TelegramClient(str(data_path('rent_bot_userbot')), settings.telegram_api_id, settings.telegram_api_hash).start()
"
```

The session file is a login to your Telegram account: it is git-ignored, kept out of the Docker image
(`.dockerignore`) and lives in `app/scrapers/` (development, through the bind mount) or in `./data/`
(production, where the compose file sets `DATA_DIR=/data`; run the snippet above with
`DATA_DIR=./data` in front). Without `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` the Telegram sources fail
and every search reports that source as unavailable; ss.ge / Cian keep working.

Bot commands: `/search` (wizard), `/top` (ranked results, paginated), `/history` (past searches, re-run),
`/map`, `/clear` (delete stored listings of one region), `/web` (login link for the web UI,
served at `http://localhost:8001`).

## Development and deployment

Two compose files:

- `docker-compose.yml` is what you run on a server: the code is baked into the image (runtime
  dependencies only, no reloader), the database is not published, the services wait for each other's
  healthchecks (`GET /healthz` on the backend), state lives in the `db_data` volume and `./data`.
  Use `docker compose -f docker-compose.yml up -d --build`, set `POSTGRES_PASSWORD` first, and put a
  reverse proxy in front of `127.0.0.1:8001` (or set `BACKEND_BIND`) to reach the web UI remotely.
- `docker-compose.override.yml` is loaded automatically by a plain `docker compose up` and turns that
  into a development setup: the source is bind-mounted, both services run under `watchfiles` so edits
  reload them, and Postgres is published on loopback for the tests.

```bash
uv sync                    # Python 3.11+
uv run ruff check .
uv run pytest -q
```

The tests that exercise persistence create a throwaway `<database>_test` next to the database in
`DATABASE_URL` (the dev compose publishes it on `127.0.0.1:5432`) and are skipped when no Postgres is
reachable. CI (`.github/workflows/ci.yml`) runs lint and tests on Python 3.11 and 3.13 against a
Postgres service - there the skip is an error - and builds the production image.

Schema changes are idempotent `ALTER TABLE ... IF NOT EXISTS` statements in
`init_db()` (`app/db/session.py`) - there is no Alembic; `tests/test_init_db.py` runs it on a
fresh, an old and an already-migrated database. The background of the less obvious decisions (and the
bugs behind them) is in comments next to the code.

### Adding a source

One file in `app/scrapers/`: a `BaseScraper` subclass whose `search(criteria, max_results)` returns
`RawListing`s, plus a line in `app/scrapers/registry.py`. `app/scrapers/demo.py` is the smallest example.

## Languages

Everyone has their own language: the one they chose (`/language` in the bot, the picker on the web
page - the two share it), else the language of their Telegram app / browser, else `DEFAULT_LANGUAGE`
(`en`). Today: English and Russian. What is translated: every text of the bot and the web page, and
the texts the backend writes - progress ("Searching…"), warnings, the "found 81, new 9; dropped: ..."
line, why a scan stopped - which are stored as data and put into words when somebody looks, so an old
result can be read in a new language. What is not: the listings themselves (titles, addresses and
descriptions come from the sources, mostly in Russian), district names (they are the sources' own
identifiers), and the command descriptions in Telegram's menu (set in @BotFather).

### Adding a language

A language is one file, `app/i18n/locales/<code>.json`, no code changes:

```bash
uv run python -m scripts.i18n new pl "Polski"     # creates the file from the English texts
# translate the values in app/i18n/locales/pl.json, keeping the {placeholders}
uv run python -m scripts.i18n missing pl          # what is still English
uv run pytest tests/test_i18n.py                  # checks the file against English
```

A message is a string, or - when it depends on a number - an object with one form per plural category
of the language (Russian: one / few / many / other, English: one / other, Arabic has six; the
scaffold creates the right ones and the test insists on them). Anything not translated yet shows in
English, so a language can be added gradually. The picker lists every file in the folder.

## Several users

Access is a list: the admin plus `TELEGRAM_ALLOWED_IDS`. Everyone on it has their own searches,
history, stored listings, de-duplication pool and web login (`/web`); the API pins every request to
the caller's own id, and `tests/test_multi_user.py` checks over HTTP, on a real database, that one
user cannot read, cancel, re-run or clear another's data. Removing an id cuts off the bot **and**
that person's existing web login link (links last 30 days, access is re-checked on every request).
Everybody else is ignored by the bot.

What is shared, and what that means:

- **One userbot session, one outgoing IP.** Searches take turns on the Telegram session, and
  ss.ge / Cian are asked at most once per 2 s in total, however many searches run. Hence
  `MAX_CONCURRENT_SEARCHES` (default 1): parallel searches would only slow each other down and run
  into the time budget. A search that has to wait shows "В очереди: впереди поисков - N" as its stage
  and can be cancelled like any other; a user still has at most one search at a time.
- **API quotas** (Yandex geocoding, OpenRouteService) are yours, so a user's searches spend your
  allowance. Geocoded addresses are cached for everybody (an address is not personal data).
- **One backend process.** The live state of running searches is kept in memory; do not start
  several uvicorn workers.

## Notes on scraping

ss.ge sits behind Cloudflare (requests occasionally hang, hence retries and partial-result
warnings); Cian is queried through an undocumented internal JSON API. Both have terms of
service of their own. The scrapers are deliberately low-volume (a cross-process rate limit,
bounded scans) and meant for personal use - check a site's terms before pointing this at it
and don't run it as a service. Site behaviour changes silently (ss.ge once changed what its
`rooms` parameter means), which is why scans sanity-check what they get and report problems
(a Cloudflare or captcha page, a changed payload, most detail pages unreadable, a geocoder or
routing outage) instead of quietly returning less data.

Cian in particular may answer a client it distrusts with a captcha page; a search then reports
"Cian showed a captcha" for that source. To see which outside services work right now:

```bash
uv run python -m scripts.check_sources            # or: --only ss_ge,cian,yandex,ors,telegram
```

It makes a few real requests (about two per site) and checks the *shape* of each answer - run it
when results look off or before a long search, not in a loop.

## Known limitations

- A search is slow (4-6 minutes per round with commute filtering, measured; bounded by the time budget): the ss.ge politeness
  limit is one request per 2 s and a scan reads up to 20 result pages. It
  runs as a background job (progress, cancel, one at a time per user, a queue across users), but a
  backend restart - including a `watchfiles` reload in the dev compose - aborts a run in flight.
- Scans have caps (`SCRAPE_MAX_RESULTS_*`, ss.ge pages, Telegram message count). They count
  only *new* listings (already stored ones pass through at no cost), the funnel
  line names whichever cap cut a scan short, and depth is adaptive: while fewer than
  `TARGET_RESULTS` new listings survived the filters and a source hit its new-listings cap,
  another round digs deeper for just that source (`MAX_SEARCH_ROUNDS`). `MAX_SEARCH_SECONDS` (default
  600) is the time budget of the whole search: scans stop between pages once it is spent.
  Telegram channels cannot go deeper than their message limit, so for them it is only reported.
- ss.ge applies the renovation and amenity filters itself, so a scan reads result pages only: no
  request per candidate. A listing's own page is read once (cached for `DETAIL_CACHE_DAYS`, default
  14) to label the renovation of listings that make it into the results, plus one check page per scan
  that confirms the site really honoured the filters. Server-side, "internet" no longer also accepts
  listings that only tick "Wi-Fi" (every one seen also ticked internet).
- When the geocoder cannot resolve a listing's address (in one measured search, about half of the
  candidates reaching the final commute filter), ss.ge listings fall back to the lister's own map
  pin from their page and are shown marked "по булавке": pins differ from the geocoder by 0.5-3 km, so
  such a position is approximate. Not used while the geocoder itself is failing. Listings of other
  sources with an unresolvable address are still dropped under a commute filter.
- Tests cover parsing, filters, dedup, scoring, the scan loops (against fake sessions) and the
  search pipeline's persistence (`tests/test_pipeline_core.py`, against a throwaway database
  created next to yours and dropped afterwards; skipped when no Postgres is reachable). They never
  call the live sites, Yandex or OpenRouteService, so a change in those is only caught by a real run.

## How it was built

Written with an AI coding assistant (Claude Code). The idea, the requirements, the design decisions
and checking the result are mine.

## License

MIT, see [LICENSE](LICENSE). It covers this code, not the content of the sites and channels it reads.
