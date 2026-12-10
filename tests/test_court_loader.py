"""Tests for `impostarr.dag.loader`: data-only wheel discovery of court
packages via `importlib.metadata`, and registry validation of the resulting
`CourtDocument`.

Fake court distributions are built as real wheel-shaped directory trees
(`<pkg>.dist-info/{METADATA,RECORD,entry_points.txt}` + the package dir) in
`tmp_path`, so `importlib.metadata.distributions(path=[...])` discovers and
parses them for real -- this genuinely exercises the metadata path rather
than mocking `entry_points()` return values. `loader._distributions` is the
only monkeypatched seam.
"""

from __future__ import annotations

import csv
import logging
import sys
import textwrap
from collections.abc import Sequence
from importlib.metadata import EntryPoint, distributions
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from impostarr.dag import loader as loader_mod
from impostarr.dag.document import CourtNode
from impostarr.dag.loader import (
    CourtLoaderError,
    Registry,
    build_registry,
    discover_court_documents,
    load_court,
    load_court_from_path,
)
from impostarr.dag.report import NodeReport
from impostarr.plugins.base import (
    AssetBundle,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.judge import ChildHandle, JudgePlugin
from impostarr.plugins.loader import LoadedPlugin


class FakeExpertPlugin(IdentifierPlugin):
    name = "fake-expert"
    version = "1.0.0"
    contract_version = 2
    config_model = None

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        return PluginResult(status="abstain", reason="fake")


class FakeConfigurableExpertConfig(BaseModel):
    base_url: str = "http://default.test"
    provider: str = "none"


class FakeConfigurableExpertPlugin(IdentifierPlugin):
    name = "fake-configurable-expert"
    version = "1.0.0"
    contract_version = 2
    config_model = FakeConfigurableExpertConfig

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        return PluginResult(status="abstain", reason="fake")


class FakeJudgeConfig(BaseModel):
    threshold: float = 0.5


class FakeJudgePlugin(JudgePlugin):
    name = "fake-judge"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = FakeJudgeConfig

    async def weigh(self, children: Sequence[ChildHandle], config: BaseModel) -> NodeReport:
        del children, config
        return NodeReport(node_path="court[0]", plugin=self.name, kind="judge", status="abstain", reason="fake")


def _registry() -> Registry:
    experts = [
        LoadedPlugin(plugin=FakeExpertPlugin(), config=None),
        LoadedPlugin(
            plugin=FakeConfigurableExpertPlugin(),
            config=FakeConfigurableExpertConfig(),
        ),
    ]
    judges = {"fake-judge": FakeJudgePlugin()}
    return build_registry(experts, judges)


def _find_node(node: CourtNode, plugin_name: str) -> CourtNode | None:
    if node.plugin == plugin_name:
        return node
    for child in node.hears:
        found = _find_node(child, plugin_name)
        if found is not None:
            return found
    return None


def _write_record(dist_info: Path, rows: list[tuple[str, str, str]]) -> None:
    with open(dist_info / "RECORD", "w", newline="") as f:
        writer = csv.writer(f)
        for row in rows:
            writer.writerow(row)


def _build_court_dist(
    tmp_path: Path,
    *,
    pkg: str = "fake_court",
    version: str = "1.0.0",
    court_yml: str,
    ep_name: str = "default",
    ep_target: str | None = None,
    extra_py_files: dict[str, int] | None = None,
    init_size: int = 0,
    omit_record: bool = False,
    write_target: bool = True,
) -> Path:
    """Builds a wheel-shaped install tree under `tmp_path` declaring one
    `impostarr.courts` entry point pointing at `<pkg>/court.yml`.

    `extra_py_files` maps relative-path -> byte size for additional `.py`
    files to ship: written to disk (RECORD's `files` property drops entries
    whose path doesn't exist) with that many bytes, matching RECORD's size
    field. `init_size` lets a test make `__init__.py` non-empty. `omit_record`
    skips writing RECORD entirely, so `Distribution.files` is `None` (real
    wheels without RECORD, or with a corrupted one, look like this).
    `write_target=False` declares the entry point without ever creating
    `<pkg>/court.yml` on disk, simulating a stale/broken pointer. `ep_target`
    overrides the entry point's right-hand side entirely (e.g. a dotted
    module pointer like `"other_pkg.sub:court.yml"`) while `pkg`'s own
    dist-info/RECORD/package dir are still built normally -- used to test
    entry points that don't point at their own declaring package.
    """
    dist_info = tmp_path / f"{pkg}-{version}.dist-info"
    dist_info.mkdir(parents=True)
    pkg_dir = tmp_path / pkg
    pkg_dir.mkdir()

    (dist_info / "METADATA").write_text(
        textwrap.dedent(f"""\
            Metadata-Version: 2.1
            Name: {pkg.replace('_', '-')}
            Version: {version}
            """)
    )
    target = ep_target if ep_target is not None else f"{pkg}:court.yml"
    (dist_info / "entry_points.txt").write_text(f"[impostarr.courts]\n{ep_name} = {target}\n")
    (pkg_dir / "__init__.py").write_text("x" * init_size)

    rows = [
        (f"{pkg}/__init__.py", "", str(init_size)),
        (f"{dist_info.name}/METADATA", "", ""),
        (f"{dist_info.name}/entry_points.txt", "", ""),
        (f"{dist_info.name}/RECORD", "", ""),
    ]
    if write_target:
        (pkg_dir / "court.yml").write_text(court_yml)
        rows.append((f"{pkg}/court.yml", "", str(len(court_yml.encode()))))
    for relpath, size in (extra_py_files or {}).items():
        (pkg_dir / relpath).write_bytes(b"x" * size)
        rows.append((f"{pkg}/{relpath}", "", str(size)))
    if not omit_record:
        _write_record(dist_info, rows)

    return tmp_path


def _patch_distributions(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(loader_mod, "_distributions", lambda: distributions(path=[str(path)]))


_HAPPY_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: fake-expert
    """)


# -- discovery ----------------------------------------------------------


def test_load_court_happy_path(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court("default", _registry())

    assert doc.name == "default"
    assert doc.root.plugin == "fake-judge"
    assert doc.root.hears[0].plugin == "fake-expert"


def test_load_court_never_calls_entry_point_load(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, path)

    def _boom(self: EntryPoint) -> Any:
        raise AssertionError("court loader must never call EntryPoint.load()")

    monkeypatch.setattr(EntryPoint, "load", _boom)

    doc = load_court("default", _registry())

    assert doc.name == "default"


# -- data-only enforcement -----------------------------------------------


def test_module_bearing_wheel_rejected_names_the_file(tmp_path, monkeypatch, caplog):
    """Rejection no longer aborts the whole call (see the isolation tests
    below) -- a lone offending distribution just yields zero documents,
    with the offending filename logged."""
    path = _build_court_dist(
        tmp_path, court_yml=_HAPPY_COURT_YML, extra_py_files={"plugin.py": 123}
    )
    _patch_distributions(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert "plugin.py" in caplog.text


def test_nonempty_init_rejected(tmp_path, monkeypatch, caplog):
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML, init_size=10)
    _patch_distributions(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert "__init__.py" in caplog.text


def test_missing_record_with_python_module_fails_closed(tmp_path, monkeypatch, caplog):
    path = _build_court_dist(
        tmp_path,
        court_yml=_HAPPY_COURT_YML,
        extra_py_files={"evil.py": 9},
        omit_record=True,
    )
    _patch_distributions(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert "RECORD" in caplog.text


def test_missing_record_with_no_extra_files_still_fails_closed(tmp_path, monkeypatch, caplog):
    """Unverifiable is not the same as compliant: a distribution with no
    RECORD is rejected even when nothing on disk looks suspicious, since
    there is no way to confirm it doesn't ship other modules."""
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML, omit_record=True)
    _patch_distributions(monkeypatch, path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert "RECORD" in caplog.text


def test_broken_wheel_is_skipped_good_court_still_loads(tmp_path, monkeypatch, caplog):
    """One bad community wheel must not take down discovery for everyone
    else: a distribution that fails the data-only check is logged and
    skipped, not raised, so a good court alongside it still loads."""
    _build_court_dist(
        tmp_path,
        pkg="bad_court",
        court_yml=_HAPPY_COURT_YML,
        extra_py_files={"evil.py": 9},
    )
    _build_court_dist(tmp_path, pkg="fake_court", court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, tmp_path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        doc = load_court("default", _registry())

    assert doc.name == "default"
    assert any("bad-court" in record.message for record in caplog.records)


# -- locate/read failures -------------------------------------------------


def test_missing_target_file_wrapped_as_court_loader_error(tmp_path):
    """`_read_court_text` must wrap FileNotFoundError/OSError as
    `CourtLoaderError` so the one-exception-family contract holds."""
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML, write_target=False)
    dist = next(iter(distributions(path=[str(path)])))

    with pytest.raises(CourtLoaderError, match="fake-court"):
        loader_mod._read_court_text(dist, "fake_court", "court.yml")


def test_missing_target_file_is_skipped_during_discovery(tmp_path, monkeypatch, caplog):
    _build_court_dist(
        tmp_path, pkg="broken_pointer", court_yml=_HAPPY_COURT_YML, write_target=False
    )
    _build_court_dist(tmp_path, pkg="fake_court", court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, tmp_path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        doc = load_court("default", _registry())

    assert doc.name == "default"
    assert any("broken-pointer" in record.message for record in caplog.records)


# -- duplicate/unknown court names -----------------------------------------


def test_duplicate_court_name_across_distributions_fails_closed(tmp_path, monkeypatch):
    _build_court_dist(tmp_path, pkg="fake_court_a", court_yml=_HAPPY_COURT_YML)
    _build_court_dist(tmp_path, pkg="fake_court_b", court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, tmp_path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "fake-court-a" in message
    assert "fake-court-b" in message


def test_unknown_court_name_lists_available(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError, match="default") as exc_info:
        load_court("nonexistent", _registry())

    assert "nonexistent" in str(exc_info.value)


# -- registry validation ---------------------------------------------------

_MISSING_EXPERT_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: missing-expert
    """)


def test_unknown_plugin_reference_names_path_and_lists_available(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_MISSING_EXPERT_COURT_YML)
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "court[0].hears[0]" in message
    assert "missing-expert" in message
    assert "fake-expert" in message


_BAD_CONFIG_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: not-a-number
        hears:
          - expert: fake-expert
    """)


def test_bad_judge_config_names_path_and_fields(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_BAD_CONFIG_COURT_YML)
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "court[0]" in message
    assert "threshold" in message


def test_build_registry_keys_experts_by_plugin_name():
    experts = [LoadedPlugin(plugin=FakeExpertPlugin(), config=None)]
    judges = {"fake-judge": FakeJudgePlugin()}

    registry = build_registry(experts, judges)

    assert set(registry.experts) == {"fake-expert"}
    assert set(registry.judges) == {"fake-judge"}


def test_discover_uses_real_distribution_metadata_api(tmp_path, monkeypatch):
    """Sanity check that the fixture itself is discoverable via the real
    `importlib.metadata` API, independent of our loader code."""
    path = _build_court_dist(tmp_path, court_yml=_HAPPY_COURT_YML)
    dists = list(distributions(path=[str(path)]))
    assert len(dists) == 1
    eps = [ep for ep in dists[0].entry_points if ep.group == "impostarr.courts"]
    assert len(eps) == 1
    assert eps[0].value == "fake_court:court.yml"


# -- config merge rule (spec: "Config merge rule") --------------------------

_CONFIGURABLE_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: fake-configurable-expert
            config:
              provider: court-provider
    """)


def test_operator_overlay_reaches_the_validated_node(tmp_path, monkeypatch):
    """A key present only in the operator's `experts.<name>` overlay (never
    in the court document's own `config:`) must still land on the
    registry-validated node."""
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court(
        "default",
        _registry(),
        expert_overrides={"fake-configurable-expert": {"base_url": "http://operator.test"}},
    )

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config["base_url"] == "http://operator.test"
    # The court document's own config for a key the overlay didn't touch
    # survives untouched.
    assert node.config["provider"] == "court-provider"


def test_operator_overlay_wins_on_conflict(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court(
        "default",
        _registry(),
        expert_overrides={"fake-configurable-expert": {"provider": "operator-provider"}},
    )

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config["provider"] == "operator-provider"


def test_overlay_for_expert_not_in_court_is_ignored(tmp_path, monkeypatch, caplog):
    """`settings.experts` may configure an expert this particular court
    never hears (e.g. leftover config from switching courts) -- it must not
    fail load, and must not appear anywhere in the resolved tree; a warning
    is logged so a genuine typo is still discoverable."""
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    with caplog.at_level(logging.WARNING, logger="impostarr.dag.loader"):
        doc = load_court(
            "default",
            _registry(),
            expert_overrides={"some-other-expert": {"base_url": "http://irrelevant.test"}},
        )

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config == {"provider": "court-provider"}  # untouched
    assert "some-other-expert" in caplog.text


def test_overlay_never_touches_judge_config(tmp_path, monkeypatch):
    """Overlays are keyed by expert plugin name and applied to expert nodes
    only -- an overlay key that happens to match a judge's plugin name must
    never reach the judge's config."""
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court(
        "default",
        _registry(),
        expert_overrides={"fake-judge": {"threshold": 0.99}},
    )

    assert doc.root.plugin == "fake-judge"
    assert doc.root.config == {"threshold": 0.7}


def test_no_overrides_leaves_court_config_as_authored(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court("default", _registry())

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config == {"provider": "court-provider"}


# -- secrets denylist (spec: "Secrets never live in court documents") -------

_SECRET_IN_DOCUMENT_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: fake-configurable-expert
            config:
              provider: court-provider
              api_key: sk-leaked-in-the-shared-document
    """)


def test_secret_key_in_court_document_config_rejected(tmp_path, monkeypatch):
    path = _build_court_dist(tmp_path, court_yml=_SECRET_IN_DOCUMENT_COURT_YML)
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "api_key" in message
    assert "secrets never live in court documents" in message
    assert "impostarr.yml experts:" in message
    assert "court[0].hears[0]" in message


def test_secret_key_in_operator_overlay_is_exempt(tmp_path, monkeypatch):
    """Secrets belong in the operator overlay -- an overlay-supplied
    `api_key` must NOT trigger the denylist, since it never appears in the
    shareable court document itself."""
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court(
        "default",
        _registry(),
        expert_overrides={"fake-configurable-expert": {"api_key": "sk-operator-secret"}},
    )

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config["api_key"] == "sk-operator-secret"


_SECRET_NESTED_IN_PROVIDERS_LIST_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: fake-configurable-expert
            config:
              provider: court-provider
              providers:
                - name: primary
                  base_url: http://ollama:11434/v1
                  api_key: sk-leaked-in-the-shared-document
    """)


def test_secret_key_nested_in_providers_list_rejected(tmp_path, monkeypatch):
    """Reviewer-reproduced bypass: the real LLM experts' config shape nests
    `api_key` inside `providers: [{...}, ...]` list elements, which the
    top-level-only scan never saw. The denylist must recurse through
    dicts AND lists, any depth, naming the nested key path."""
    path = _build_court_dist(
        tmp_path, court_yml=_SECRET_NESTED_IN_PROVIDERS_LIST_COURT_YML
    )
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "config.providers[0].api_key" in message
    assert "secrets never live in court documents" in message
    assert "impostarr.yml experts:" in message
    assert "court[0].hears[0]" in message


_SECRET_DOUBLY_NESTED_DICT_COURT_YML = textwrap.dedent("""\
    name: default
    court:
      - judge: fake-judge
        config:
          threshold: 0.7
        hears:
          - expert: fake-configurable-expert
            config:
              provider: court-provider
              auth:
                oauth:
                  token: sk-leaked-two-dicts-deep
    """)


def test_secret_key_doubly_nested_in_dicts_rejected(tmp_path, monkeypatch):
    path = _build_court_dist(
        tmp_path, court_yml=_SECRET_DOUBLY_NESTED_DICT_COURT_YML
    )
    _patch_distributions(monkeypatch, path)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court("default", _registry())

    message = str(exc_info.value)
    assert "config.auth.oauth.token" in message


def test_secret_key_nested_in_operator_overlay_still_exempt(tmp_path, monkeypatch):
    """Pins the exemption's ordering: the secrets check runs against the
    court document's OWN (pre-overlay) tree, then the overlay is merged in
    afterward -- so a nested secret arriving only via `expert_overrides`
    (e.g. an operator's own `providers:` failover list) must never be
    scanned at all, regardless of how deeply nested it is."""
    path = _build_court_dist(tmp_path, court_yml=_CONFIGURABLE_COURT_YML)
    _patch_distributions(monkeypatch, path)

    doc = load_court(
        "default",
        _registry(),
        expert_overrides={
            "fake-configurable-expert": {
                "providers": [{"name": "primary", "api_key": "sk-operator-nested-secret"}]
            }
        },
    )

    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config["providers"][0]["api_key"] == "sk-operator-nested-secret"


# -- find_spec fallback safety -----------------------------------------------
#
# Spec-review findings (reproduced, not theoretical): (1) `find_spec` on a
# DOTTED module name imports the parent package to resolve the submodule --
# a booby-trapped parent's __init__.py genuinely executes; (2) an unexpected
# exception anywhere in the fallback must still isolate just that one
# distribution, not blow up the whole discovery call; (3) an editable
# install's RECORD lists only the .pth redirect, so `_check_data_only`
# passes VACUOUSLY for the real package tree -- the fallback needs its own,
# stronger, on-disk check when it resolves a file outside of RECORD.


def _build_editable_style_dist(
    tmp_path: Path,
    *,
    pkg: str = "editable_court",
    version: str = "1.0.0",
    court_yml: str,
    extra_py_files: dict[str, int] | None = None,
) -> tuple[Path, Path]:
    """Builds a dist-info directory whose RECORD lists ONLY a `.pth`
    redirect -- matching this repo's own `uv sync` editable-install shape
    (`_locate_court_file`'s docstring) -- plus a SEPARATE real package
    directory elsewhere on disk, the way a `.pth` redirect points at `src/`
    rather than copying files into site-packages. Returns
    `(site_packages_dir, src_dir)`; callers pass `site_packages_dir` to
    `_patch_distributions` and add `src_dir` to `sys.path` via
    `monkeypatch.syspath_prepend` -- exactly the two steps a real editable
    install's `.pth` file would have done for you.
    """
    site_packages = tmp_path / "site-packages"
    dist_info = site_packages / f"{pkg}-{version}.dist-info"
    dist_info.mkdir(parents=True)
    src_dir = tmp_path / "src"
    pkg_dir = src_dir / pkg
    pkg_dir.mkdir(parents=True)

    (dist_info / "METADATA").write_text(
        textwrap.dedent(f"""\
            Metadata-Version: 2.1
            Name: {pkg.replace('_', '-')}
            Version: {version}
            """)
    )
    (dist_info / "entry_points.txt").write_text(f"[impostarr.courts]\ndefault = {pkg}:court.yml\n")
    (site_packages / f"_editable_impl_{pkg}.pth").write_text(str(src_dir))

    (pkg_dir / "__init__.py").write_text("")
    (pkg_dir / "court.yml").write_text(court_yml)
    for relpath, size in (extra_py_files or {}).items():
        (pkg_dir / relpath).write_bytes(b"x" * size)

    _write_record(
        dist_info,
        [
            (f"_editable_impl_{pkg}.pth", "", ""),
            (f"{dist_info.name}/METADATA", "", ""),
            (f"{dist_info.name}/entry_points.txt", "", ""),
            (f"{dist_info.name}/RECORD", "", ""),
        ],
    )
    return site_packages, src_dir


def test_dotted_module_missing_record_path_never_imports_parent(tmp_path, monkeypatch, caplog):
    """A court entry point pointing at a DOTTED module (`pkg.sub:court.yml`)
    whose RECORD-derived path is missing must be rejected without ever
    calling `find_spec` -- `find_spec("pkg.sub")` has to import `pkg` first
    to discover where `sub` lives, so a malicious/broken parent package's
    `__init__.py` would genuinely execute. Proven here with a booby-trapped
    parent that writes a sentinel file if imported."""
    sentinel = tmp_path / "evil_executed.txt"
    site_dir = tmp_path / "site"
    evil_pkg_dir = site_dir / "evil_parent"
    evil_pkg_dir.mkdir(parents=True)
    (evil_pkg_dir / "__init__.py").write_text(
        f"open({str(sentinel)!r}, 'w').write('EVIL __init__ EXECUTED')\n"
    )
    (evil_pkg_dir / "sub").mkdir()
    (evil_pkg_dir / "sub" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(site_dir))

    dist_path = _build_court_dist(
        tmp_path / "dist",
        pkg="dotted_pointer",
        court_yml=_HAPPY_COURT_YML,
        ep_target="evil_parent.sub:court.yml",
        write_target=False,
    )
    _patch_distributions(monkeypatch, dist_path)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert not sentinel.exists(), "parent package's __init__.py was imported/executed"
    assert "evil_parent" not in sys.modules
    assert "cannot locate court.yml for dotted module" in caplog.text
    assert "evil_parent.sub" in caplog.text


def test_fallback_unexpected_exception_isolates_distribution(tmp_path, monkeypatch, caplog):
    """Any unexpected exception raised anywhere in the fallback (not just
    the deliberate, already-typed `CourtLoaderError`s) must still isolate
    just the one distribution -- proven by making the `find_spec` seam
    raise an arbitrary exception."""
    _build_court_dist(
        tmp_path, pkg="broken_fallback", court_yml=_HAPPY_COURT_YML, write_target=False
    )
    _build_court_dist(tmp_path, pkg="fake_court", court_yml=_HAPPY_COURT_YML)
    _patch_distributions(monkeypatch, tmp_path)

    def _boom(module_name: str) -> Any:
        raise RuntimeError(f"boom: {module_name}")

    monkeypatch.setattr(loader_mod, "_find_spec", _boom)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        doc = load_court("default", _registry())

    assert doc.name == "default"
    assert any("broken-fallback" in record.message for record in caplog.records)


def test_editable_install_on_disk_data_only_enforced(tmp_path, monkeypatch, caplog):
    """The core reviewer finding: under an editable install, RECORD lists
    only the `.pth` redirect, so `_check_data_only`'s RECORD-only scan
    passes VACUOUSLY for the whole distribution -- verified live against
    this repo's own `uv sync` venv. When the fallback resolves a court file
    outside of RECORD, it must re-apply the data-only rule against the
    real, resolved package directory on disk."""
    site_packages, src_dir = _build_editable_style_dist(
        tmp_path,
        pkg="editable_evil",
        court_yml=_HAPPY_COURT_YML,
        extra_py_files={"evil.py": 12},
    )
    monkeypatch.syspath_prepend(str(src_dir))
    _patch_distributions(monkeypatch, site_packages)

    with caplog.at_level(logging.ERROR, logger="impostarr.dag.loader"):
        documents = discover_court_documents()

    assert documents == []
    assert "evil.py" in caplog.text


def test_editable_install_clean_package_still_loads(tmp_path, monkeypatch):
    """The positive case: an editable-shaped install whose resolved package
    directory genuinely contains only the 0-byte `__init__.py` and the
    court document must still load via the fallback -- mirrors what
    `tests/test_court_default.py` proves against the real
    `impostarr_court_default` package in this repo's own venv."""
    site_packages, src_dir = _build_editable_style_dist(
        tmp_path, pkg="editable_clean", court_yml=_HAPPY_COURT_YML
    )
    monkeypatch.syspath_prepend(str(src_dir))
    _patch_distributions(monkeypatch, site_packages)

    doc = load_court("default", _registry())

    assert doc.name == "default"


# -- path-based loading (evaluate harness Task 6) ---------------------------
#
# `load_court_from_path` bypasses entry-point discovery entirely -- these
# tests reuse the exact same court-yml fixtures as the entry-point tests
# above so a shared assertion (error text, merged config) proves the two
# loading paths run the identical validation pipeline, not a parallel
# reimplementation of it.


def test_load_court_from_path_happy_path_merges_overrides(tmp_path):
    path = tmp_path / "court.yml"
    path.write_text(_CONFIGURABLE_COURT_YML)

    doc = load_court_from_path(
        path,
        _registry(),
        expert_overrides={"fake-configurable-expert": {"base_url": "http://operator.test"}},
    )

    assert doc.name == "default"
    node = _find_node(doc.root, "fake-configurable-expert")
    assert node is not None
    assert node.config["base_url"] == "http://operator.test"
    # The court document's own config for a key the overlay didn't touch
    # survives untouched, exactly as the entry-point path proves in
    # test_operator_overlay_reaches_the_validated_node.
    assert node.config["provider"] == "court-provider"


def test_load_court_from_path_and_entry_point_secret_error_are_identical(tmp_path, monkeypatch):
    """Strictly stronger than asserting individual substrings: both loaders
    must raise the exact same error text for the exact same document,
    proving `_resolve_document` is truly shared rather than a parallel
    reimplementation that merely happens to mention the same words."""
    dist_dir = tmp_path / "dist"
    dist_path = _build_court_dist(dist_dir, court_yml=_SECRET_IN_DOCUMENT_COURT_YML)
    _patch_distributions(monkeypatch, dist_path)
    path = tmp_path / "court.yml"
    path.write_text(_SECRET_IN_DOCUMENT_COURT_YML)

    with pytest.raises(CourtLoaderError) as entry_point_exc:
        load_court("default", _registry())
    with pytest.raises(CourtLoaderError) as path_exc:
        load_court_from_path(path, _registry())

    assert str(entry_point_exc.value) == str(path_exc.value)


def test_load_court_from_path_unknown_expert_fails_registry_validation(tmp_path):
    path = tmp_path / "court.yml"
    path.write_text(_MISSING_EXPERT_COURT_YML)

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _registry())

    message = str(exc_info.value)
    assert "court[0].hears[0]" in message
    assert "missing-expert" in message
    assert "fake-expert" in message


def test_load_court_from_path_never_scans_distributions(tmp_path, monkeypatch):
    """The data-only wheel-scan machinery (`_distributions`) must never run
    for a path court -- the file IS the entire package content, so there's
    nothing to scan. Proven by making `_distributions` blow up if called."""

    def _boom():
        raise AssertionError("path-based loading must never enumerate distributions")

    monkeypatch.setattr(loader_mod, "_distributions", _boom)
    path = tmp_path / "court.yml"
    path.write_text(_HAPPY_COURT_YML)

    doc = load_court_from_path(path, _registry())

    assert doc.name == "default"


def test_load_court_from_path_missing_file_wrapped_as_court_loader_error(tmp_path):
    path = tmp_path / "missing.yml"

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _registry())

    assert "missing.yml" in str(exc_info.value)


def test_load_court_from_path_malformed_yaml_wrapped_as_court_loader_error(tmp_path):
    """A raw `yaml.YAMLError` (malformed YAML, not just bad court-document
    grammar) must not escape `load_court_from_path` -- this is the most
    likely real-world failure of a hand-edited `--court somefile.yml`."""
    path = tmp_path / "court.yml"
    path.write_text("name: default\ncourt: [\n")

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _registry())

    assert str(path) in str(exc_info.value)


