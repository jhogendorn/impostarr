"""`ScoreSheet` adapter: derives today's routing input from a court ruling.

Per the spec's "Routing stays outside the court" paragraph
(`docs/specs/2026-08-19-court-design.md`): the court's root emits a
`NodeReport` like every other node; this module is the fixed core adapter
that derives a `scoring.ScoreSheet` from it, so `scoring.route()` keeps
seeing exactly the shape it always has. A community court can mis-score,
but it can never change routing policy -- that boundary is this module plus
`scoring.route()`, both core code, never pluggable.

Derivation (mirrors `scoring.aggregate()`, which this replaces):

- `s_claimed` / `s_alt` / `alt_key` / `alt_kind` come from the RULING
  ROOT'S OWN `candidates` list only -- not a re-walk of the whole tree. A
  pooling judge (e.g. `logodds`) already produced one `CandidateScore` per
  distinct key by fusing everything it heard, so the root's own list IS the
  fused result. If the root is itself a bare expert (no judge above it, as
  in a single-expert test court), its raw candidates may still repeat a key
  twice; `_pool_keys` takes the max per key exactly as `aggregate()`'s old
  within-plugin dedupe did.
- `alt_key`/`alt_kind` selection mirrors `aggregate()` EXACTLY, including
  its behavior of never excluding `junk` keys from alt eligibility -- only
  the highest-scoring non-claimed key wins, tie-broken by ascending
  `_key_repr()` (see `scoring.py`).
- `applicable_count` = the number of `status="ok"` `kind="expert"` reports
  whose every ancestor is also `ok` (a genuine recursive walk, unlike
  `s_claimed`/`s_alt` above) -- the one field that legitimately needs the
  whole tree, since a fusing judge's own `status`/`candidates` don't tell
  you how many leaves actually measured something. A non-`ok` interior node
  hides its subtree: a `gate` that abstained, a `check` that discarded its
  subject, an errored judge -- the experts below were heard, but their
  answers never reached the ruling. Outlier exclusions inside `logodds`
  still count (the judge is `ok`; the excluded expert did measure).
- `alt_support` = the distinct experts (by plugin name), under the same
  ancestor rule, whose own top pick (highest-confidence candidate) is
  `alt_key` -- what `route()` counts against `auto_min_evidence` before
  auto-applying a remap. By plugin name so one checker heard under two
  `check` nodes backs the alternate once, not twice.
- Zero applicable experts -> the all-`None` sheet, matching
  today's `aggregate()`'s `applicable_count == 0` branch exactly (inconclusive
  routing, no candidates).
- `outliers_excluded` is always `[]` here: outlier exclusions are now
  recorded as `evidence["outliers_excluded"]` annotations on the affected
  `CandidateScore` by the `logodds` judge itself (see
  `impostarr_judge_logodds`), not as a report-level field -- `NodeReport`
  has no equivalent slot, and `ScoreSheet.outliers_excluded` is kept only
  for API/back-compat shape.

Claimed-key absence: `aggregate()` used to GUARANTEE a claimed-key entry in
its scores dict (every applicable plugin's `per_plugin.setdefault`
injection), so `s_claimed` was only `None` when `applicable_count == 0`.
Under the court, the executor's claimed-key rule gives the same guarantee
at the EXPERT level, and every shipped pooling judge (`logodds`/`linear`)
propagates every key its children reported -- including that derived
claimed-key candidate -- so in practice the claimed key always survives to
the root for the default court shape (a single pooling judge over the
experts). This module does NOT assume that, though: if the ruling root's
own `candidates` simply doesn't carry the claimed key (e.g. a non-pooling
or misbehaving judge higher up the tree), `s_claimed` is `None` rather than
raised or fabricated -- a deliberate, documented departure from
`aggregate()`'s hard guarantee, in favor of never inventing a number the
ruling didn't actually report.
"""

from __future__ import annotations

from ..candidates import candidate_key
from ..scoring import CandidateKey, ScoreSheet, _key_repr, _kind_of_key
from .report import NodeReport


def _applicable_experts(report: NodeReport) -> list[NodeReport]:
    """`ok` expert reports reached through `ok` nodes only."""
    if report.status != "ok":
        return []
    if report.kind == "expert":
        return [report]
    return [expert for child in report.children for expert in _applicable_experts(child)]


def _count_backers(experts: list[NodeReport], alt_key: CandidateKey) -> int:
    backers = {
        expert.plugin
        for expert in experts
        if expert.candidates
        and candidate_key(max(expert.candidates, key=lambda c: c.confidence).key) == alt_key
    }
    return len(backers)


def _pool_keys(report: NodeReport) -> dict[CandidateKey, float]:
    scores: dict[CandidateKey, float] = {}
    for cand in report.candidates:
        key = candidate_key(cand.key)
        scores[key] = max(scores.get(key, cand.confidence), cand.confidence)
    return scores


def sheet_from_ruling(ruling: NodeReport, claimed_key: CandidateKey) -> ScoreSheet:
    experts = _applicable_experts(ruling)
    applicable_count = len(experts)
    if applicable_count == 0:
        return ScoreSheet(
            s_claimed=None,
            s_alt=None,
            alt_key=None,
            alt_kind=None,
            applicable_count=0,
            per_candidate={},
            outliers_excluded=[],
        )

    scores = _pool_keys(ruling)
    s_claimed = scores.get(claimed_key)

    non_claimed = {key: score for key, score in scores.items() if key != claimed_key}
    if non_claimed:
        # Tie-break: max() returns the first maximal element it encounters;
        # iterating in ascending key-repr order makes ties resolve to the
        # lexicographically-smallest key-repr, deterministically -- exactly
        # aggregate()'s old tie-break.
        alt_key = max(sorted(non_claimed, key=_key_repr), key=lambda k: non_claimed[k])
        s_alt = non_claimed[alt_key]
        alt_kind = _kind_of_key(alt_key)
    else:
        alt_key = None
        s_alt = None
        alt_kind = None

    per_candidate = {_key_repr(key): score for key, score in scores.items()}

    return ScoreSheet(
        s_claimed=s_claimed,
        s_alt=s_alt,
        alt_key=alt_key,
        alt_kind=alt_kind,
        applicable_count=applicable_count,
        alt_support=_count_backers(experts, alt_key) if alt_key is not None else 0,
        per_candidate=per_candidate,
        outliers_excluded=[],
    )
