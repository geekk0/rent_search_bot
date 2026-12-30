import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, select

from app.backend.auth import create_login_token
from app import i18n
from app.backend.deps import Identity, resolve_identity, resolve_uid
from app.backend.language import use_request_language
from app.backend.schemas import (
    CatalogOut,
    GeocodeCheckResponse,
    LanguageChoice,
    LanguageOut,
    MeOut,
    ListingOut,
    LoginLinkRequest,
    LoginLinkResponse,
    MapResponse,
    MetaResponse,
    RerunRequest,
    SearchConfigOut,
    SearchCreate,
    RunOut,
)
from app.config import settings
from app.db.models import Listing, PriceHistory, SearchConfig, SearchRun, UserSetting
from app.db.session import async_session
from app.scrapers.registry import KNOWN_DISTRICTS, REGION_CURRENCY, RESOURCE_SETS
from app.services.geocode import geocode_preview
from app.services.funnel import render_funnel
from app.services.map_html import build_map_html
from app.services import runs

router = APIRouter(dependencies=[Depends(use_request_language)])

_HISTORY_LIMIT_DEFAULT = 10
_TOP_LIMIT_DEFAULT = 10


@router.post("/auth/login-link", response_model=LoginLinkResponse)
async def create_login_link(body: LoginLinkRequest, identity: Identity = Depends(resolve_identity)) -> LoginLinkResponse:
    # Only the bot itself can mint a login link for someone - it's the only
    # party that actually knows who's on the other end of a Telegram chat.
    if not identity.trusted:
        raise HTTPException(status_code=403, detail="only the bot can issue login links")
    return LoginLinkResponse(token=create_login_token(body.telegram_user_id))


@router.get("/languages", response_model=list[LanguageOut])
async def get_languages() -> list[LanguageOut]:
    return [LanguageOut(code=language.code, name=language.name) for language in i18n.available_languages()]


@router.get("/i18n/{code}", response_model=CatalogOut)
async def get_catalog(code: str) -> CatalogOut:
    """The texts the web UI shows itself (keys starting with "web."), in `code` with the default
    language filling any gaps - so the page needs one request and no translation logic of its own."""
    if code not in i18n.language_codes():
        raise HTTPException(status_code=404, detail="unknown language")
    keys = {key for lang_code in i18n.language_codes() for key in i18n.catalog(lang_code) if key.startswith("web.")}
    messages = {}
    for key in sorted(keys):
        for candidate in (code, i18n.default_language(), "en"):
            if key in i18n.catalog(candidate):
                messages[key] = i18n.catalog(candidate)[key]
                break
    return CatalogOut(language=code, plural_rules=sorted(i18n.plural_categories(code)), messages=messages)


@router.get("/me", response_model=MeOut)
async def get_me(telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)) -> MeOut:
    uid = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        row = await session.get(UserSetting, uid)
    chosen = row.language if row else None
    return MeOut(telegram_user_id=uid, language=chosen, effective_language=i18n.pick_language(chosen, i18n.current_language.get()))


@router.put("/me/language", response_model=MeOut)
async def set_language(body: LanguageChoice, identity: Identity = Depends(resolve_identity)) -> MeOut:
    uid = resolve_uid(identity, body.telegram_user_id)
    if body.language not in i18n.language_codes():
        raise HTTPException(status_code=422, detail=f"unknown language {body.language!r}")
    async with async_session() as session:
        await session.merge(UserSetting(telegram_user_id=uid, language=body.language))
        await session.commit()
    return MeOut(telegram_user_id=uid, language=body.language, effective_language=body.language)


@router.get("/meta", response_model=MetaResponse)
async def get_meta(identity: Identity = Depends(resolve_identity)) -> MetaResponse:
    return MetaResponse(regions=list(RESOURCE_SETS), districts=KNOWN_DISTRICTS, currency=REGION_CURRENCY)