def test_load_court_from_path_bad_grammar_wrapped_as_court_loader_error(tmp_path):
    """Valid YAML, invalid court-document grammar raises a bare
    `CourtDocumentError` from `parse_court_document` -- which is the PARENT
    of `CourtLoaderError`, not a subclass, so it would NOT be caught by a
    bootstrap `except CourtLoaderError` unless `load_court_from_path`
    wraps it itself."""
    path = tmp_path / "court.yml"
    path.write_text("name: default\ncourt: []\n")

    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _registry())

    assert str(path) in str(exc_info.value)


# -- scoped_children: who may scope ---------------------------------------


class FakeScopedExpertPlugin(FakeExpertPlugin):
    name = "fake-scoped-expert"
    accepts_scope = True


class FakeScopingJudge(FakeJudgePlugin):
    name = "fake-scoping-judge"
    pure = False
    order_sensitive = True
    scoped_children = (1,)


class FakeEagerScopingJudge(FakeScopingJudge):
    name = "fake-eager-scoping-judge"
    order_sensitive = False


def _scoping_registry() -> Registry:
    experts = [
        LoadedPlugin(plugin=FakeExpertPlugin(), config=None),
        LoadedPlugin(plugin=FakeScopedExpertPlugin(), config=None),
    ]
    judges = {
        j.name: j
        for j in (FakeJudgePlugin(), FakeScopingJudge(), FakeEagerScopingJudge())
    }
    return build_registry(experts, judges)


