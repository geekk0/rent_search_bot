import asyncio
import html
import logging
import time
from typing import Awaitable

import httpx
from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.access import is_allowed
from app.bot.api_client import cancel_run, check_geocode, get_run, start_search
from app.bot.labels import AMENITY_KEYS, TRAVEL_MODES, amenity_label, travel_mode_label
from app.bot.states.search_form import SearchForm
from app.i18n import t
from app.scrapers.registry import RESOURCE_SETS, get_known_districts, get_region_currency
from app.services.exchange_rate import convert as convert_currency

_INPUT_CURRENCIES = ["$", "₽"]
_ROOM_OPTIONS = [1, 2, 3, 4, 5]

logger = logging.getLogger(__name__)

router = Router()


# One "❌ Отмена" row appended to every step's keyboard - so
# a mistake in the filters can be abandoned from wherever you are in the wizard,
# not just at the final Да/Нет confirmation. process_search_cancel below is
# registered against the whole SearchForm state group, not one specific state, so
# this same callback_data works no matter which step it's pressed from.
def _with_cancel(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    cancel = InlineKeyboardButton(text=t("bot.common.cancel_button"), callback_data="search_cancel")
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [cancel]])


def _region_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=region, callback_data=f"region:{region}")] for region in RESOURCE_SETS
    ]
    return _with_cancel(buttons)


def _travel_mode_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=travel_mode_label(mode), callback_data=f"travel_mode:{mode}")] for mode in TRAVEL_MODES
    ]
    return _with_cancel(buttons)


def _currency_keyboard() -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text=c, callback_data=f"price_currency:{c}")] for c in _INPUT_CURRENCIES]
    return _with_cancel(buttons)


def _rooms_keyboard(selected: list[int]) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(
            text=f"✅ {n}" if n in selected else str(n),
            callback_data=f"rooms_toggle:{n}",
        )
        for n in _ROOM_OPTIONS
    ]
    done_row = [InlineKeyboardButton(text=t("bot.common.done"), callback_data="rooms_done")]
    return _with_cancel([row, done_row])


# The amenity keys (labels.AMENITY_KEYS) match SearchConfig's require_* boolean columns (require_{key}).

# Only ss.ge Tbilisi can check it (its structured `heating` flag; the Telegram
# channels are deliberately not filtered on it) - elsewhere the filter would be
# accepted and silently ignored, so the option isn't offered at all. Pre-selected
# by default like every other amenity.
_CENTRAL_HEATING_REGIONS = {"tbilisi"}


def _amenity_options(region: str) -> list[str]:
    return [key for key in AMENITY_KEYS if key != "central_heating" or region in _CENTRAL_HEATING_REGIONS]


def _amenities_keyboard(selected: list[str], region: str) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for key in _amenity_options(region):
        label = amenity_label(key)
        text = f"✅ {label}" if key in selected else label
        row.append(InlineKeyboardButton(text=text, callback_data=f"amenity_toggle:{key}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text=t("bot.common.done"), callback_data="amenities_done")])
    return _with_cancel(buttons)


def _confirm_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=t("bot.common.yes"), callback_data="confirm:yes")],
        [InlineKeyboardButton(text=t("bot.common.no"), callback_data="confirm:no")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _lease_filters_keyboard(exclude_year: bool, exclude_long_term: bool) -> InlineKeyboardMarkup:
    # Two independent toggles, not one - a real
    # @tbilisi_rent_ge post said "Срок аренды: 9 месяцев+", which the >=12
    # "на год" filter alone doesn't catch, but someone fine with 9 months
    # shouldn't be forced into the stricter >6 cut either.
    year_label = ("✅ " if exclude_year else "") + t("bot.search.lease_year_button")
    long_term_label = ("✅ " if exclude_long_term else "") + t("bot.search.lease_long_button")
    buttons = [
        [InlineKeyboardButton(text=year_label, callback_data="exclude_year_lease_toggle")],
        [InlineKeyboardButton(text=long_term_label, callback_data="exclude_long_term_lease_toggle")],
        [InlineKeyboardButton(text=t("bot.common.done"), callback_data="lease_filters_done")],
    ]
    return _with_cancel(buttons)


def _commute_points_menu_text(points: list[dict]) -> str:
    if not points:
        return t("bot.search.commute_none")
    lines = [t("bot.search.commute_header")]
    for i, point in enumerate(points, start=1):
        lines.append(
            t(
                "bot.search.commute_line", n=i, address=html.escape(point["address"]), minutes=point["max_minutes"],
                mode=travel_mode_label(point["travel_mode"], inline=True),
            )
        )
    return "\n".join(lines)


def _commute_points_menu_keyboard(points: list[dict]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"✖ {i}. {point['address']}", callback_data=f"commute_point_remove:{i}")]
        for i, point in enumerate(points)
    ]
    buttons.append([InlineKeyboardButton(text=t("bot.search.commute_add"), callback_data="commute_point_add")])
    buttons.append([InlineKeyboardButton(text=t("bot.common.done"), callback_data="commute_points_done")])
    return _with_cancel(buttons)


