"""Contract-level helper for pooling judges: per-child candidate dedupe.

`dedupe_candidates()` collapses one child's own `NodeReport.candidates` to
at most one `CandidateScore` per `candidate_key()` -- if a single child
reports two candidates that normalize to the *same* key (e.g. two
differently-worded candidates that both resolve to the same episode-id
set), only that child's max confidence for the key survives, never
double-counted or averaged with itself. This mirrors `aggregate()`'s old
`per_plugin.setdefault` dedupe in `scoring.py` (Task 10 deletes that copy).

The claimed-key evidence flag (`evidence["claimed"] = True`, stamped by the
executor per the court design's claimed-key rule) is OR'd across duplicates
for the same key, independently of which duplicate's confidence wins --
losing that flag would silently break any judge further up the tree reading
it off a pooled key (e.g. `tier`'s `satisfied_when.claimed`).

This lives here, not duplicated per judge package, because it is dedupe
*within one child's own report* -- a fact about the `NodeReport` contract
itself, not about any one judge's fusion algorithm. `candidate_key()`
(`impostarr.candidates`) set the precedent: the spec's "one algorithm per
judge" rule governs algorithm *identity* (linear vs. logodds vs. consensus
must stay separate judges), not whether contract-level helpers get shared.
Any judge that pools across children -- currently `impostarr_judge_linear`,
`impostarr_judge_logodds`, `impostarr_judge_consensus` -- should reuse this
rather than reimplementing it.

Deliberately not re-exported from `dag/__init__.py`'s sibling `loader.py`
pattern of avoiding new edges into `impostarr.plugins`: this module imports
only `.report` and `..candidates`, both already dependency-free leaves (see
`candidates.py`'s docstring for the import-cycle rationale), so re-exporting
it from `impostarr.dag` adds no new risky edge -- `tests/test_import_order.py`
pins this.
"""

from __future__ import annotations

from typing import Any

from ..candidates import candidate_key
from .report import CandidateScore, NodeReport


def dedupe_candidates(report: NodeReport) -> dict[Any, tuple[CandidateScore, bool]]:
    """candidate_key() -> (max-confidence CandidateScore for that key, OR'd
    claimed flag) for one report's own candidates."""
    per_key: dict[Any, tuple[CandidateScore, bool]] = {}
    for cand in report.candidates:
        key = candidate_key(cand.key)
        claimed = cand.evidence.get("claimed") is True
        existing = per_key.get(key)
        if existing is None:
            per_key[key] = (cand, claimed)
            continue
        best_cand, best_claimed = existing
        if cand.confidence > best_cand.confidence:
            best_cand = cand
        per_key[key] = (best_cand, best_claimed or claimed)
    return per_key
