from __future__ import annotations

from impostarr.config import Settings
from impostarr.dag.document import CourtNode
from impostarr.dag.loader import build_registry
from impostarr.main import _build_interim_court
from impostarr.plugins.loader import load_judges, load_plugins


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