def _district_keyboard(region: str, selected: list[str]) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for district in get_known_districts(region):
        text = f"✅ {district}" if district in selected else district
        row.append(InlineKeyboardButton(text=text, callback_data=f"district_toggle:{district}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text=t("bot.common.done"), callback_data="districts_done")])
    return _with_cancel(buttons)


@router.message(Command("search"))
async def cmd_search(message: Message, state: FSMContext) -> None:
    if not is_allowed(message.from_user.id if message.from_user else None):
        return

    # Clears any leftover state from a previous attempt that was abandoned rather
    # than explicitly cancelled (mid-wizard keys like rooms/districts would
    # otherwise silently carry over into this new attempt).
    await state.clear()
    await state.set_state(SearchForm.region)
    await message.answer(t("bot.common.region_prompt"), reply_markup=_region_keyboard())


@router.callback_query(StateFilter(SearchForm), F.data == "search_cancel")
async def process_search_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(t("bot.search.cancelled"))
    await callback.answer()


@router.callback_query(SearchForm.region, F.data.startswith("region:"))
async def process_region(callback: CallbackQuery, state: FSMContext) -> None:
    region = callback.data.removeprefix("region:")
    await state.update_data(region=region)
    await state.set_state(SearchForm.price_currency)
    await callback.message.edit_text(t("bot.common.region_chosen", region=region))
    await callback.message.answer(t("bot.search.currency_prompt"), reply_markup=_currency_keyboard())
    await callback.answer()


@router.callback_query(SearchForm.price_currency, F.data.startswith("price_currency:"))
async def process_price_currency_choice(callback: CallbackQuery, state: FSMContext) -> None:
    currency = callback.data.removeprefix("price_currency:")
    await state.update_data(price_currency=currency)
    await state.set_state(SearchForm.price_max)
    await callback.message.edit_text(t("bot.search.currency_chosen", currency=currency))
    await callback.message.answer(t("bot.search.price_prompt", currency=currency), reply_markup=_with_cancel([]))
    await callback.answer()


@router.message(SearchForm.price_max)
async def process_price_max(message: Message, state: FSMContext) -> None:
    await state.update_data(price_max=int(message.text))
    await state.update_data(rooms=[])
    await state.set_state(SearchForm.rooms)
    await message.answer(t("bot.search.rooms_prompt"), reply_markup=_rooms_keyboard([]))


@router.callback_query(SearchForm.rooms, F.data.startswith("rooms_toggle:"))
async def process_rooms_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    n = int(callback.data.removeprefix("rooms_toggle:"))
    data = await state.get_data()
    selected = set(data.get("rooms") or [])
    selected.symmetric_difference_update({n})
    selected_list = sorted(selected)
    await state.update_data(rooms=selected_list)
    await callback.message.edit_reply_markup(reply_markup=_rooms_keyboard(selected_list))
    await callback.answer()


@router.callback_query(SearchForm.rooms, F.data == "rooms_done")
async def process_rooms_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    rooms_list = data.get("rooms") or []
    await state.update_data(rooms=rooms_list or None, districts=[])
    await state.set_state(SearchForm.district)
    await callback.message.edit_text(t("bot.search.rooms_chosen", rooms=", ".join(map(str, rooms_list)) or t("bot.common.any")))
    await callback.message.answer(
        t("bot.search.district_prompt"),
        reply_markup=_district_keyboard(data["region"], []),
    )
    await callback.answer()


@router.callback_query(SearchForm.district, F.data.startswith("district_toggle:"))
async def process_district_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    district = callback.data.removeprefix("district_toggle:")
    data = await state.get_data()
    selected = set(data.get("districts") or [])
    selected.symmetric_difference_update({district})
    selected_list = sorted(selected)
    await state.update_data(districts=selected_list)
    await callback.message.edit_reply_markup(reply_markup=_district_keyboard(data["region"], selected_list))
    await callback.answer()


@router.callback_query(SearchForm.district, F.data == "districts_done")
async def process_districts_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    districts_list = data.get("districts") or []
    # Amenities default to all selected (not empty) - the most common use of this
    # step, so start from "uncheck what you don't need" instead of "check
    # everything every single search".
    default_amenities = _amenity_options(data["region"])
    await state.update_data(district=districts_list or None, amenities=default_amenities)
    await state.set_state(SearchForm.amenities)
    await callback.message.edit_text(
        t("bot.search.district_chosen", districts=html.escape(", ".join(districts_list)) or t("bot.common.any"))
    )
    await callback.message.answer(
        t("bot.search.amenities_prompt"),
        reply_markup=_amenities_keyboard(default_amenities, data["region"]),
    )
    await callback.answer()


@router.callback_query(SearchForm.amenities, F.data.startswith("amenity_toggle:"))
async def process_amenity_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.removeprefix("amenity_toggle:")
    data = await state.get_data()
    selected = set(data.get("amenities") or [])
    selected.symmetric_difference_update({key})
    selected_list = sorted(selected)
    await state.update_data(amenities=selected_list)
    await callback.message.edit_reply_markup(reply_markup=_amenities_keyboard(selected_list, data["region"]))
    await callback.answer()


@router.callback_query(SearchForm.amenities, F.data == "amenities_done")
async def process_amenities_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected = set(data.get("amenities") or [])
    labels = [amenity_label(key, inline=True) for key in AMENITY_KEYS if key in selected]
    # exclude_year_lease defaults to enabled - live
    # checks on both Batumi Telegram channels showed they're dominated by
    # year-long-only leases, so this is the far more common thing to want
    # filtered than not. exclude_long_term_lease defaults off -
    # it's a stricter, separate cut, not something existing
    # searches should suddenly start applying.
    await state.update_data(exclude_year_lease=True, exclude_long_term_lease=False)
    await state.set_state(SearchForm.lease_filters)
    await callback.message.edit_text(t("bot.search.amenities_chosen", amenities=", ".join(labels) or t("bot.common.any")))
    await callback.message.answer(
        t("bot.search.lease_prompt"),
        reply_markup=_lease_filters_keyboard(True, False),
    )
    await callback.answer()


@router.callback_query(SearchForm.lease_filters, F.data == "exclude_year_lease_toggle")
async def process_exclude_year_lease_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    new_value = not data.get("exclude_year_lease", True)
    await state.update_data(exclude_year_lease=new_value)
    await callback.message.edit_reply_markup(
        reply_markup=_lease_filters_keyboard(new_value, data.get("exclude_long_term_lease", False))
    )
    await callback.answer()


@router.callback_query(SearchForm.lease_filters, F.data == "exclude_long_term_lease_toggle")
async def process_exclude_long_term_lease_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    new_value = not data.get("exclude_long_term_lease", False)
    await state.update_data(exclude_long_term_lease=new_value)
    await callback.message.edit_reply_markup(
        reply_markup=_lease_filters_keyboard(data.get("exclude_year_lease", True), new_value)
    )
    await callback.answer()


@router.callback_query(SearchForm.lease_filters, F.data == "lease_filters_done")
async def process_lease_filters_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    exclude_year_lease = data.get("exclude_year_lease", True)
    exclude_long_term_lease = data.get("exclude_long_term_lease", False)
    await state.update_data(commute_points=[])
    await state.set_state(SearchForm.commute_points_menu)
    summary_bits = []
    if exclude_year_lease:
        summary_bits.append(t("bot.search.lease_summary_year"))
    if exclude_long_term_lease:
        summary_bits.append(t("bot.search.lease_summary_long"))
    await callback.message.edit_text(
        t("bot.search.lease_summary", summary=", ".join(summary_bits) or t("bot.search.lease_summary_none"))
    )
    await callback.message.answer(_commute_points_menu_text([]), reply_markup=_commute_points_menu_keyboard([]))
    await callback.answer()


@router.callback_query(SearchForm.commute_points_menu, F.data == "commute_point_add")
async def process_commute_point_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SearchForm.commute_point_address)
    await callback.message.answer(t("bot.search.commute_address_prompt"), reply_markup=_with_cancel([]))
    await callback.answer()


@router.callback_query(SearchForm.commute_points_menu, F.data.startswith("commute_point_remove:"))
async def process_commute_point_remove(callback: CallbackQuery, state: FSMContext) -> None:
    index = int(callback.data.removeprefix("commute_point_remove:"))
    data = await state.get_data()
    points = list(data.get("commute_points") or [])
    if 0 <= index < len(points):
        points.pop(index)
    await state.update_data(commute_points=points)
    await callback.message.edit_text(_commute_points_menu_text(points), reply_markup=_commute_points_menu_keyboard(points))
    await callback.answer()


@router.callback_query(SearchForm.commute_points_menu, F.data == "commute_points_done")
async def process_commute_points_done(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SearchForm.max_listing_age_days)
    await callback.message.edit_text(t("bot.search.commute_saved"))
    await callback.message.answer(t("bot.search.age_prompt"), reply_markup=_with_cancel([]))
    await callback.answer()


@router.message(SearchForm.commute_point_address)
async def process_commute_point_address(message: Message, state: FSMContext) -> None:
    address = message.text.strip()
    await state.update_data(_pending_commute_address=address)
    await state.set_state(SearchForm.commute_point_travel_mode)

    # Validates against the same geocoder the search pipeline itself calls, so
    # "найден" here means the real search will actually resolve this point too -
    # not blocking (per the same "unknown never excludes" reasoning as the
    # pipeline's own commute filter), just letting the user catch a bad address
    # before running a full search instead of after.
    try:
        result = await check_geocode(address)
    except httpx.HTTPError:
        result = None
    if result is None:
        validation_line = t("bot.search.geocode_unchecked") + "\n"
    elif result["found"]:
        validation_line = f"✅ {html.escape(result['resolved_address'])}\n"
    else:
        validation_line = t("bot.search.geocode_not_found") + "\n"

    await message.answer(
        f"{validation_line}{t('bot.search.travel_mode_prompt')}", reply_markup=_travel_mode_keyboard()
    )


@router.callback_query(SearchForm.commute_point_travel_mode, F.data.startswith("travel_mode:"))
async def process_commute_point_travel_mode(callback: CallbackQuery, state: FSMContext) -> None:
    travel_mode = callback.data.removeprefix("travel_mode:")
    await state.update_data(_pending_commute_travel_mode=travel_mode)
    await state.set_state(SearchForm.commute_point_max_minutes)
    await callback.message.edit_text(t("bot.search.travel_mode_chosen", mode=travel_mode_label(travel_mode, inline=True)))
    await callback.message.answer(t("bot.search.max_minutes_prompt"), reply_markup=_with_cancel([]))
    await callback.answer()


@router.message(SearchForm.commute_point_max_minutes)
async def process_commute_point_max_minutes(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    points = list(data.get("commute_points") or [])
    points.append(
        {
            "address": data["_pending_commute_address"],
            "travel_mode": data["_pending_commute_travel_mode"],
            "max_minutes": int(message.text),
        }
    )
    await state.update_data(commute_points=points, _pending_commute_address=None, _pending_commute_travel_mode=None)
    await state.set_state(SearchForm.commute_points_menu)
    await message.answer(_commute_points_menu_text(points), reply_markup=_commute_points_menu_keyboard(points))


@router.message(SearchForm.max_listing_age_days)
async def process_max_listing_age_days(message: Message, state: FSMContext) -> None:
    max_age = int(message.text)
    await state.update_data(max_listing_age_days=max_age or None)

    data = await state.get_data()
    anything = t("bot.common.any")
    rooms_summary = ", ".join(map(str, data.get("rooms") or [])) or anything
    district_summary = html.escape(", ".join(data.get("district") or [])) or anything
    amenity_keys = set(data.get("amenities") or [])
    amenities_summary = ", ".join(amenity_label(key, inline=True) for key in AMENITY_KEYS if key in amenity_keys) or anything
    commute_points = data.get("commute_points") or []
    commute_summary = _commute_points_menu_text(commute_points) if commute_points else anything
    yes, no_preference = t("bot.summary.yes"), t("bot.summary.no_preference")
    age = data.get("max_listing_age_days")
    summary = (
        f"{t('bot.summary.region', region=data['region'])}\n"
        f"{t('bot.summary.price', price=data.get('price_max', 0), currency=data['price_currency'])}\n"
        f"{t('bot.summary.rooms', rooms=rooms_summary)}\n"
        f"{t('bot.summary.districts', districts=district_summary)}\n"
        f"{t('bot.summary.amenities', amenities=amenities_summary)}\n"
        f"{t('bot.summary.exclude_year', value=yes if data.get('exclude_year_lease') else no_preference)}\n"
        f"{t('bot.summary.exclude_long', value=yes if data.get('exclude_long_term_lease') else no_preference)}\n"
        f"{t('bot.summary.commute', commute=commute_summary)}\n"
        f"{t('bot.summary.age', age=t('bot.summary.age_days', count=age) if age else anything)}\n\n"
        f"{t('bot.search.confirm_prompt')}"
    )
    await state.set_state(SearchForm.confirm)
    await message.answer(summary, reply_markup=_confirm_keyboard())


@router.callback_query(SearchForm.confirm, F.data == "confirm:yes")
async def process_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()

    region_currency = get_region_currency(data["region"])
    input_currency = data["price_currency"]
    price_max = data.get("price_max") or None
    if price_max is not None:
        price_max = await convert_currency(price_max, input_currency, region_currency)

    amenity_keys = set(data.get("amenities") or [])

    payload = {
        "telegram_user_id": callback.from_user.id,
        "region": data["region"],
        "price_max": price_max,
        "rooms": data.get("rooms"),
        "district": data.get("district"),
        "require_new_renovation": "new_renovation" in amenity_keys,
        "require_internet": "internet" in amenity_keys,
        "require_washing_machine": "washing_machine" in amenity_keys,
        "require_tv": "tv" in amenity_keys,
        "require_balcony": "balcony" in amenity_keys,
        "require_central_heating": "central_heating" in amenity_keys,
        "exclude_year_lease": data.get("exclude_year_lease") or False,
        "exclude_long_term_lease": data.get("exclude_long_term_lease") or False,
        "commute_points": data.get("commute_points") or [],
        "max_listing_age_days": data.get("max_listing_age_days"),
    }

    await callback.message.edit_text(t("bot.search.started"))
    if input_currency != region_currency:
        await callback.message.answer(t("bot.search.price_in_region_currency", price=price_max or 0, currency=region_currency))
    await callback.answer()
    asyncio.create_task(run_search_and_notify(start_search(payload), callback.message, callback.from_user.id))


_POLL_INTERVAL_SECONDS = 3
_PROGRESS_EDIT_INTERVAL_SECONDS = 6
_MAX_CONSECUTIVE_POLL_FAILURES = 10  # ~30 s of backend trouble before giving up on watching


def _cancel_run_keyboard(run_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("bot.run.cancel_button"), callback_data=f"run_cancel:{run_id}")]]
    )


