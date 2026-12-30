import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import update

from app.config import settings
from app.db.models import SearchConfig, SearchRun
from app.i18n import Message, encode
from app.db.session import async_session
from app.scrapers.rate_limit import LoopLocal
from app.services import scan_context
from app.services.pipeline import run_search

logger = logging.getLogger(__name__)


@dataclass
class _ActiveRun:
    telegram_user_id: int
    stage: Message = field(default_factory=lambda: Message("msg.stage.start"))
    cancel_requested: bool = False
    task: asyncio.Task | None = None
    queued: bool = False  # waiting for a free search slot (see _slots)


# run_id -> live state of runs executing in THIS process. Lost on restart by design
# (see mark_interrupted_runs) - a scrape cannot be resumed anyway.
_active: dict[int, _ActiveRun] = {}
_start_lock = asyncio.Lock()
# At most settings.max_concurrent_searches runs execute at once; the others wait here, first come first
# served. Searches share the sites' request-rate limits and the single Telegram session, so running
# them side by side only makes each slower (and pushes it into its time budget).
_slots = LoopLocal(lambda: asyncio.Semaphore(max(1, settings.max_concurrent_searches)))
_waiting: list[int] = []  # run ids queued for a slot, oldest first


class RunAlreadyActive(Exception):
    def __init__(self, run_id: int) -> None:
        super().__init__(f"search run {run_id} is already in progress")
        self.run_id = run_id


def active_run_id(telegram_user_id: int) -> int | None:
    return next((rid for rid, state in _active.items() if state.telegram_user_id == telegram_user_id), None)


def current_stage(run_id: int) -> Message | None:
    """What a running search is doing now, as a Message (the reader's language is applied when shown)."""
    state = _active.get(run_id)
    if state is None:
        return None
    if state.queued and run_id in _waiting:
        ahead = len(_active) - len(_waiting) + _waiting.index(run_id)  # running now + queued before this one
        return Message("msg.stage.queued", {"ahead": ahead})
    return state.stage


async def _create_run_row(config: SearchConfig) -> int:
    async with async_session() as session:
        run = SearchRun(
            telegram_user_id=config.telegram_user_id, search_config_id=config.id, region=config.region
        )
        session.add(run)
        await session.commit()
        return run.id


async def _finish(run_id: int, **fields: object) -> None:
    async with async_session() as session:
        await session.execute(
            update(SearchRun).where(SearchRun.id == run_id).values(finished_at=datetime.utcnow(), **fields)
        )
        await session.commit()


async def start_run(telegram_user_id: int, create_config: Callable[[], Awaitable[SearchConfig]]) -> int:
    """Create the search's config + run row and start it in the background; returns the run id.

    One active run per user (two at once would each insert the same new listings, since
    neither sees the other's uncommitted rows) - the check, the config creation and the
    registration happen under one lock so a double click cannot slip past it.
    """
    async with _start_lock:
        existing = active_run_id(telegram_user_id)
        if existing is not None:
            raise RunAlreadyActive(existing)
        config = await create_config()
        run_id = await _create_run_row(config)
        state = _ActiveRun(telegram_user_id=telegram_user_id)
        _active[run_id] = state
        state.task = asyncio.create_task(_execute(run_id, config, state), name=f"search-run-{run_id}")
        return run_id


async def _wait_for_slot(run_id: int, state: _ActiveRun) -> None:
    slots = _slots.get()
    if not slots.locked():
        await slots.acquire()
        return
    state.queued = True
    _waiting.append(run_id)
    try:
        await slots.acquire()
    finally:
        state.queued = False
        if run_id in _waiting:
            _waiting.remove(run_id)


async def _execute(run_id: int, config: SearchConfig, state: _ActiveRun) -> None:
    def set_stage(stage: Message) -> None:
        state.stage = stage

    scan_context.start(reporter=set_stage)
    holds_slot = False
    try:
        await _wait_for_slot(run_id, state)
        holds_slot = True
        new_listings, source_warnings, funnel = await run_search(config)
        await _finish(
            run_id,
            status="done",
            new_listings_count=len(new_listings),
            source_warnings=[warning.to_dict() if isinstance(warning, Message) else warning for warning in source_warnings],
            **({"funnel": funnel} if isinstance(funnel, dict) else {"funnel_summary": funnel}),
        )
    except asyncio.CancelledError:
        # Cancelled by the user (cancel_run) or because the server is shutting down /
        # reloading - only the first is a real "cancelled".
        if state.cancel_requested:
            await _finish(run_id, status="cancelled")
        else:
            await _finish(run_id, status="failed", error=encode(Message("msg.run.stopped")))
    except Exception as exc:
        logger.exception("Search run %s failed", run_id)
        await _finish(run_id, status="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        if holds_slot:
            _slots.get().release()
        _active.pop(run_id, None)


def cancel_run(run_id: int, telegram_user_id: int) -> bool:
    state = _active.get(run_id)
    if state is None or state.telegram_user_id != telegram_user_id or state.task is None:
        return False
    state.cancel_requested = True
    state.task.cancel()
    return True


async def mark_interrupted_runs() -> None:
    """Runs still marked 'running' when the process starts belong to a previous process
    that died or was reloaded mid-search - nothing is executing them any more."""
    async with async_session() as session:
        await session.execute(
            update(SearchRun)
            .where(SearchRun.status == "running")
            .values(status="failed", error=encode(Message("msg.run.restarted")), finished_at=datetime.utcnow())
        )
        await session.commit()
