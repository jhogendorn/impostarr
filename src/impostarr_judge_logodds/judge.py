"""`logodds` judge: log-odds opinion pool, with optional outlier rejection.

One algorithm, config only tunes it -- today's `fusion: "logodds"` plus
`outlier_rejection` from `impostarr/scoring.py`'s `_fuse`/`_reject_outliers`,
ported verbatim (see that module's docstring for the original rationale).
Decisive (near 0/1) reports dominate hedging (near 0.5) ones instead of
every child pulling the mean toward itself with equal leverage, and a
single report short-circuits the log/logit round trip entirely (not exactly
invertible in floating point) rather than risking a spurious threshold miss.

`reject_outliers` defaults to `False` here -- deliberately different from
today's `ScoringConfig.outlier_rejection` default of `True`. The *judge's*
default is off; the shipped default court (`impostarr_court_default`, Task
11) turns it on explicitly in its `config:` block, reproducing today's
behaviour at the court-document level rather than baking it into the
plugin's Python default. `outlier_high`/`outlier_low`/`outlier_min_agreeing`
keep today's `ScoringConfig` numeric defaults (0.8/0.2/2).

Pooling, per-child dedupe (`impostarr.dag.dedupe_candidates()`), and the
abstain/error/no-op rules are the same shape as `impostarr_judge_linear`
(see that package's docstring). Unlike `linear`, there is no per-child
weighting; every `ok` child contributes at weight 1.0 -- `linear` is the
weighted judge (config: `weights`), this one deliberately has no equivalent
knob, mirroring the original `_fuse`'s logodds branch, which never took a
per-plugin weight either (only its linear branch did).

Outlier exclusions are recorded as an evidence annotation on the affected
key's own `CandidateScore` (`evidence["outliers_excluded"]`), replacing the
old report-level `ScoreSheet.outliers_excluded` field -- the exclusion is
inherently about one candidate's pool, so it is scoped there rather than at
the report level, which `NodeReport` has no field for anyway.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from impostarr.dag import CandidateScore, NodeReport, dedupe_candidates
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class LogoddsConfig(BaseModel):
    eps: float = Field(
        default=0.02,
        description=(
            "Clamp bound for the logit transform: confidences are clamped to "
            "[eps, 1-eps] before pooling, since logit(0)/logit(1) are "
            "+-infinity."
        ),
    )
    reject_outliers: bool = Field(
        default=False,
        description=(
            "If True, a candidate with >= outlier_min_agreeing children at "
            ">= outlier_high and every other child at <= outlier_low "
            "excludes those low reporters from the pool entirely instead of "
            "down-weighting them."
        ),
    )
    outlier_high: float = Field(
        default=0.8,
        description="Confidence threshold a child must meet to count toward outlier_min_agreeing.",
    )
    outlier_low: float = Field(
        default=0.2,
        description="Confidence threshold every non-agreeing child must be at or below to be excluded.",
    )
    outlier_min_agreeing: int = Field(
        default=2,
        description="How many children must agree at outlier_high to trigger rejection.",
    )
    uncorroborated_alt_discount: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "With >= 2 ok children, a non-claimed key reported by exactly one "
            "of them is uncorroborated: its fused confidence is multiplied by "
            "this, and a derived claimed-key dispute implied by that reporter's "
            "top pick leaves the claimed key's pool. 1.0 disables."
        ),
    )
    corroborate_at: float = Field(
        default=0.8,
        description=(
            "A lone reporter corroborates its own alternate when it measured "
            "the claimed key too (no derived mark) and scored the alternate at "
            "or above this: a measured match, not an opinion. A measured match "
            "also stands against weaker reports of the same key."
        ),
    )


def _fuse(reports: list[tuple[str, float]], eps: float) -> float:
    if len(reports) == 1:
        return min(max(reports[0][1], eps), 1.0 - eps)
    total_logit = 0.0
    for _identity, confidence in reports:
        c = min(max(confidence, eps), 1.0 - eps)
        total_logit += math.log(c / (1.0 - c))
    mean_logit = total_logit / len(reports)
    return 1.0 / (1.0 + math.exp(-mean_logit))


def _reject_outliers(
    reports: list[tuple[str, float]], cfg: LogoddsConfig
) -> tuple[list[tuple[str, float]], list[dict[str, Any]]]:
    """If >= `outlier_min_agreeing` reports are >= `outlier_high` and every
    *other* report is <= `outlier_low`, exclude the low ones entirely and
    return them as exclusion records. Unchanged otherwise (incl. when
    disabled)."""
    if not cfg.reject_outliers:
        return reports, []
    high = [r for r in reports if r[1] >= cfg.outlier_high]
    low = [r for r in reports if r[1] < cfg.outlier_high]
    if len(high) < cfg.outlier_min_agreeing or not low:
        return reports, []
    if not all(r[1] <= cfg.outlier_low for r in low):
        return reports, []
    excluded = [{"child": identity, "confidence": confidence} for identity, confidence in low]
    return high, excluded


def _is_derived(cand: CandidateScore) -> bool:
    return cand.derived or cand.evidence.get("derived") is True


def _measured_match(
    pool: list[tuple[str, float]],
    reporters: dict[str, tuple[bool, Any, bool]],
    cfg: LogoddsConfig,
    claimed: bool,
    ok_count: int,
) -> tuple[str, float] | None:
    """The strongest report on a non-claimed key from a reporter that also
    measured the claimed key, when it is at or above `corroborate_at`."""
    if claimed or ok_count < 2 or cfg.uncorroborated_alt_discount >= 1.0:
        return None
    hits = [r for r in pool if reporters[r[0]][0] and r[1] >= cfg.corroborate_at]
    return max(hits, key=lambda r: r[1]) if hits else None


def _uncorroborated(
    pooled: dict[Any, list],
    reporters: dict[str, tuple[bool, Any, bool]],
    cfg: LogoddsConfig,
    ok_count: int,
) -> dict[Any, str]:
    """Non-claimed key -> its lone reporter, for keys the discount applies
    to: >= 2 ok children, one reporter, and not that reporter's own measured
    match (claimed key measured, alternate >= `corroborate_at`)."""
    if ok_count < 2 or cfg.uncorroborated_alt_discount >= 1.0:
        return {}
    out: dict[Any, str] = {}
    for key, (key_reports, _rep, claimed) in pooled.items():
        if claimed or len(key_reports) != 1:
            continue
        identity, confidence = key_reports[0]
        if reporters[identity][0] and confidence >= cfg.corroborate_at:
            continue
        out[key] = identity
    return out


def _outranked(
    pooled: dict[Any, list],
    reporters: dict[str, tuple[bool, Any, bool]],
    cfg: LogoddsConfig,
    ok_count: int,
) -> dict[Any, str]:
    """Non-claimed key -> the reporter whose measured match on *another* key
    outranks it. A file is one episode: once a reporter that measured the
    claim also measured an alternate at `corroborate_at`, alternates nobody
    measured are opinions, however many reporters share them."""
    if ok_count < 2 or cfg.uncorroborated_alt_discount >= 1.0:
        return {}
    measured: dict[Any, tuple[str, float]] = {}
    for key, (key_reports, _rep, claimed) in pooled.items():
        hits = [r for r in key_reports if reporters[r[0]][0] and r[1] >= cfg.corroborate_at]
        if hits and not claimed:
            measured[key] = max(hits, key=lambda r: r[1])
    if not measured:
        return {}
    by = max(measured.values(), key=lambda r: r[1])[0]
    return {
        key: by
        for key, (_reports, _rep, claimed) in pooled.items()
        if not claimed and key not in measured
    }


class LogoddsJudge(JudgePlugin):
    name = "logodds"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = LogoddsConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, LogoddsConfig)
        reports: list[NodeReport] = []
        try:
            if not children:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no children",
                )

            reports = list(await asyncio.gather(*(h.evaluate() for h in children)))
            ok_pairs = [
                (h, r) for h, r in zip(children, reports, strict=True) if r.status == "ok"
            ]
            if not ok_pairs:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no ok children", children=reports,
                )

            # key -> (list of (identity, confidence), representative NormalizedCandidate, claimed)
            pooled: dict[Any, list] = {}
            # identity -> (claimed entry is measured, top non-claimed key, its derived dispute)
            reporters: dict[str, tuple[bool, Any, bool]] = {}
            for handle, report in ok_pairs:
                identity = handle.label if handle.label is not None else handle.plugin
                per_key = dedupe_candidates(report)
                for key, (cand, claimed) in per_key.items():
                    acc = pooled.setdefault(key, [[], cand.key, False])
                    acc[0].append((identity, cand.confidence))
                    acc[2] = acc[2] or claimed
                claim = next((c for c, claimed in per_key.values() if claimed), None)
                derived_claim = claim is not None and _is_derived(claim)
                alts = [(c.confidence, k) for k, (c, claimed) in per_key.items() if not claimed]
                top = max(alts, key=lambda a: a[0])[1] if alts else None
                reporters[identity] = (claim is not None and not derived_claim, top, derived_claim)

            uncorroborated = _uncorroborated(pooled, reporters, config, len(ok_pairs))
            outranked = _outranked(pooled, reporters, config, len(ok_pairs))

            candidates = []
            for key, (key_reports, rep_key, claimed) in pooled.items():
                pool, excluded = _reject_outliers(key_reports, config)
                evidence: dict[str, Any] = {}
                if claimed:
                    evidence["claimed"] = True
                    disputes = [
                        identity for identity, _ in pool
                        if reporters[identity][2]
                        and (
                            reporters[identity][1] in uncorroborated
                            or reporters[identity][1] in outranked
                        )
                    ]
                    kept = [r for r in pool if r[0] not in disputes]
                    # Nothing but disputes measured the claim: they are all there is.
                    if disputes and kept:
                        pool = kept
                        evidence["uncorroborated_disputes_excluded"] = disputes
                confidence = _fuse(pool, config.eps)
                measured = _measured_match(pool, reporters, config, claimed, len(ok_pairs))
                if measured is not None and measured[1] > confidence:
                    # A measured match is not diluted by weaker opinions of the same key.
                    confidence = measured[1]
                    evidence["measured_match"] = {
                        "reporter": measured[0], "confidence": measured[1]
                    }
                if key in uncorroborated:
                    confidence *= config.uncorroborated_alt_discount
                    evidence["uncorroborated"] = {
                        "reporter": uncorroborated[key],
                        "discount": config.uncorroborated_alt_discount,
                    }
                elif key in outranked:
                    confidence *= config.uncorroborated_alt_discount
                    evidence["outranked"] = {
                        "by": outranked[key],
                        "discount": config.uncorroborated_alt_discount,
                    }
                if excluded:
                    evidence["outliers_excluded"] = excluded
                candidates.append(
                    CandidateScore(key=rep_key, confidence=confidence, evidence=evidence)
                )

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="ok",
                candidates=candidates, children=reports,
            )
        except Exception as exc:
            logger.exception("logodds judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"logodds judge failed: {exc}", children=reports,
            )
