from __future__ import annotations

import hashlib
import logging
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any

import pytest

from impostarr.plugins import loader
from impostarr.plugins.base import CONTRACT_VERSION
from impostarr.plugins.loader import ENTRY_POINT_GROUP, PluginLoadError
from impostarr_expert_claim_verifier import ClaimVerifierPlugin
from impostarr_expert_subs_llm import SubsLlmPlugin
from impostarr_expert_transcript_llm import TranscriptLlmPlugin
from impostarr_expert_whisper_subs import WhisperSubsPlugin
from tests.plugins.fake_plugin import BrokenFakePlugin, FakePlugin, NoConfigFakePlugin


@dataclass
class FakeEntryPoint:
    name: str
    _target: Any

    def load(self) -> Any:
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


class NotAPlugin:
    """A class that instantiates fine but isn't an `IdentifierPlugin`."""

    name = "not-a-plugin"
    version = "0.0.0"
    config_model = None


def _patch_entry_points(monkeypatch, entry_points: list[FakeEntryPoint]) -> None:
    monkeypatch.setattr(loader, "entry_points", lambda group=None: entry_points)


def test_load_plugins_discovers_via_entry_point(monkeypatch):
    _patch_entry_points(monkeypatch, [FakeEntryPoint("fake", FakePlugin)])

    loaded = loader.load_plugins()

    assert len(loaded) == 1
    assert isinstance(loaded[0].plugin, FakePlugin)
    assert loaded[0].config.confidence == 0.9  # FakePluginConfig default -- the ONLY source now


def test_load_plugins_refuses_a_stale_contract_version(monkeypatch):
    """A v1 expert handed contract-v2 maparr documents doesn't fail, it
    quietly identifies the wrong episodes -- so this is the one loader
    failure that propagates instead of being logged and skipped."""

    class StaleContractPlugin(FakePlugin):
        name = "stale"
        version = "0.9.0"
        contract_version = 1

    _patch_entry_points(monkeypatch, [FakeEntryPoint("stale", StaleContractPlugin)])

    with pytest.raises(PluginLoadError) as excinfo:
        loader.load_plugins()

    message = str(excinfo.value)
    assert "stale" in message
    assert "0.9.0" in message
    assert "contract_version=1" in message
    assert str(CONTRACT_VERSION) in message


def test_in_tree_experts_declare_the_current_contract_version():
    for plugin_cls in (WhisperSubsPlugin, SubsLlmPlugin, TranscriptLlmPlugin):
        assert plugin_cls.contract_version == CONTRACT_VERSION


def test_loader_survives_entry_point_load_error(monkeypatch, caplog):
    _patch_entry_points(
        monkeypatch,
        [
            FakeEntryPoint("broken", ImportError("no such module")),
            FakeEntryPoint("fake", FakePlugin),
        ],
    )

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_plugins()

    assert len(loaded) == 1
    assert isinstance(loaded[0].plugin, FakePlugin)
    assert any("broken" in record.message for record in caplog.records)


def test_loader_survives_instantiation_error(monkeypatch, caplog):
    _patch_entry_points(
        monkeypatch,
        [
            FakeEntryPoint("broken", BrokenFakePlugin),
            FakeEntryPoint("fake", FakePlugin),
        ],
    )

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_plugins()

    assert len(loaded) == 1
    assert isinstance(loaded[0].plugin, FakePlugin)


def test_loader_skips_non_identifier_plugin_instance(monkeypatch, caplog):
    _patch_entry_points(monkeypatch, [FakeEntryPoint("wrong-type", NotAPlugin)])

    with caplog.at_level(logging.ERROR, logger="impostarr.plugins.loader"):
        loaded = loader.load_plugins()

    assert loaded == []
    assert any("wrong-type" in record.message for record in caplog.records)


def test_loader_instantiates_bare_when_no_config_model(monkeypatch):
    _patch_entry_points(monkeypatch, [FakeEntryPoint("no-config", NoConfigFakePlugin)])

    loaded = loader.load_plugins()

    assert len(loaded) == 1
    assert isinstance(loaded[0].plugin, NoConfigFakePlugin)
    assert loaded[0].plugin.config is None


def test_real_entry_points_resolve_both_bundled_plugins():
    """Non-mocked: reads the actual `impostarr.experts` entry-point group
    as installed (editable install), confirming all bundled plugin packages
    (`impostarr_expert_whisper_subs`, `impostarr_expert_subs_llm`,
    `impostarr_expert_transcript_llm`) register and load correctly from
    their new, standalone-package module paths."""
    eps = {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}

    assert set(eps) == {"whisper-subs", "subs-llm", "transcript-llm", "claim-verifier"}
    assert eps["whisper-subs"].load() is WhisperSubsPlugin
    assert eps["subs-llm"].load() is SubsLlmPlugin
    assert eps["transcript-llm"].load() is TranscriptLlmPlugin
    assert eps["claim-verifier"].load() is ClaimVerifierPlugin