@router.get("/geocode/check", response_model=GeocodeCheckResponse)
async def check_geocode(address: str, identity: Identity = Depends(resolve_identity)) -> GeocodeCheckResponse:
    # Lets a commute point's address be validated before a search actually runs -
    # same geocoder call the pipeline itself would make, so "found" here means the
    # real search will find it too, not a separate/looser check.
    result = await geocode_preview(address)
    if result is None:
        return GeocodeCheckResponse(found=False)
    return GeocodeCheckResponse(found=True, resolved_address=result["text"])


def _run_out(run: SearchRun) -> RunOut:
    """A run for the API, with every text it carries rendered in the reader's language: the stored
    warnings, funnel and error are data (or text from before they were), the stage is live."""
    lang = i18n.current_language.get()
    stage = runs.current_stage(run.id) if run.status == "running" else None
    funnel = render_funnel(run.funnel, lang) if run.funnel else i18n.render(run.funnel_summary, lang)
    return RunOut(
        id=run.id,
        search_config_id=run.search_config_id,
        region=run.region,
        status=run.status,
        stage=i18n.render(stage, lang),
        new_listings_count=run.new_listings_count,
        source_warnings=[i18n.render_text(warning, lang) for warning in run.source_warnings or []],
        funnel_summary=funnel,
        error=i18n.render(run.error, lang),
        created_at=run.created_at,
        finished_at=run.finished_at,
    )


async def _start(telegram_user_id: int, create_config) -> RunOut:
    try:
        run_id = await runs.start_run(telegram_user_id, create_config)
    except runs.RunAlreadyActive as exc:
        raise HTTPException(
            status_code=409, detail={"message": "a search is already running", "run_id": exc.run_id}
        ) from exc
    async with async_session() as session:
        return _run_out(await session.get(SearchRun, run_id))


@router.post("/searches", response_model=RunOut)
async def create_search(body: SearchCreate, identity: Identity = Depends(resolve_identity)) -> RunOut:
    telegram_user_id = resolve_uid(identity, body.telegram_user_id)

    async def create_config() -> SearchConfig:
        async with async_session() as session:
            config = SearchConfig(**{**body.model_dump(), "telegram_user_id": telegram_user_id})
            session.add(config)
            await session.commit()
            await session.refresh(config)
            return config

    return await _start(telegram_user_id, create_config)


@router.get("/runs/active", response_model=RunOut | None)
async def get_active_run(
    telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)
) -> RunOut | None:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    run_id = runs.active_run_id(telegram_user_id)
    if run_id is None:
        return None
    async with async_session() as session:
        return _run_out(await session.get(SearchRun, run_id))


async def _owned_run(session, run_id: int, telegram_user_id: int) -> SearchRun:
    run = await session.get(SearchRun, run_id)
    if run is None or run.telegram_user_id != telegram_user_id:
        raise HTTPException(status_code=404, detail="not found")
    return run


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(
    run_id: int, telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)
) -> RunOut:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        return _run_out(await _owned_run(session, run_id, telegram_user_id))


@router.post("/runs/{run_id}/cancel", response_model=RunOut)
async def cancel_run(
    run_id: int, telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)
) -> RunOut:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        await _owned_run(session, run_id, telegram_user_id)
    runs.cancel_run(run_id, telegram_user_id)
    # The task finishes writing its own final status a moment after cancel(); wait for
    # it so the response already says "cancelled" instead of a stale "running".
    for _ in range(50):
        async with async_session() as session:
            run = await _owned_run(session, run_id, telegram_user_id)
            if run.status != "running":
                break
        await asyncio.sleep(0.1)
    return _run_out(run)


@router.get("/searches", response_model=list[SearchConfigOut])
async def list_searches(
    region: str,
    telegram_user_id: int | None = None,
    limit: int = _HISTORY_LIMIT_DEFAULT,
    identity: Identity = Depends(resolve_identity),
) -> list[SearchConfigOut]:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        result = await session.execute(
            select(SearchConfig)
            .where(SearchConfig.telegram_user_id == telegram_user_id, SearchConfig.region == region)
            .order_by(SearchConfig.created_at.desc())
            .limit(limit)
        )
        configs = result.scalars().all()
    return [SearchConfigOut.model_validate(config) for config in configs]


