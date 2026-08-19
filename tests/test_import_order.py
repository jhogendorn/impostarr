"""Pins the import-cycle fix from `impostarr/candidates.py` (see its
docstring for the full rationale): each of these orderings used to raise
`ImportError: cannot import name '...' from partially initialized module`
before `NormalizedCandidate` moved out of `normalize.py` into the
dependency-free `candidates.py` leaf module. Any future import edge from
`dag/report.py` back into `normalize.py` or `plugins/base.py` reopens the
cycle and breaks these tests first.

Each ordering runs in a fresh subprocess (not `importlib.reload`) because
the cycle only manifests on a module's *first* import in a process — once
`sys.modules` is warm, re-importing never reproduces it.
"""

from __future__ import annotations

import subprocess
import sys


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_dag_then_plugins():
    result = _run("import impostarr.dag; import impostarr.plugins")
    assert result.returncode == 0, result.stderr


def test_plugins_then_dag():
    result = _run("import impostarr.plugins; import impostarr.dag")
    assert result.returncode == 0, result.stderr


def test_normalize_then_plugins_judge():
    result = _run("import impostarr.normalize; import impostarr.plugins.judge")
    assert result.returncode == 0, result.stderr


def test_plugins_judge_alone():
    result = _run("import impostarr.plugins.judge")
    assert result.returncode == 0, result.stderr