# -- ensure_external_plugins ------------------------------------------------


def _hash(specs: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(specs)).encode()).hexdigest()


def _existing_venv(venv_dir):
    python = venv_dir / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    return python


def test_ensure_external_plugins_noop_on_empty_specs(tmp_path, monkeypatch):
    venv_dir = tmp_path / "venv"

    def fake_run(*args, **kwargs):
        raise AssertionError("subprocess should not be called for empty specs")

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins([], tmp_path, venv_dir)

    assert not (tmp_path / "plugins.lock").exists()
    assert not venv_dir.exists()


def test_ensure_external_plugins_noop_on_unchanged_hash(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0", "pkg-b==2.0"]
    (tmp_path / "plugins.lock").write_text(_hash(specs))
    venv_dir = tmp_path / "venv"

    def fake_run(*args, **kwargs):
        raise AssertionError("subprocess should not be called when hash is unchanged")

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)


def test_ensure_external_plugins_creates_venv_before_install_when_missing(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"
    calls = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "venv" in cmd:
            _existing_venv(venv_dir)
        return FakeResult()

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)

    assert len(calls) == 2
    venv_cmd, venv_kwargs = calls[0]
    install_cmd, install_kwargs = calls[1]
    # stdlib venv, and --without-pip: the overlay only has to hold packages,
    # a bundled pip would be a second ~12 MB copy on the /config volume.
    assert venv_cmd[1:] == ["-m", "venv", "--without-pip", str(venv_dir)]
    assert venv_kwargs["timeout"] == 300
    # pip is driven from the base interpreter, since the app's own venv has
    # none, and `--python` must precede the subcommand.
    assert install_cmd[1:3] == ["-m", "pip"]
    assert install_cmd[3] == "--python"
    assert install_cmd[4] == str(venv_dir / "bin" / "python")
    assert install_cmd[5] == "install"
    assert "pkg-a==1.0" in install_cmd
    assert install_kwargs["timeout"] == 300

    lock_path = tmp_path / "plugins.lock"
    assert lock_path.read_text().strip() == _hash(specs)


def test_ensure_external_plugins_skips_venv_creation_when_present(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"
    venv_python = _existing_venv(venv_dir)
    calls = []

    class FakeResult:
        returncode = 0

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return FakeResult()

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)

    assert len(calls) == 1
    assert calls[0][1:3] == ["-m", "pip"]
    assert calls[0][4] == str(venv_python)
    assert calls[0][5] == "install"
    assert (tmp_path / "plugins.lock").read_text().strip() == _hash(specs)


def test_ensure_external_plugins_venv_creation_failure_aborts(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"
    calls = []

    class FakeResult:
        returncode = 1

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return FakeResult()

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)

    assert len(calls) == 1  # install never attempted
    assert not (tmp_path / "plugins.lock").exists()


def test_ensure_external_plugins_install_failure_does_not_write_lock_or_raise(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"
    _existing_venv(venv_dir)

    class FakeResult:
        returncode = 1

    monkeypatch.setattr(loader.subprocess, "run", lambda cmd, **kwargs: FakeResult())

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)  # must not raise

    assert not (tmp_path / "plugins.lock").exists()


def test_ensure_external_plugins_install_timeout_does_not_write_lock_or_raise(tmp_path, monkeypatch):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"
    _existing_venv(venv_dir)

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 300))

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)  # must not raise

    assert not (tmp_path / "plugins.lock").exists()


def test_ensure_external_plugins_venv_creation_timeout_does_not_write_lock_or_raise(
    tmp_path, monkeypatch
):
    specs = ["pkg-a==1.0"]
    venv_dir = tmp_path / "venv"  # missing -> venv creation attempted first

    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 300))

    monkeypatch.setattr(loader.subprocess, "run", fake_run)

    loader.ensure_external_plugins(specs, tmp_path, venv_dir)  # must not raise

    assert not (tmp_path / "plugins.lock").exists()


# -- activate_plugin_overlay -------------------------------------------------


def test_activate_plugin_overlay_appends_existing_site_packages(tmp_path, monkeypatch):
    venv_dir = tmp_path / "venv"
    site_packages = venv_dir / "lib" / "python3.12" / "site-packages"
    site_packages.mkdir(parents=True)
    monkeypatch.setattr(sys, "path", list(sys.path))

    loader.activate_plugin_overlay(venv_dir)

    assert str(site_packages) in sys.path


def test_activate_plugin_overlay_noop_when_missing(tmp_path, monkeypatch):
    venv_dir = tmp_path / "venv"  # never created
    monkeypatch.setattr(sys, "path", list(sys.path))
    before = list(sys.path)

    loader.activate_plugin_overlay(venv_dir)

    assert sys.path == before
