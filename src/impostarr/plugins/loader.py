"""Identifier plugin discovery/loading and the boot-time external installer.

`load_plugins` discovers `IdentifierPlugin` subclasses via the
`impostarr.experts` entry-point group and instantiates each with its
`config_model`'s own defaults (`plugin_cls(config=config_model())`), or bare
(`plugin_cls()`) when `config_model` is `None`. These are prototype
instances the registry keys by name/class/version -- actual per-node config
is a call-site value the court executor applies fresh
(`dag/executor.py`'s `_run_expert` builds a new instance per node from the
court document's `config:`, itself already merged with
`Settings.experts[name]` by `dag.loader.load_court`'s "Config merge rule"),
so nothing here reads operator settings anymore; `load_plugins` takes no
`Settings` argument. A single plugin's discovery/instantiation failure
(import error, bad class, wrong type) is logged and skipped, never crashes
the loader.

A discovered expert's `contract_version` is the one failure `load_plugins`
does NOT swallow: a plugin written against contract v1 (season/episode
numbers) that is handed contract v2's maparr documents doesn't fail, it
quietly identifies the wrong episodes -- so a mismatch raises
`PluginLoadError` naming the plugin and both versions, and the process
refuses to start rather than running a court whose leaves silently misread
their input.

`ensure_external_plugins` installs pinned external plugin distributions
(`Settings.extensions.sources`) into a dedicated venv overlay (spec:
"installed at container boot into a dedicated venv overlay persisted under
`/config/plugins/venv`"), gated on a lock-hash of the sorted spec list so
unchanged specs are a no-op on every boot after the first.

It drives **stdlib venv + pip**, not uv. uv is faster, but this runs once
per spec change behind that lock hash, so its speed buys nothing -- and
shipping it cost a 49.7 MB static binary (~29 MB compressed, the image's
third-largest layer) purely so the app could resolve packages at boot.
`ensurepip` is in the `python:3.12-slim` base whether we want it or not,
so pip is already paid for.

Two details matter. The overlay is created `--without-pip`: it only needs
to *hold* packages, and a bundled pip would put ~12 MB of second copy on
the /config PVC. And pip is invoked from the BASE interpreter
(`sys.base_prefix`), not `sys.executable` -- the app runs out of a
uv-created venv that has no pip in it. `pip --python <overlay>/bin/python`
then targets the overlay explicitly rather than the app's own
environment, so a plugin's dependencies can never shadow the app's.

`activate_plugin_overlay` puts that overlay's site-packages on `sys.path`
so entry points installed into it become discoverable. It is intentionally
NOT called by `load_plugins` — wiring extraction/discovery order is the
composition root's job (`main.py`), which must call it before
`load_plugins` at startup.

`load_judges` mirrors `load_plugins`' discovery/error-handling shape for
the `impostarr.judges` entry-point group, but judges are stateless
(`JudgePlugin.weigh` takes `config` per call rather than binding it at
construction, per `plugins/judge.py`'s docstring), so there is no
per-plugin `Settings` config to thread through at load time: the registry
is just `{entry point name: bare JudgePlugin instance}`. As with
`load_plugins`, one judge's discovery/instantiation failure or wrong-type
result is logged and skipped, never crashes the loader.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import sys
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path

from pydantic import BaseModel

from .base import CONTRACT_VERSION, IdentifierPlugin
from .judge import JudgePlugin

logger = logging.getLogger(__name__)


class PluginLoadError(Exception):
    """A discovered expert cannot be loaded safely (today: a
    `contract_version` mismatch). Unlike every other failure in this
    module, this one propagates."""


ENTRY_POINT_GROUP = "impostarr.experts"
JUDGE_ENTRY_POINT_GROUP = "impostarr.judges"
LOCK_FILENAME = "plugins.lock"
INSTALL_TIMEOUT_S = 300


@dataclass
class LoadedPlugin:
    plugin: IdentifierPlugin
    config: BaseModel | None


def load_plugins() -> list[LoadedPlugin]:
    loaded: list[LoadedPlugin] = []
    eps = list(entry_points(group=ENTRY_POINT_GROUP))

    for ep in eps:
        try:
            plugin_cls = ep.load()
        except Exception:
            logger.exception("failed to load identifier plugin entry point %r", ep.name)
            continue

        try:
            config_model = getattr(plugin_cls, "config_model", None)
            config = config_model() if config_model is not None else None
            plugin = plugin_cls(config=config) if config_model is not None else plugin_cls()
        except Exception:
            logger.exception("failed to instantiate identifier plugin %r", ep.name)
            continue

        if not isinstance(plugin, IdentifierPlugin):
            logger.error(
                "entry point %r did not produce an IdentifierPlugin instance: %r", ep.name, plugin
            )
            continue

        # `IdentifierPlugin` declares `contract_version = 1`, and the
        # isinstance check above already passed, so the attribute is there.
        if plugin.contract_version != CONTRACT_VERSION:
            raise PluginLoadError(
                f"expert {plugin.name!r} (version {plugin.version}) declares "
                f"contract_version={plugin.contract_version}, but this Impostarr "
                f"speaks contract version {CONTRACT_VERSION}"
            )

        loaded.append(LoadedPlugin(plugin=plugin, config=config))

    return loaded


def load_judges() -> dict[str, JudgePlugin]:
    judges: dict[str, JudgePlugin] = {}
    eps = list(entry_points(group=JUDGE_ENTRY_POINT_GROUP))

    for ep in eps:
        try:
            judge_cls = ep.load()
        except Exception:
            logger.exception("failed to load judge plugin entry point %r", ep.name)
            continue

        try:
            judge = judge_cls()
        except Exception:
            logger.exception("failed to instantiate judge plugin %r", ep.name)
            continue

        if not isinstance(judge, JudgePlugin):
            logger.error(
                "entry point %r did not produce a JudgePlugin instance: %r", ep.name, judge
            )
            continue

        judges[ep.name] = judge

    return judges


def _base_python() -> str:
    """Interpreter that has pip.

    NOT `sys.executable`: the app runs from a uv-created venv, which has no
    pip in it. `sys.base_prefix` is the interpreter that venv was built
    from -- the base image's, where `ensurepip` put pip.
    """
    return str(Path(sys.base_prefix) / "bin" / "python3")


def _run_install(cmd: list[str]) -> bool:
    """Run an install subprocess; True on rc==0, False (logged) on nonzero rc or timeout."""
    try:
        result = subprocess.run(cmd, check=False, timeout=INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.error("plugin install timed out after %ss: %s", INSTALL_TIMEOUT_S, cmd)
        return False
    if result.returncode != 0:
        logger.error("plugin install failed (rc=%s): %s", result.returncode, cmd)
        return False
    return True


def ensure_external_plugins(specs: list[str], state_dir: Path, venv_dir: Path) -> None:
    """Install pinned external plugin specs into the venv overlay, skipping
    when unchanged.

    Lock hash is sha256 over the sorted spec list, stored at
    `<state_dir>/plugins.lock`. On failure (nonzero rc or timeout) at either
    step, logs and leaves the lock file untouched so the app continues
    without the plugin(s) rather than crashing or retrying every boot.
    """
    if not specs:
        return

    lock_path = state_dir / LOCK_FILENAME
    digest = hashlib.sha256("\n".join(sorted(specs)).encode()).hexdigest()

    if lock_path.exists() and lock_path.read_text().strip() == digest:
        return

    base_python = _base_python()
    venv_python = venv_dir / "bin" / "python"
    if not venv_python.exists() and not _run_install(
        [base_python, "-m", "venv", "--without-pip", str(venv_dir)]
    ):
        return

    # `--python` must precede the subcommand; pip rejects it after `install`.
    if not _run_install(
        [
            base_python,
            "-m",
            "pip",
            "--python",
            str(venv_python),
            "install",
            "--disable-pip-version-check",
            "--no-input",
            *specs,
        ]
    ):
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(digest)


def activate_plugin_overlay(venv_dir: Path) -> None:
    """Append the plugin venv overlay's site-packages dir to `sys.path`.

    The pythonX.Y segment is discovered by globbing rather than hardcoded,
    since the overlay's interpreter version isn't otherwise known here. A
    no-op when the overlay (or its site-packages dir) doesn't exist yet —
    e.g. no external plugins configured, or install hasn't run.
    """
    matches = sorted(venv_dir.glob("lib/python3.*/site-packages"))
    if not matches:
        return
    site_packages = str(matches[-1])
    if site_packages not in sys.path:
        sys.path.append(site_packages)
