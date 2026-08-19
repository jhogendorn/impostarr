from __future__ import annotations

from impostarr.config import Settings
from impostarr.dag.document import CourtNode
from impostarr.dag.loader import build_registry
from impostarr.main import _build_interim_court, _warn_unenforced_daily_budgets
from impostarr.plugins.base import (
    AssetBundle,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.loader import LoadedPlugin, load_judges, load_plugins


def _find_node(node: CourtNode, plugin_name: str) -> CourtNode | None:
    if node.plugin == plugin_name:
        return node
    for child in node.hears:
        found = _find_node(child, plugin_name)
        if found is not None:
            return found
    return None


def test_interim_court_carries_operator_expert_config_forward():
    """Regression: `_run_expert` builds an expert's config purely from its
    court-node `config:`, never from the registry's prototype instance --
    so the interim court's static YAML (empty `config: {}` per expert) was
    silently dropping `Settings.plugins.identifiers[name].options` (e.g. the
    real deployment's ollama `base_url`), leaving both LLM experts abstain
    "no LLM configured" on every job."""
    settings = Settings(
        plugins={
            "identifiers": {
                "subs-llm": {"options": {"base_url": "http://fake-ollama.test:11434"}},
            }
        }
    )
    registry = build_registry(load_plugins(settings), load_judges())

    doc = _build_interim_court(settings, registry)

    node = _find_node(doc.root, "subs-llm")
    assert node is not None
    assert node.config["base_url"] == "http://fake-ollama.test:11434"


def test_interim_court_expert_without_settings_options_keeps_config_model_defaults():
    """No operator override configured -> the expert node still carries its
    config_model's own defaults forward (not an empty {}), since
    `load_plugins` always builds a full config instance."""
    settings = Settings()
    registry = build_registry(load_plugins(settings), load_judges())

    doc = _build_interim_court(settings, registry)

    node = _find_node(doc.root, "whisper-subs")
    assert node is not None
    assert node.config["min_lines"] == 20


class _FakeExpert(IdentifierPlugin):
    version = "1.0.0"

    def __init__(self, name: str) -> None:
        super().__init__(config=None)
        self.name = name

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        raise NotImplementedError


def test_warn_unenforced_daily_budgets_logs_once_per_budgeted_expert(caplog):
    """Regression coverage for the startup warning: an operator relying on
    `PluginConfig.daily_budget` (unenforced by the court engine, see
    config.py's docstring and docs/BACKLOG.md item 5) must be told at
    startup, not left to discover it via an unexpectedly large provider
    bill."""
    budgeted = LoadedPlugin(
        plugin=_FakeExpert("fake-budgeted"), weight=1.0, config=None, daily_budget=500
    )
    unbudgeted = LoadedPlugin(
        plugin=_FakeExpert("fake-unbudgeted"), weight=1.0, config=None, daily_budget=None
    )

    with caplog.at_level("WARNING"):
        _warn_unenforced_daily_budgets([budgeted, unbudgeted])

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "fake-budgeted" in warnings[0].getMessage()
    assert "daily_budget=500" in warnings[0].getMessage()
    assert "fake-unbudgeted" not in caplog.text
