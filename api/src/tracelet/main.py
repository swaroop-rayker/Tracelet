"""Application factory and lifespan.

M0 wires the skeleton: configuration, logging, the trace id, the error contract,
the database engine and the two probes. No product feature lives here yet, and
that is deliberate -- M0's only job is to make M1 through M9 cheap.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

import structlog
from fastapi import FastAPI

from tracelet.accuracy.router import router as accuracy_router
from tracelet.analytics.router import router as analytics_router
from tracelet.auth.admins_router import router as admins_router
from tracelet.auth.router import router as auth_router
from tracelet.capture import overload
from tracelet.capture import service as capture_service
from tracelet.capture.links_router import router as links_router
from tracelet.capture.router import router as capture_router
from tracelet.capture.visits_router import router as visits_router
from tracelet.config import Settings, get_settings
from tracelet.db.engine import dispose_engine, init_engine, session_scope
from tracelet.db.request_session import DatabaseSessionMiddleware
from tracelet.errors import install_error_handlers
from tracelet.geofence.router import router as geofences_router
from tracelet.health.ops_router import router as system_health_router
from tracelet.health.router import router as health_router
from tracelet.inference import engine as inference_engine
from tracelet.inference.geodb import readers as geodb_readers
from tracelet.inference.router import router as inference_router
from tracelet.lifecycle.router import router as lifecycle_router
from tracelet.logging import configure_logging
from tracelet.middleware import AccessLogMiddleware, HostGateMiddleware, TraceIdMiddleware
from tracelet.notify.router import router as notifications_router
from tracelet.worker.scheduler import Scheduler
from tracelet.workflow.router import router as workflow_router

log = structlog.get_logger(__name__)

__version__ = "0.1.0"


WARM_UP_S: Final = 20.0


async def _warm(settings: Settings) -> None:
    started = time.monotonic()
    try:
        async with asyncio.timeout(WARM_UP_S):
            async with session_scope() as db:
                await geodb_readers.build_toolkit(db)
            captured = await capture_service.warm_up(settings)
        log.info("warm_up_done", capture=captured, seconds=round(time.monotonic() - started, 2))
    except Exception as exc:  # noqa: BLE001 - warming is an optimisation; never fatal
        log.warning("warm_up_skipped", error_type=type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings

    init_engine(settings)
    log.info(
        "startup",
        version=__version__,
        environment=settings.env,
        site_address=settings.site_address,
        behind_cloudflare=settings.behind_cloudflare,
        workers=settings.web_concurrency,
        # Deliberately logged: on the free-subdomain path the deployment loses
        # edge TLS, the CF-Ray colo geo signal, CF-IPCountry and layer-0 DDoS
        # absorption, and keeps the B4 browser-trust problem (ADR-0012, RISKS
        # R10). Worth seeing in the log at every boot rather than forgetting.
        edge="cloudflare" if settings.behind_cloudflare else "origin-only",
        # ADR-0033: share URLs and message links, when they differ from site_address.
        link_host=settings.link_host,
        dashboard_host=settings.dashboard_host,
        email=settings.email_provider if settings.email_enabled else "unavailable",
    )
    if settings.is_production:
        for warning in settings.production_warnings():
            log.warning("config_warning", detail=warning)
    if settings.dev_trusted_tunnel is not None:
        # ADR-0025: development only (Settings refuse it elsewhere), never silent.
        log.warning(
            "dev_tunnel_trusted",
            network=settings.dev_trusted_tunnel,
            meaning="CF-Connecting-IP from this network is taken as the visitor's address",
        )

    # The engine is not connected to here at startup on purpose. A database that
    # is slow to accept connections must not prevent the process from starting --
    # /readyz reports it instead, and the redirect path degrades rather than
    # failing (NFR3.AC2).

    # Inference reads whatever geo databases are installed right now; an update swaps
    # them under a running worker without a restart (inference/geodb/readers.py).
    inference_engine.set_toolkit_factory(geodb_readers.build_toolkit)

    # Warm before serving (ERRORS E92): the first capture and the first inference after a
    # restart paid one-time costs -- statement compilation, the geo readers and the GeoNames
    # index -- that put the first visitor past the capture deadline and flashed the overload
    # banner. Bounded, and a failure is only logged: a slow database must still not stop
    # the process starting (NFR3.AC2); Caddy's fallback pages cover the seconds it takes.
    await _warm(settings)

    # The sweeper, the IP purge, inference and database updates (ADR-0009, ADR-0015).
    # Started in every worker; an advisory lock inside each job means only one worker
    # actually runs any given tick.
    scheduler = Scheduler()
    scheduler.start()

    # A bounded redirect (ADR-0028): the event-loop lag ticker and the shed-row flusher,
    # and the link cache, loaded now and every 30 s, so a capture can be answered from
    # memory. Started in the background: a slow database must not delay startup.
    monitor = overload.Monitor(settings)
    monitor.start()
    stop_warming = asyncio.Event()
    warming = asyncio.create_task(
        capture_service.keep_link_cache_warm(settings, stop_warming), name="link-cache"
    )

    try:
        yield
    finally:
        stop_warming.set()
        warming.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await warming
        await scheduler.stop()
        await monitor.stop()
        await dispose_engine()
        log.info("shutdown")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the ASGI application.

    Takes settings as a parameter so tests can construct an app with a specific
    configuration without touching the environment or the cached singleton.
    """
    resolved = settings or get_settings()

    configure_logging(
        level=resolved.log_level,
        # Human-readable locally, JSON in production where something collects it.
        json_output=resolved.is_production,
    )

    app = FastAPI(
        title="Tracelet",
        version=__version__,
        summary="Visitor intelligence platform",
        description=(
            "Two surfaces sharing one deployment: a public capture surface "
            "(`/r/{slug}`) and an authenticated admin API (`/api/v1/*`). "
            "See docs/API.md."
        ),
        lifespan=lifespan,
        # Interactive docs are a development convenience, not a production
        # surface. An unauthenticated schema browser on a system holding visitor
        # telemetry is free reconnaissance.
        docs_url=None if resolved.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if resolved.is_production else "/openapi.json",
    )
    app.state.settings = resolved

    # Order matters: the outermost middleware runs first, so the trace id is
    # bound before anything else can log.
    # Order matters, and reads bottom-up: TraceIdMiddleware is outermost so the
    # trace id is bound before anything can log, then the access log, then the
    # database session -- which must be innermost so it wraps the route and its
    # error handlers, and can commit before the response is returned.
    app.add_middleware(DatabaseSessionMiddleware)
    app.add_middleware(AccessLogMiddleware)
    # ADR-0033: the link host reaches the capture surface only. Inside the trace id, so a
    # refusal is logged with one, and outside the database session, so it costs none.
    app.add_middleware(HostGateMiddleware, link_host=resolved.link_host)
    app.add_middleware(TraceIdMiddleware)

    install_error_handlers(app)

    app.include_router(health_router)
    app.include_router(capture_router)
    app.include_router(auth_router)
    app.include_router(admins_router)
    app.include_router(links_router)
    app.include_router(geofences_router)
    app.include_router(notifications_router)
    app.include_router(visits_router)
    app.include_router(inference_router)
    app.include_router(analytics_router)
    app.include_router(lifecycle_router)
    app.include_router(system_health_router)
    app.include_router(workflow_router)
    app.include_router(accuracy_router)

    return app


app = create_app()
