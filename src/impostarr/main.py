"""Composition root: builds the FastAPI app from `Settings`.

Recommended entrypoint is `uvicorn --factory impostarr.main:create_app`
(or the `app` factory alias below) rather than a module-level `app =
create_app()` — the latter would run settings/DB/plugin loading as an
import-time side effect, which is exactly what tests construct their own
`Settings` to avoid.

The engine composition (DB, plugin registry, loaded court, transcriber,
refsub service — instance-agnostic and reused across every Sonarr
instance) lives in `bootstrap.build_engine`, shared with the evaluate CLI;
see that module's docstring for the plugin-injection gap and court-loading
contract. This module builds on top of `EngineParts` with app-surface
concerns only: logging, per-instance `SonarrClient`/`Discoverer`/
`PipelineDeps`, the FastAPI app, the worker pool, and the lifespan.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from impostarr.api.auth import AuthMiddleware
from impostarr.api.events import EventBus
from impostarr.api.logbuffer import RingBufferHandler
from impostarr.api.routes import router
from impostarr.bootstrap import build_engine
from impostarr.config import Settings, SonarrInstance, load_settings
from impostarr.discovery import Discoverer
from impostarr.maparr import MaparrError
from impostarr.pipeline import PipelineDeps
from impostarr.sonarr import SonarrClient
from impostarr.worker import WorkerPool

logger = logging.getLogger(__name__)

# Backoff for re-polling maparr health while the worker pool waits on it.
MAPARR_RETRY_MIN_S = 5.0
MAPARR_RETRY_MAX_S = 60.0


@dataclass
class InstanceRuntime:
    """Per-Sonarr-instance runtime handles that routes look up via
    `app.state.instances[name]`."""

    client: SonarrClient
    cfg: SonarrInstance
    discoverer: Discoverer


class CacheAwareStaticFiles(StaticFiles):
    """StaticFiles with explicit cache semantics for a hashed-asset SPA.

    Vite emits content-hashed filenames under assets/ (safe to cache forever);
    index.html is the un-hashed entrypoint that references them. Without an
    explicit Cache-Control, browsers heuristically cache index.html and can
    keep serving a stale HTML+bundle pair after the container is rebuilt.
    """

    def file_response(self, *args, **kwargs):  # type: ignore[override]
        response = super().file_response(*args, **kwargs)
        path = getattr(response, "path", "") or ""
        if "/assets/" in str(path).replace("\\", "/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


def _resolve_web_dist() -> Path:
    """Locate `web/dist` (Task 16's frontend build output).

    Anchored to this source file's location first — `<repo>/web/dist`,
    computed from `main.py`'s own path (`src/impostarr/main.py`, so the
    repo root is two parents up from the package dir) — so it resolves
    correctly regardless of the process's current working directory (e.g.
    uvicorn launched from an arbitrary cwd during dev). Falls back to
    `./web/dist` relative to cwd for layouts where that anchor doesn't
    hold — e.g. an installed wheel's `main.py` living under
    `site-packages/impostarr/`, where `parents[2]` isn't the repo root at
    all; the container image (Task 18) is expected to set its cwd to
    wherever it copied `web/dist`, matching this fallback.
    """
    anchored = Path(__file__).resolve().parents[2] / "web" / "dist"
    if anchored.is_dir():
        return anchored
    return Path("web/dist")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else load_settings()

    # Log viewer (Task: dry-run + log viewer feedback batch): captures the
    # last 1000 records from every impostarr.* module logger for the
    # /api/v1/logs endpoint. The "impostarr" logger has no explicit level by
    # default (falls back to root's WARNING), so INFO must be set here or
    # INFO-level records (including "DRY-RUN: ..." lines) would never reach
    # the handler at all.
    log_buffer = RingBufferHandler()
    impostarr_logger = logging.getLogger("impostarr")
    impostarr_logger.setLevel(logging.INFO)
    impostarr_logger.addHandler(log_buffer)

    parts = build_engine(settings, install_extensions=True)
    session_factory = parts.session_factory
    refsubs_http_client = parts.refsubs_http_client
    refsub_service = parts.refsub_service
    event_bus = EventBus()

    instances: dict[str, InstanceRuntime] = {}
    deps_per_instance: dict[str, PipelineDeps] = {}
    for instance_cfg in settings.sonarr:
        client = SonarrClient(instance_cfg.url, instance_cfg.api_key, dry_run=settings.dry_run)
        discoverer = Discoverer(instance_cfg, client, session_factory)
        instances[instance_cfg.name] = InstanceRuntime(client=client, cfg=instance_cfg, discoverer=discoverer)
        deps_per_instance[instance_cfg.name] = parts.make_deps(
            instance_cfg,
            worker_id=f"pool-{instance_cfg.name}",
            sonarr_client=client,
            event_bus=event_bus,
        )

    worker_pool = (
        WorkerPool(
            deps_per_instance,
            {name: runtime.discoverer for name, runtime in instances.items()},
            settings.workers.pool_size,
        )
        if deps_per_instance
        else None
    )

    async def check_maparr(app: FastAPI) -> bool:
        """One health poll; records the outcome as `/status.maparr`.
        Caught as MaparrError (not just MaparrUnavailable) so any health
        failure counts as "not reachable" rather than escaping the gate."""
        try:
            await parts.maparr.health()
        except MaparrError as exc:
            app.state.maparr_status = {
                "reachable": False,
                "checked_at": datetime.now(UTC).isoformat(),
                "error": str(exc),
            }
            return False
        app.state.maparr_status = {
            "reachable": True,
            "checked_at": datetime.now(UTC).isoformat(),
            "error": None,
        }
        return True

    async def start_when_maparr_healthy(app: FastAPI) -> None:
        # maparr's health is 503 for minutes after its own restart, so the
        # gate re-polls with a capped backoff until the first healthy answer.
        delay = MAPARR_RETRY_MIN_S
        while True:
            await asyncio.sleep(delay)
            if await check_maparr(app):
                break
            delay = min(delay * 2, MAPARR_RETRY_MAX_S)
        logger.info("maparr reachable, starting worker pool")
        if worker_pool is not None:
            await worker_pool.start()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        gate: asyncio.Task | None = None
        try:
            # maparr has no fallback mode (see bootstrap.build_engine's
            # docstring): every job needs it for episode numbering, so the
            # pool (workers, discovery, reaper) only starts once maparr has
            # answered healthy. Until then a background task keeps polling;
            # /status.maparr shows the latest outcome.
            if await check_maparr(app):
                if worker_pool is not None:
                    await worker_pool.start()
            else:
                logger.error(
                    "maparr unreachable at startup, worker pool waits for it: %s",
                    app.state.maparr_status["error"],
                )
                gate = asyncio.create_task(start_when_maparr_healthy(app))
            yield
        finally:
            if gate is not None:
                gate.cancel()
                await asyncio.gather(gate, return_exceptions=True)
            if worker_pool is not None:
                await worker_pool.stop()
            for runtime in instances.values():
                await runtime.client.close()
            await refsubs_http_client.aclose()
            await parts.maparr_http_client.aclose()
            impostarr_logger.removeHandler(log_buffer)

    fastapi_app = FastAPI(lifespan=lifespan)
    fastapi_app.state.settings = settings
    fastapi_app.state.session_factory = session_factory
    fastapi_app.state.event_bus = event_bus
    fastapi_app.state.instances = instances
    fastapi_app.state.deps_per_instance = deps_per_instance
    fastapi_app.state.pool_size = settings.workers.pool_size if deps_per_instance else 0
    fastapi_app.state.log_buffer = log_buffer
    fastapi_app.state.refsub_service = refsub_service
    fastapi_app.state.maparr = parts.maparr

    fastapi_app.add_middleware(AuthMiddleware, settings=settings)
    fastapi_app.include_router(router)

    web_dist = _resolve_web_dist()
    if web_dist.is_dir():
        fastapi_app.mount("/", CacheAwareStaticFiles(directory=web_dist, html=True), name="static")

    return fastapi_app


def app() -> FastAPI:
    """Factory alias for `uvicorn impostarr.main:app --factory`."""
    return create_app()
