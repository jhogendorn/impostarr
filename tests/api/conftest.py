from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _skip_external_plugin_install(monkeypatch):
    """`create_app` always calls `bootstrap.build_engine(..., install_extensions=True)`,
    which calls `ensure_external_plugins` — a no-op when `extensions.sources`
    is empty (every test `Settings` here), so this patch isn't saving any
    real wall-clock time today. It exists so this package's tests never
    accidentally shell out to `venv`/`pip install` if a future test sets a
    non-empty `extensions.sources`, and it targets
    `impostarr.bootstrap.ensure_external_plugins` specifically because
    that's where the call lives now, after the composition-root
    extraction — patching the old `impostarr.main.ensure_external_plugins`
    location would silently no-op nothing and raise `AttributeError`."""
    monkeypatch.setattr("impostarr.bootstrap.ensure_external_plugins", lambda *a, **k: None)
