"""Routing: the pure-logic core that turns one `ScoreSheet` into a
`RoutingDecision`.

Pure functions, no I/O. Mirrors the spec's "Routing stays outside the
court" paragraph (`docs/specs/2026-08-19-court-design.md`): the court
engine (`dag/executor.py`) evaluates a pluggable tree of experts/judges into
one `NodeReport`; `dag/adapter.sheet_from_ruling()` is the fixed core
adapter that derives a `ScoreSheet` from that ruling; `route()` below is the
fixed core function that turns a `ScoreSheet` plus `Thresholds` and
per-instance auto flags into a `RoutingDecision`. A community court can
mis-score, but it can never change routing/remediation policy or bypass the
operator's thresholds and auto flags -- that boundary is this module (plus
the adapter), never pluggable.

Until Task 10 (court-core plan), this module ALSO owned per-candidate
confidence fusion (`aggregate()`: pooling multiple plugins' opinions into
one score per candidate, with `linear`/`logodds` fusion strategies and
outlier rejection). That machinery has moved into judge packages
(`impostarr_judge_linear`, `impostarr_judge_logodds`) -- see
`docs/scoring.md` for the `logodds` judge's design rationale, now written
from that judge's perspective rather than this module's. `_key_repr()`/
`_kind_of_key()` survive here (rather than moving to `dag/adapter.py`
outright) because `route()` itself needs `_kind_of_key`'s Literal shape for
`ScoreSheet.alt_kind`, and both are re-used by the adapter as the
"canonical key formatting/classification for a derived `ScoreSheet`"
helpers; the canonical *grouping* key itself (what used to be this module's
private `_key_for`) now lives publicly as `impostarr.candidates.
candidate_key()`, shared by the adapter and every pooling judge.
Id space: every episode id reaching this module -- the `frozenset[int]`
inside an `in_series` key, and therefore `Remap.target_episode_ids` -- is a
**maparr** episode id, not Sonarr's (contract v2; see `plugins/base.py` and
`pipeline.py`'s "Two id spaces" note). Nothing here converts or compares
across the two; `route()` is pure key arithmetic and never needed to know
which space it was in, which is exactly why the flip cost this module a
docstring and no code.

`_key_repr()` has a second consumer beyond the adapter:
`evaluate.scorecard` reuses it both for the per-expert top-pick tie-break
(the exact same "deterministic, ascending key-repr order" reason
`dag/adapter.py` uses it) and to format a candidate key for verbose text
output.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .config import Thresholds

# frozenset[int] for in_series; ("cross", sorted external-id items) for
# cross_series; ("junk",) for junk.
CandidateKey = Any


class ScoreSheet(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    s_claimed: float | None
    s_alt: float | None
    alt_key: CandidateKey | None = None
    alt_kind: Literal["in_series", "cross_series", "junk"] | None = None
    applicable_count: int
    # ok experts whose own top pick is `alt_key`: the evidence an auto remap
    # counts against `auto_min_evidence` (dag/adapter.py).
    alt_support: int = 0
    per_candidate: dict[str, float] = Field(default_factory=dict)
    # Plugins whose report on a given candidate was excluded as an outlier
    # (see the logodds judge's `reject_outliers` config) -- one dict per
    # exclusion, in {"plugin": str, "confidence": float, "candidate": str
    # (key-repr)} shape, so the evidence/UI can surface why a low report
    # didn't drag that candidate's score down. Always `[]` when derived via
    # `dag.adapter.sheet_from_ruling()`: exclusions are now recorded as
    # evidence annotations on the affected `CandidateScore` itself (see
    # `impostarr_judge_logodds`), not at the report level -- this field is
    # kept only for API/back-compat shape.
    outliers_excluded: list[dict[str, Any]] = Field(default_factory=list)


class Remap(BaseModel):
    kind: Literal["remap"] = "remap"
    target_episode_ids: frozenset[int]


class Replace(BaseModel):
    kind: Literal["replace"] = "replace"


class InstanceFlags(BaseModel):
    auto_remap: bool
    auto_replace: bool
    # When true, no auto decision is ever returned (see route()) — every
    # remediation candidate demotes to quarantine with a proposed action,
    # regardless of auto_remap/auto_replace. Populated from the top-level
    # Settings.approval_required flag by the pipeline.
    approval_required: bool = False


class RoutingDecision(BaseModel):
    outcome: Literal["matched", "quarantine", "inconclusive", "remediate"]
    action: Remap | Replace | None
    auto: bool
    reason: str


def _kind_of_key(key: CandidateKey) -> Literal["in_series", "cross_series", "junk"]:
    if isinstance(key, frozenset):
        return "in_series"
    if key[0] == "cross":
        return "cross_series"
    if key[0] == "junk":
        return "junk"
    raise TypeError(f"unrecognized candidate key shape: {key!r}")


def _key_repr(key: CandidateKey) -> str:
    if isinstance(key, frozenset):
        return "in_series:" + ",".join(str(i) for i in sorted(key))
    if key[0] == "cross":
        items = ",".join(f"{k}={v}" for k, v in key[1])
        return f"cross:{items}"
    return "junk"


def route(sheet: ScoreSheet, thresholds: Thresholds, flags: InstanceFlags) -> RoutingDecision:
    if sheet.s_claimed is None:
        return RoutingDecision(
            outcome="inconclusive", action=None, auto=False, reason="no applicable evidence"
        )

    s_claimed = sheet.s_claimed

    if s_claimed >= thresholds.quarantine:
        return RoutingDecision(
            outcome="matched",
            action=None,
            auto=False,
            reason=f"s_claimed={s_claimed:.3f} >= quarantine threshold {thresholds.quarantine}",
        )

    credible = (
        sheet.s_alt is not None
        and sheet.s_alt >= thresholds.alt
        and (sheet.s_alt - s_claimed) >= thresholds.alt_margin
    )

    if s_claimed >= thresholds.auto:
        # Human review; a credible in-series alternate is proposed, never applied.
        remap = credible and sheet.alt_kind == "in_series"
        return RoutingDecision(
            outcome="quarantine",
            action=Remap(target_episode_ids=sheet.alt_key) if remap else None,
            auto=False,
            reason=(
                f"s_claimed={s_claimed:.3f} in [{thresholds.auto}, {thresholds.quarantine}) "
                "- human review"
                + (f"; proposing remap (s_alt={sheet.s_alt:.3f})" if remap else "")
            ),
        )

    # s_claimed < thresholds.auto: remediation path.

    if credible and sheet.alt_kind == "in_series":
        action: Remap | Replace = Remap(target_episode_ids=sheet.alt_key)
        action_kind = "remap"
    else:
        action = Replace()
        action_kind = "replace"

    flag = flags.auto_remap if action_kind == "remap" else flags.auto_replace
    # A remap moves the file to the alternate, so only experts backing that
    # alternate count; a replace rests on the claim's failure, so all do.
    evidence_count = sheet.alt_support if action_kind == "remap" else sheet.applicable_count
    evidence_name = "alt_support" if action_kind == "remap" else "applicable_count"
    auto = (
        evidence_count >= thresholds.auto_min_evidence
        and flag
        and not flags.approval_required
    )
    outcome = "remediate" if auto else "quarantine"

    s_alt_str = f"{sheet.s_alt:.3f}" if sheet.s_alt is not None else "None"
    reason = (
        f"s_claimed={s_claimed:.3f} < auto threshold {thresholds.auto}; "
        f"{'credible' if credible else 'no credible'} alternate "
        f"(s_alt={s_alt_str}); proposing {action_kind}"
    )
    if not auto:
        if flags.approval_required:
            reason += "; not auto (approval_required mode: awaiting human approval)"
        else:
            reason += (
                f"; not auto ({evidence_name}={evidence_count} vs "
                f"auto_min_evidence={thresholds.auto_min_evidence}, {action_kind} flag={flag})"
            )

    return RoutingDecision(outcome=outcome, action=action, auto=auto, reason=reason)