def _progress_text(stage: str | None, started: float) -> str:
    minutes, seconds = divmod(int(time.monotonic() - started), 60)
    stage_line = f"\n{html.escape(stage)}" if stage else ""
    return t("bot.run.progress", time=f"{minutes}:{seconds:02d}") + stage_line


async def _edit_quietly(message: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        pass  # "message is not modified" / message gone - progress display is best-effort


async def run_search_and_notify(start_call: Awaitable[dict], message: Message, telegram_user_id: int) -> None:
    """Runs off the request/response cycle so the bot stays responsive while it works.

    A search is a background run on the backend (minutes long - far past any sane HTTP
    timeout): start_call is the quick POST that starts it (start_search / start_rerun,
    passed un-awaited so both call sites share this logic), then this polls the run,
    keeps one progress message up to date (with a cancel button) and reports the outcome.
    """
    try:
        run = await start_call
    except httpx.HTTPError:
        logger.exception("Search request to backend failed")
        await message.answer(t("bot.run.start_failed"))
        return

    run_id = run["id"]
    started = time.monotonic()
    intro = t("bot.run.attaching") if run.get("already_running") else _progress_text(None, started)
    progress = await message.answer(intro, reply_markup=_cancel_run_keyboard(run_id))
    last_text, last_edit, failures = intro, time.monotonic(), 0

    while True:
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        try:
            run = await get_run(run_id, telegram_user_id)
            failures = 0
        except httpx.HTTPError:
            failures += 1
            if failures >= _MAX_CONSECUTIVE_POLL_FAILURES:
                logger.exception("Lost contact with the backend while watching run %s", run_id)
                await _edit_quietly(progress, t("bot.run.lost_contact"))
                return
            continue

        if run["status"] != "running":
            break
        text = _progress_text(run.get("stage"), started)
        if text != last_text and time.monotonic() - last_edit >= _PROGRESS_EDIT_INTERVAL_SECONDS:
            await _edit_quietly(progress, text, _cancel_run_keyboard(run_id))
            last_text, last_edit = text, time.monotonic()

    if run["status"] == "cancelled":
        await _edit_quietly(progress, t("bot.run.cancelled"))
        return
    if run["status"] == "failed":
        await _edit_quietly(progress, t("bot.run.failed"))
        await message.answer(t("bot.run.failed_detail", error=html.escape(run.get("error") or t("bot.run.unknown_error"))))
        return
    await _edit_quietly(progress, t("bot.run.finished"))
    result = run

    # Say so when a source failed outright or gave up mid-scan (see ScraperError):
    # otherwise an incomplete search looks identical to a clean one.
    warnings_block = html.escape("\n".join(result.get("source_warnings") or []))
    warnings_suffix = f"\n\n{warnings_block}" if warnings_block else ""
    if result.get("funnel_summary"):
        warnings_suffix = f"\n\n📊 {html.escape(result['funnel_summary'])}{warnings_suffix}"

    if not result["new_listings_count"]:
        await message.answer(t("bot.run.none_new", extra=warnings_suffix))
        return

    await message.answer(t("bot.run.found", count=result["new_listings_count"], extra=warnings_suffix))


@router.callback_query(F.data.startswith("run_cancel:"))
async def process_run_cancel(callback: CallbackQuery) -> None:
    if not is_allowed(callback.from_user.id if callback.from_user else None):
        return

    run_id = int(callback.data.removeprefix("run_cancel:"))
    try:
        await cancel_run(run_id, callback.from_user.id)
    except httpx.HTTPError:
        await callback.answer(t("bot.run.cancel_failed"), show_alert=True)
        return
    await callback.answer(t("bot.run.cancelling"))


@router.callback_query(SearchForm.confirm, F.data == "confirm:no")
async def process_reject(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(t("bot.search.rejected"))
    await callback.answer()