@router.post("/searches/{config_id}/rerun", response_model=RunOut)
async def rerun_search(config_id: int, body: RerunRequest, identity: Identity = Depends(resolve_identity)) -> RunOut:
    telegram_user_id = resolve_uid(identity, body.telegram_user_id)

    async def create_config() -> SearchConfig:
        async with async_session() as session:
            old_config = await session.get(SearchConfig, config_id)
            if old_config is None or old_config.telegram_user_id != telegram_user_id:
                raise HTTPException(status_code=404, detail="not found")

            new_config = old_config.clone()
            session.add(new_config)
            await session.commit()
            await session.refresh(new_config)
            return new_config

    return await _start(telegram_user_id, create_config)


@router.get("/listings", response_model=list[ListingOut])
async def list_listings(
    region: str,
    telegram_user_id: int | None = None,
    limit: int = _TOP_LIMIT_DEFAULT,
    offset: int = 0,
    identity: Identity = Depends(resolve_identity),
) -> list[ListingOut]:
    # Pagination - a caller gets "there might be
    # more" by comparing len(result) to the limit it sent, same convention as
    # everywhere else here (no separate total-count query, keeps this cheap).
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        result = await session.execute(
            select(Listing)
            .where(
                Listing.telegram_user_id == telegram_user_id,
                Listing.region == region,
                Listing.is_active.is_(True),
                Listing.canonical_listing_id.is_(None),
            )
            .order_by(Listing.score.desc())
            .offset(offset)
            .limit(limit)
        )
        listings = result.scalars().all()
    return [ListingOut.model_validate(listing) for listing in listings]


@router.delete("/listings")
async def clear_listings(
    region: str, telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)
) -> dict:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        own_listing_ids = select(Listing.id).where(
            Listing.telegram_user_id == telegram_user_id, Listing.region == region
        )
        await session.execute(delete(PriceHistory).where(PriceHistory.listing_id.in_(own_listing_ids)))
        await session.execute(
            delete(Listing).where(Listing.telegram_user_id == telegram_user_id, Listing.region == region)
        )
        await session.commit()
    return {"ok": True}


@router.get("/map", response_model=MapResponse)
async def get_map(
    region: str, telegram_user_id: int | None = None, identity: Identity = Depends(resolve_identity)
) -> MapResponse:
    telegram_user_id = resolve_uid(identity, telegram_user_id)
    async with async_session() as session:
        result = await session.execute(
            select(Listing)
            .where(
                Listing.telegram_user_id == telegram_user_id,
                Listing.region == region,
                Listing.is_active.is_(True),
                Listing.canonical_listing_id.is_(None),
            )
            .order_by(Listing.score.desc())
            .limit(_TOP_LIMIT_DEFAULT)
        )
        listings = result.scalars().all()

    currency = REGION_CURRENCY.get(region, "")
    points = [
        {
            "lat": listing.lat,
            "lon": listing.lon,
            "price": i18n.t(
                "msg.map.popup_price", price=f"{listing.price:,}", currency=currency, area=listing.area_m2, count=listing.rooms or 0
            ),
            "address": (listing.address_raw or "") + (i18n.t("msg.map.by_pin") if listing.coordinates_source == "pin" else ""),
            "url": listing.url,
        }
        for listing in listings
        if listing.lat is not None and listing.lon is not None
    ]
    skipped = len(listings) - len(points)

    html = build_map_html(
        title=i18n.t("msg.map.title", region=region), points=points, maptiler_key=settings.maptiler_api_key,
        lang=i18n.current_language.get() or i18n.default_language(),
    )
    return MapResponse(html=html, included_count=len(points), skipped_count=skipped)
