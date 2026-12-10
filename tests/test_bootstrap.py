"""Tests for `bootstrap.build_engine`, the shared composition root behind
both `main.create_app`'s instance loop and (later) the evaluate CLI.

`tests/test_main.py` already covers the court-loading wiring in detail
(`settings.experts` overlay, unresolvable-court error wrapping) via
`load_court` directly and `create_app` end-to-end; this file's job is
narrower -- prove `build_engine` itself assembles the right parts from a
bare `Settings`, since `create_app` no longer does that assembly inline.
"""

from __future__ import annotations

import dataclasses

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import sessionmaker

from impostarr.bootstrap import EngineParts, build_engine
from impostarr.config import MaparrConfig, Settings, SonarrInstance
from impostarr.dag.document import CourtDocument
from impostarr.dag.loader import Registry
from impostarr.maparr import MaparrClient
from impostarr.pipeline import PipelineDeps
from impostarr.refsubs import RefSubService
from impostarr.sonarr import SonarrClient

MAPARR_URL = "http://maparr.test"


def _settings(tmp_path, **overrides) -> Settings:
    defaults = {"state_dir": tmp_path, "maparr": MaparrConfig(url=MAPARR_URL)}
    defaults.update(overrides)
    return Settings(**defaults)


def test_build_engine_loads_default_court_and_registry(tmp_path):
    settings = _settings(tmp_path)

    parts = build_engine(settings, install_extensions=False)

    assert isinstance(parts, EngineParts)
    assert isinstance(parts.engine, Engine)
    assert isinstance(parts.session_factory, sessionmaker)
    assert isinstance(parts.registry, Registry)
    assert isinstance(parts.court_doc, CourtDocument)
    assert parts.court_doc.name == "default"
    # Superset, not equality: this asserts the in-repo experts are present
    # and loaded, not that they're the *only* experts a given environment
    # could have (an installed extension could legitimately add more).
    assert set(parts.registry.experts) >= {"whisper-subs", "subs-llm", "transcript-llm", "claim-verifier"}


def test_build_engine_defaults_refsubs_cache_dir_under_state_dir(tmp_path):
    settings = _settings(tmp_path)

    parts = build_engine(settings, install_extensions=False)

    assert isinstance(parts.refsub_service, RefSubService)
    assert parts.refsub_service.cfg.cache_dir == str(tmp_path / "refsubs_cache")
    assert isinstance(parts.refsubs_http_client, httpx.AsyncClient)
    assert parts.refsubs_http_client.follow_redirects is True


_PATH_COURT_YML = """\
name: path-court
court:
  - judge: logodds
    config: {reject_outliers: true}
    hears:
      - expert: whisper-subs
      - expert: subs-llm
      - expert: transcript-llm
"""


def test_build_engine_court_path_wins_over_invalid_settings_court(tmp_path):
    """`--court somefile.yml` must resolve regardless of what
    `settings.court` names -- proven here with a `settings.court` that
    doesn't correspond to any installed entry point at all."""
    court_path = tmp_path / "court.yml"
    court_path.write_text(_PATH_COURT_YML)
    settings = _settings(tmp_path, court="nonexistent-entry-point")

    parts = build_engine(settings, install_extensions=False, court_path=court_path)

    assert parts.court_doc.name == "path-court"


def test_build_engine_court_path_error_wrapped_as_runtime_error(tmp_path):
    settings = _settings(tmp_path)

    with pytest.raises(RuntimeError, match="missing.yml"):
        build_engine(settings, install_extensions=False, court_path=tmp_path / "missing.yml")


def test_build_engine_install_extensions_false_skips_overlay_install(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "impostarr.bootstrap.ensure_external_plugins", lambda *a, **k: calls.append("ensure")
    )
    monkeypatch.setattr(
        "impostarr.bootstrap.activate_plugin_overlay", lambda *a, **k: calls.append("activate")
    )
    settings = _settings(tmp_path)

    build_engine(settings, install_extensions=False)

    assert calls == []


def test_build_engine_install_extensions_true_installs_and_activates_overlay(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "impostarr.bootstrap.ensure_external_plugins", lambda *a, **k: calls.append("ensure")
    )
    monkeypatch.setattr(
        "impostarr.bootstrap.activate_plugin_overlay", lambda *a, **k: calls.append("activate")
    )
    settings = _settings(tmp_path)

    build_engine(settings, install_extensions=True)

    assert calls == ["ensure", "activate"]


def test_build_engine_refuses_empty_maparr_url(tmp_path):
    settings = Settings(state_dir=tmp_path)

    with pytest.raises(RuntimeError, match="maparr.url is required"):
        build_engine(settings, install_extensions=False)


def test_build_engine_builds_maparr_client_and_http_client(tmp_path):
    settings = _settings(tmp_path, maparr=MaparrConfig(url=MAPARR_URL, timeout_s=2.5))

    parts = build_engine(settings, install_extensions=False)

    assert isinstance(parts.maparr, MaparrClient)
    assert parts.maparr.cfg is settings.maparr
    assert isinstance(parts.maparr_http_client, httpx.AsyncClient)
    assert parts.maparr_http_client.follow_redirects is True
    assert parts.maparr_http_client.timeout.connect == 2.5


def test_make_deps_builds_pipeline_deps_from_engine_parts(tmp_path):
    settings = _settings(tmp_path)
    parts = build_engine(settings, install_extensions=False)
    instance_cfg = SonarrInstance(
        name="main", url="http://sonarr.test", api_key="key", staging_dir=str(tmp_path / "staging")
    )
    client = SonarrClient(instance_cfg.url, instance_cfg.api_key, dry_run=settings.dry_run)

    deps = parts.make_deps(instance_cfg, worker_id="pool-main", sonarr_client=client)

    # Coverage assertion over PipelineDeps's actual field set, rather than
    # a hand-mirrored list of asserts: every field is accounted for as
    # either threaded through from EngineParts/make_deps's own arguments,
    # or one of PipelineDeps's own intentional defaults (never passed by
    # make_deps at all). A new PipelineDeps field missing from both buckets
    # trips this instead of only surfacing as a runtime AttributeError.
    threaded = {
        "session_factory": parts.session_factory,
        "sonarr_client": client,
        "settings": settings,
        "instance_cfg": instance_cfg,
        "court_doc": parts.court_doc,
        "registry": parts.registry,
        "transcriber": parts.transcriber,
        "refsubs": parts.refsub_service,
        "maparr": parts.maparr,
        "worker_id": "pool-main",
        "event_bus": None,
    }
    intentional_defaults = {"series_cache", "series_cache_lock"}
    field_names = {f.name for f in dataclasses.fields(PipelineDeps)}
    assert field_names == threaded.keys() | intentional_defaults

    for name, expected in threaded.items():
        assert getattr(deps, name) is expected, name