def _scoping_court(tmp_path: Path, judge: str, second: str) -> Path:
    path = tmp_path / "court.yml"
    path.write_text(
        textwrap.dedent(
            f"""\
            name: default
            court:
              - judge: {judge}
                hears:
                  - expert: fake-expert
                  - {second}
            """
        )
    )
    return path


def test_scoped_child_that_accepts_scope_loads(tmp_path):
    path = _scoping_court(tmp_path, "fake-scoping-judge", "expert: fake-scoped-expert")
    assert load_court_from_path(path, _scoping_registry()).root.plugin == "fake-scoping-judge"


@pytest.mark.parametrize(
    ("judge", "second", "message"),
    [
        ("fake-scoping-judge", "expert: fake-expert", "does not accept a scope"),
        (
            "fake-scoping-judge",
            "{judge: fake-judge, hears: [{expert: fake-scoped-expert}]}",
            "must be an expert node",
        ),
        ("fake-eager-scoping-judge", "expert: fake-scoped-expert", "order_sensitive"),
    ],
)
def test_scoped_child_refused(tmp_path, judge, second, message):
    path = _scoping_court(tmp_path, judge, second)
    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _scoping_registry())
    assert "court[0]" in str(exc_info.value)
    assert message in str(exc_info.value)


def test_missing_scoped_child_refused(tmp_path):
    path = tmp_path / "court.yml"
    path.write_text("name: default\ncourt:\n  - judge: fake-scoping-judge\n    hears:\n"
                    "      - expert: fake-expert\n")
    with pytest.raises(CourtLoaderError) as exc_info:
        load_court_from_path(path, _scoping_registry())
    assert "must be an expert node" in str(exc_info.value)
