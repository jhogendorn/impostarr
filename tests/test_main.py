"""Tests for the composition root's court-loading wiring.

The actual wiring (`load_plugins`/`load_judges` -> `build_registry` ->
`load_court(settings.court, registry, expert_overrides=settings.experts)`,
with `CourtLoaderError` re-raised as `RuntimeError`) now lives in
`bootstrap.build_engine`, not in `main.create_app` -- `create_app` just
calls `build_engine` and layers app-surface concerns on top (see both
modules' docstrings). This file still drives most of its assertions
through `load_court` directly and through `create_app` end-to-end (the
regression-guard test at the bottom), so it continues to exercise the same
composition either way.

Interim-mechanism regression coverage (`_build_interim_court`,
`_warn_unenforced_daily_budgets`) is gone -- both were deleted with the
config swap (court-core Task 11): `PluginsConfig`/`PluginConfig.daily_budget`
no longer exist, and the composition root now resolves the real, installed
`impostarr_court_default` package via `dag.loader.load_court` instead of
hand-injecting settings-derived config into a hardcoded interim YAML. The
regression these tests guarded -- an expert node silently dropping the
operator's configured options (e.g. an ollama `base_url`) because
`dag/executor.py`'s `_run_expert` builds a fresh plugin instance purely
from the node's own `config:` -- is now guarded by
`dag.loader.load_court`'s "Config merge rule" (`settings.experts` overlaid
onto the court's expert nodes) and covered directly in
`tests/test_court_loader.py`. What's left here proves the composition
root actually wires that merge rule up: real registry, real `default`
court, `settings.experts` reaching the resolved node.
"""

from __future__ import annotations

import pytest

from impostarr.config import MaparrConfig, Settings
from impostarr.dag.document import CourtNode
from impostarr.dag.loader import CourtLoaderError, build_registry, load_court
from impostarr.main import create_app
from impostarr.plugins.loader import load_judges, load_plugins


def _find_node(node: CourtNode, plugin_name: str) -> CourtNode | None:
    if node.plugin == plugin_name:
        return node
    for child in node.hears:
        found = _find_node(child, plugin_name)
        if found is not None:
            return found
    return None


def test_settings_experts_flows_to_the_default_courts_expert_node():
    """Regression coverage for the interim mechanism's original bug: an
    operator's `settings.experts["subs-llm"]` (e.g. a real deployment's
    ollama `base_url`) must reach the executed node's `config`, exactly the
    path `bootstrap.build_engine` wires (`load_plugins`/`load_judges` ->
    `build_registry` -> `load_court(settings.court, registry,
    expert_overrides=settings.experts)`)."""
    settings = Settings(
        experts={"subs-llm": {"base_url": "http://fake-ollama.test:11434/v1"}}
    )
    registry = build_registry(load_plugins(), load_judges())

    doc = load_court(settings.court, registry, expert_overrides=settings.experts)

    node = _find_node(doc.root, "subs-llm")
    assert node is not None
    assert node.config["base_url"] == "http://fake-ollama.test:11434/v1"


def test_settings_experts_empty_keeps_config_model_defaults():
    """No operator overlay configured -> the expert node's config stays
    whatever the court document itself authored (empty, for the default
    court -- `impostarr_court_default/court.yml` carries no per-node
    config), not settings-derived defaults injected by this process."""
    settings = Settings()
    registry = build_registry(load_plugins(), load_judges())

    doc = load_court(settings.court, registry, expert_overrides=settings.experts)

    node = _find_node(doc.root, "whisper-subs")
    assert node is not None
    assert node.config == {}


def test_unresolvable_court_name_raises_court_loader_error():
    """`bootstrap.build_engine` re-raises this as a fail-fast `RuntimeError`
    naming the court; the underlying resolution failure is `load_court`'s
    job, covered directly here since building a full `create_app` around a
    broken court name would otherwise duplicate the DB/worker-pool setup
    this test doesn't care about."""
    settings = Settings(court="does-not-exist")
    registry = build_registry(load_plugins(), load_judges())

    with pytest.raises(CourtLoaderError, match="does-not-exist"):
        load_court(settings.court, registry, expert_overrides=settings.experts)


def test_create_app_unresolvable_court_name_fails_fast(tmp_path):
    """Direct coverage for `bootstrap.build_engine`'s except-block itself,
    exercised through `create_app` end-to-end (the test above only covers
    `load_court` raising `CourtLoaderError` in isolation): an unresolvable
    court name must surface all the way out of `create_app` -- which
    doesn't catch it itself, `build_engine` does -- as a `RuntimeError`
    naming the court, not start a process that would fail every job."""
    with pytest.raises(RuntimeError, match="does-not-exist"):
        create_app(
            Settings(
                state_dir=tmp_path / "state",
                court="does-not-exist",
                maparr=MaparrConfig(url="http://maparr.test"),
            )
        )
