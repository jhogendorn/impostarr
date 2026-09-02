"""Engine composition root: builds the shared, instance-agnostic parts of
an Impostarr process (DB engine, plugin registry, loaded court, transcriber,
refsub service) from `Settings` alone.

This is a pure extraction of what `main.create_app` used to build inline
(`init_db` through the `RefSubService` construction) -- factored out so a
second entrypoint (the evaluate CLI, later) can share exactly this wiring
instead of hand-rolling its own. `create_app` calls `build_engine` and then
layers app-surface concerns (logging, the FastAPI app, the worker pool, the
lifespan) on top; nothing here should grow app-surface or per-instance
concerns of its own.

**Court loading.** `settings.court` names the installed `impostarr.courts`
entry point to convene; the registry of already-loaded experts/judges is
built first (`load_plugins`/`load_judges` + `build_registry`), then
`dag.loader.load_court(settings.court, registry, expert_overrides=
settings.experts)` resolves and validates it, applying the operator's
per-expert overlay (`settings.experts`, e.g. an LLM provider's `base_url`)
onto the court's expert nodes per the "Config merge rule" (see
`dag/loader.py`). An unresolvable court (unknown name, a plugin reference
the registry can't satisfy, a bad `config:`) is a fail-fast startup error --
`build_engine` re-raises `CourtLoaderError` as `RuntimeError` with the
original message, rather than starting a process that would fail every job.
`court_path` is reserved for a future path-based loader (evaluate harness
Task 6, for CLI `--court somefile.yml` overrides); passing it today raises
`NotImplementedError`.

**Extensions overlay.** `install_extensions` gates
`ensure_external_plugins`/`activate_plugin_overlay` (pip-installs
`settings.extensions.sources` into a venv overlay under `state_dir` and
activates it on `sys.path` before `load_plugins`/`load_judges` run) --
`main.create_app` always wants this; a short-lived one-off process that
only needs in-repo plugins can skip the venv-install round trip by passing
`install_extensions=False`.

Known PoC gap (carried over from `main.py`): plugins themselves are
constructed by `plugins.loader.load_plugins` without any per-plugin
dependency injection from this module -- a plugin like `subs-llm` that
wants its own HTTP client builds one internally rather than receiving one
from here. That's independent of `RefSubService`: refsubs is a shared
service *this* module constructs and threads through `PipelineDeps.refsubs`
(plugins read it off `ctx.refsubs`, e.g. `whisper-subs`), not something the
loader injects into a plugin's constructor.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from impostarr.api.events import EventBus
from impostarr.assets.transcribe import Transcriber
from impostarr.config import Settings, SonarrInstance
from impostarr.dag.document import CourtDocument
from impostarr.dag.loader import CourtLoaderError, Registry, build_registry, load_court
from impostarr.db import init_db, make_session_factory
from impostarr.pipeline import PipelineDeps
from impostarr.plugins.loader import (
    activate_plugin_overlay,
    ensure_external_plugins,
    load_judges,
    load_plugins,
)
from impostarr.plugins.transcribers import load_transcriber
from impostarr.refsubs import RefSubService
from impostarr.sonarr import SonarrClient


@dataclass(frozen=True)
class EngineParts:
    """The shared, instance-agnostic handles a process needs to run jobs.

    `settings` is carried alongside the rest so `make_deps` can build a
    complete `PipelineDeps` (which itself needs `settings`) without callers
    threading it through separately.
    """

    engine: Engine
    session_factory: sessionmaker[Session]
    registry: Registry
    court_doc: CourtDocument
    transcriber: Transcriber
    refsub_service: RefSubService
    refsubs_http_client: httpx.AsyncClient
    settings: Settings

    def make_deps(
        self,
        instance_cfg: SonarrInstance,
        worker_id: str,
        sonarr_client: SonarrClient,
        event_bus: EventBus | None = None,
    ) -> PipelineDeps:
        """Build one Sonarr-instance's `PipelineDeps` from these shared
        parts. Deliberately does not construct `sonarr_client` itself --
        the caller already needs its own handle to the client for other
        purposes (`main.create_app`'s `InstanceRuntime`, or the evaluate
        CLI's Sonarr lookups), so construction stays with the caller and
        is passed in here rather than duplicated or hidden inside this
        method."""
        return PipelineDeps(
            session_factory=self.session_factory,
            sonarr_client=sonarr_client,
            settings=self.settings,
            instance_cfg=instance_cfg,
            court_doc=self.court_doc,
            registry=self.registry,
            transcriber=self.transcriber,
            refsubs=self.refsub_service,
            worker_id=worker_id,
            event_bus=event_bus,
        )


def build_engine(
    settings: Settings,
    *,
    install_extensions: bool,
    court_path: Path | None = None,
) -> EngineParts:
    if court_path is not None:
        raise NotImplementedError(
            "court_path (path-based court loading) is not implemented yet"
        )

    engine = init_db(settings)
    session_factory = make_session_factory(engine)

    if install_extensions:
        plugin_venv_dir = settings.state_dir / "plugins" / "venv"
        ensure_external_plugins(settings.extensions.sources, settings.state_dir, plugin_venv_dir)
        activate_plugin_overlay(plugin_venv_dir)

    loaded_plugins = load_plugins()
    loaded_judges = load_judges()
    registry = build_registry(loaded_plugins, loaded_judges)
    try:
        court_doc = load_court(settings.court, registry, expert_overrides=settings.experts)
    except CourtLoaderError as exc:
        raise RuntimeError(f"failed to load court {settings.court!r}: {exc}") from exc

    transcriber = load_transcriber(settings)

    # RefSubService is instance-agnostic (no per-Sonarr-instance state), so
    # one shared instance + one shared httpx.AsyncClient serves every
    # instance's PipelineDeps. cache_dir defaults to a subdirectory under
    # state_dir when unset in config, so the service actually caches (and
    # can therefore serve requests) out of the box rather than staying
    # permanently disabled (RefSubService.get() logs+returns None with no
    # cache_dir at all -- see its docstring); manual_dir staying unset is a
    # legitimate "no manual overrides configured" state and is left as-is.
    refsubs_cfg = settings.refsubs
    if refsubs_cfg.cache_dir is None:
        refsubs_cfg = refsubs_cfg.model_copy(
            update={"cache_dir": str(settings.state_dir / "refsubs_cache")}
        )
    # follow_redirects: OpenSubtitles 301s a /subtitles search whose params
    # aren't in canonical (alphabetical) order -- an un-followed redirect
    # surfaces as a JSONDecodeError on the empty 301 body.
    refsubs_http_client = httpx.AsyncClient(follow_redirects=True)
    refsub_service = RefSubService(refsubs_cfg, refsubs_http_client)

    return EngineParts(
        engine=engine,
        session_factory=session_factory,
        registry=registry,
        court_doc=court_doc,
        transcriber=transcriber,
        refsub_service=refsub_service,
        refsubs_http_client=refsubs_http_client,
        settings=settings,
    )
