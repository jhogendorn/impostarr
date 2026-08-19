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

Pooling, dedupe, claimed-evidence propagation, and the abstain/error/no-op
rules are the same shape as `impostarr_judge_linear` (see that package's
docstring) -- duplicated here rather than shared, per the spec's "one
algorithm per judge, self-contained package" rule. Unlike `linear`, there is
no per-child weighting; every `ok` child contributes at weight 1.0 (the
brief's config list for this judge has no `weights` field).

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

from pydantic import BaseModel

from impostarr.candidates import candidate_key
from impostarr.dag import CandidateScore, NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class LogoddsConfig(BaseModel):
    eps: float = 0.02
    reject_outliers: bool = False
    outlier_high: float = 0.8
    outlier_low: float = 0.2
    outlier_min_agreeing: int = 2


def _dedupe_report(report: NodeReport) -> dict[Any, tuple[CandidateScore, bool]]:
    """key -> (max-confidence CandidateScore for that key, OR'd claimed flag)."""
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
                for key, (cand, claimed) in _dedupe_report(report).items():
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
