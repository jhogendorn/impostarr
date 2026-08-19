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
            for handle, report in ok_pairs:
                identity = handle.label if handle.label is not None else handle.plugin
                for key, (cand, claimed) in dedupe_candidates(report).items():
                    acc = pooled.setdefault(key, [[], cand.key, False])
                    acc[0].append((identity, cand.confidence))
                    acc[2] = acc[2] or claimed

            candidates = []
            for key_reports, rep_key, claimed in pooled.values():
                pool, excluded = _reject_outliers(key_reports, config)
                confidence = _fuse(pool, config.eps)
                evidence: dict[str, Any] = {}
                if claimed:
                    evidence["claimed"] = True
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
