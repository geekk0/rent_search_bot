import logging
from contextlib import asynccontextmanager
from pathlib import Path

import logfire
from sqlalchemy import text
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

from app.backend.routes import router
from app.log_filters import SecretMaskingFilter
from app.services.runs import mark_interrupted_runs
from app.db.session import async_session, init_db

_FRONTEND_INDEX = Path(__file__).parent.parent / "frontend" / "index.html"

# Local-console-only by default (send_to_logfire='if-token-present') - works
# with zero signup out of the box, same "cheap by default, upgrade if you
# want it" pattern as MapTiler: set LOGFIRE_TOKEN in .env (free account at
# logfire.pydantic.dev, self-serve, can't be created on your behalf) to also
# get the hosted dashboard/live-tail view instead of just console output.
#
# Bridges the stdlib `logging` module too - every existing logger.info/
# warning/error/exception call across the scrapers and pipeline.py (already
# carrying clear "TIMEOUT: ..." markers, see net_errors.py) flows into
# Logfire automatically, no per-call-site changes needed.
logfire.configure(service_name="rent_search_bot-backend", send_to_logfire="if-token-present")
_log_handler = logfire.LogfireLoggingHandler()
_log_handler.addFilter(SecretMaskingFilter())
logging.basicConfig(handlers=[_log_handler], level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await mark_interrupted_runs()
    yield


app = FastAPI(lifespan=lifespan)
# The container healthcheck polls /healthz every few seconds - keep that out of the traces.
logfire.instrument_fastapi(app, excluded_urls="/healthz")
app.include_router(router, prefix="/api")


@app.get("/healthz")
async def healthz() -> dict:
    """Unauthenticated liveness + database check, for the container healthcheck and uptime monitors."""
    try:
        async with async_session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - any failure means "not healthy", the type is no use to a prober
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def frontend_index() -> str:
    # No per-request templating needed anymore - identity comes from the
    # ?token= a /web login link carries, read client-side, not baked into
    # the page server-side (that used to mean anyone who loaded this page
    # got the same shared admin-level key).
    return _FRONTEND_INDEX.read_text()
