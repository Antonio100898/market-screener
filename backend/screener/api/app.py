"""Layer 4: FastAPI wiring. Serialisation only; no business logic."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from ..engine import jobs
from . import auth
from ..ingest.automatic_ingestion import start_automatic_ingestion, stop_automatic_ingestion
from .company_query_api import router as company_query_router
from .research_api import router as research_router
from .research_run_api import router as research_run_router
from .routes.routes import STATIC, router as routes_router


async def _owned_thread_call(function, *args):
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancellation = error
    return task.result(), cancellation


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    automatic, cancellation = await _owned_thread_call(start_automatic_ingestion)
    if cancellation is not None:
        await _owned_thread_call(stop_automatic_ingestion, automatic)
        raise cancellation
    legacy_started = False
    try:
        legacy_started = True
        jobs.start_hourly_quotes()
        yield
    finally:
        cleanups = [(stop_automatic_ingestion, (automatic,))]
        if legacy_started:
            cleanups.append((jobs.stop_hourly_quotes, ()))
        failure = None
        cancellation = None
        for function, args in cleanups:
            try:
                _, cancelled = await _owned_thread_call(function, *args)
                cancellation = cancelled or cancellation
            except BaseException as error:
                failure = failure or error
        if failure is not None:
            raise failure
        if cancellation is not None:
            raise cancellation


app = FastAPI(title="Market Screener", version="1.0", lifespan=_lifespan)
app.include_router(research_router)
app.include_router(research_run_router)
app.include_router(company_query_router)
app.include_router(routes_router)
# no-op unless SCREENER_TOKEN is set, which is how a tunnelled instance is run
app.middleware("http")(auth.require_token)
# The dashboard payload is one 35MB JSON document of mostly repeated keys; it
# compresses to about an eighth of that, and the UI downloads all of it on every
# first visit.
app.add_middleware(GZipMiddleware, minimum_size=1024)


# Mounted last so it never shadows the API routes above.
if (STATIC / "ui").exists():
    app.mount("/", StaticFiles(directory=STATIC / "ui", html=True), name="ui")
