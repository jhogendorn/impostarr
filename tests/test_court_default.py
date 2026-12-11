"""Tests for `impostarr_court_default`, the data-only court package that
ships in the image and is resolved through the same real `impostarr.courts`
entry-point discovery path any community court would use (see
`docs/specs/2026-08-19-court-design.md`'s "Court distribution" section).

No fakes: `load_court` here reads the REAL installed entry point (the
package must be `uv sync`'d in), which both exercises the loader against a
genuine wheel-shaped install and proves the package itself passes the
loader's data-only check (`__init__.py` must be 0 bytes).
"""

from __future__ import annotations

from pathlib import Path

from impostarr.config import Thresholds
from impostarr.dag.document import CourtNode
from impostarr.dag.loader import build_registry, load_court
from impostarr.plugins.loader import load_judges, load_plugins


def _registry():
    return build_registry(load_plugins(), load_judges())


def test_default_court_package_init_is_zero_bytes():
    """The loader's data-only rule (`dag/loader.py`'s `_check_data_only`)
    requires a court package's `__init__.py` to be exactly 0 bytes. Checked
    directly against the source file rather than `Distribution.files`: a
    plain `uv sync` dev/CI install is editable (hatchling's default
    `.pth`-based strategy), which never lists the package's real source
    tree in `RECORD` -- `dag/loader.py`'s `_locate_court_file` documents
    this same gap for reading the court document's *content*; this
    assertion is the equivalent check for the package's *file size*."""
    import impostarr_court_default

    init_path = Path(impostarr_court_default.__file__)
    assert init_path.name == "__init__.py"
    assert init_path.stat().st_size == 0


def test_load_court_default_resolves_via_real_entry_point():
    doc = load_court("default", _registry())

    assert doc.name == "default"


def test_default_court_tree_shape():
    doc = load_court("default", _registry())

    root: CourtNode = doc.root
    assert root.kind == "judge"
    assert root.plugin == "tier"
    # The tier stops once the claimed episode already routes to matched; if the
    # routing bar moves, this threshold must move with it.
    assert root.config == {"satisfied_when": {"claimed": Thresholds().quarantine}}

    whisper, verify, subs, transcript = root.hears
    assert (whisper.kind, whisper.plugin, whisper.config) == ("expert", "whisper-subs", {})

    # A verifier confirmation must clear the same bar to stop the tier.
    assert (verify.label, verify.plugin) == ("verify", "gate")
    assert verify.config == {"pass_above": Thresholds().quarantine}
    (calibrate,) = verify.hears
    assert calibrate.plugin == "calibrate"
    assert [(n.plugin, n.config) for n in calibrate.hears] == [
        ("claim-verifier", {"neighbours": 0})
    ]

    for node, llm in ((subs, "subs-llm"), (transcript, "transcript-llm")):
        assert (node.label, node.plugin) == (f"{llm}-checked", "check")
        assert node.config == {
            "min_confidence": 0.5, "corroborate_at": 0.35,
            "skip_claimed": True, "on_unchecked": "pass-through",
        }
        assert [(n.plugin, n.config) for n in node.hears] == [
            (llm, {}), ("claim-verifier", {"neighbours": 0}),
        ]
