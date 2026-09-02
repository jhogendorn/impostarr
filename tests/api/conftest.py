from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _skip_external_plugin_install(monkeypatch):
    """`create_app` always calls `bootstrap.build_engine(..., install_extensions=True)`,
    which calls `ensure_external_plugins` — even with an empty
    `extensions.sources` list (every test `Settings` here), it still shells
    out to `venv` + `pip install` per call, adding real wall-clock time for
    no effect (no specs to install). No-op it for this package's tests;
    nothing under test exercises plugin installation."""
    monkeypatch.setattr("impostarr.bootstrap.ensure_external_plugins", lambda *a, **k: None)
