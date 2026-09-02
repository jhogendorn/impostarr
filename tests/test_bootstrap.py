"""Tests for `bootstrap.build_engine`, the shared composition root behind
both `main.create_app`'s instance loop and (later) the evaluate CLI.

`tests/test_main.py` already covers the court-loading wiring in detail
(`settings.experts` overlay, unresolvable-court error wrapping) via
`load_court` directly and `create_app` end-to-end; this file's job is
narrower -- prove `build_engine` itself assembles the right parts from a
bare `Settings`, since `create_app` no longer does that assembly inline.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from impostarr.bootstrap import EngineParts, build_engine
from impostarr.config import Settings
from impostarr.dag.document import CourtDocument
from impostarr.dag.loader import Registry
from impostarr.refsubs import RefSubService


def test_build_engine_loads_default_court_and_registry(tmp_path):
    settings = Settings(state_dir=tmp_path)

    parts = build_engine(settings, install_extensions=False)

    assert isinstance(parts, EngineParts)
    assert isinstance(parts.engine, Engine)
    assert isinstance(parts.session_factory, sessionmaker)
    assert isinstance(parts.registry, Registry)
    assert isinstance(parts.court_doc, CourtDocument)
    assert parts.court_doc.name == "default"
    assert set(parts.registry.experts) == {"whisper-subs", "subs-llm", "transcript-llm"}


def test_build_engine_defaults_refsubs_cache_dir_under_state_dir(tmp_path):
    settings = Settings(state_dir=tmp_path)

    parts = build_engine(settings, install_extensions=False)

    assert isinstance(parts.refsub_service, RefSubService)
    assert parts.refsub_service.cfg.cache_dir == str(tmp_path / "refsubs_cache")
    assert isinstance(parts.refsubs_http_client, httpx.AsyncClient)
    assert parts.refsubs_http_client.follow_redirects is True


def test_build_engine_court_path_not_yet_implemented(tmp_path):
    settings = Settings(state_dir=tmp_path)

    with pytest.raises(NotImplementedError):
        build_engine(settings, install_extensions=False, court_path=tmp_path / "court.yml")


def test_make_deps_builds_pipeline_deps_from_engine_parts(tmp_path):
    from impostarr.config import SonarrInstance
    from impostarr.pipeline import PipelineDeps
    from impostarr.sonarr import SonarrClient

    settings = Settings(state_dir=tmp_path)
    parts = build_engine(settings, install_extensions=False)
    instance_cfg = SonarrInstance(
        name="main", url="http://sonarr.test", api_key="key", staging_dir=str(tmp_path / "staging")
    )
    client = SonarrClient(instance_cfg.url, instance_cfg.api_key, dry_run=settings.dry_run)

    deps = parts.make_deps(instance_cfg, worker_id="pool-main", sonarr_client=client)

    assert isinstance(deps, PipelineDeps)
    assert deps.session_factory is parts.session_factory
    assert deps.sonarr_client is client
    assert deps.settings is settings
    assert deps.instance_cfg is instance_cfg
    assert deps.court_doc is parts.court_doc
    assert deps.registry is parts.registry
    assert deps.transcriber is parts.transcriber
    assert deps.refsubs is parts.refsub_service
    assert deps.worker_id == "pool-main"
    assert deps.event_bus is None
