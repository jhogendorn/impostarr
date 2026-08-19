"""`linear` judge: weighted arithmetic opinion pool.

One algorithm, config only tunes per-child weight -- today's `fusion:
"linear"` from `impostarr/scoring.py`'s `_fuse`, ported verbatim (see that
module's docstring for the original rationale) and reduced to its linear
branch only; the logodds branch lives in the sibling `impostarr_judge_logodds`
package instead, per the spec's "one thing per plugin" rule.

Pools every `ok` child's candidates by `impostarr.candidates.candidate_key()`
across ALL children given (`pure = True`: the executor verifies every child
handle got `evaluate()`d). `abstain`/`error` children are excluded from the
pool but preserved in `children`; zero `ok` children -> `abstain`. Within one
child's own report, two candidates that normalize to the same key are
deduped to that child's max confidence for that key (mirrors `aggregate()`'s
`per_plugin.setdefault` dedupe) rather than being pooled twice.

Weights: `LinearConfig.weights` maps a child's identity -- its `label` if
set, else its `plugin` name -- to a weight (default 1.0 for any identity not
present in the map). This is the same "named instances are call sites"
identity a court document uses to distinguish two nodes of the same plugin.

Claimed-key evidence propagation: per the court design's claimed-key rule,
the executor stamps `evidence["claimed"] = True` on an expert's claimed-key
candidate. Pooling must not silently drop that signal -- a pooled key's
output candidate carries `evidence["claimed"] = True` if ANY pooled child's
candidate for that key had it set, so judges further up the tree (e.g.
`tier`, reading `satisfied_when.claimed` off a fused report) can still find
the claimed key after fusion. No other evidence is fabricated or merged --
this is the one flag the false-zero rule requires pooling to preserve.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from impostarr.candidates import candidate_key
from impostarr.dag import CandidateScore, NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class LinearConfig(BaseModel):
    weights: dict[str, float] = Field(default_factory=dict)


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


class LinearJudge(JudgePlugin):
    name = "linear"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = LinearConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, LinearConfig)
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

            # key -> [weighted_sum, weight_sum, representative NormalizedCandidate, claimed]
            pooled: dict[Any, list] = {}
            for handle, report in ok_pairs:
                identity = handle.label if handle.label is not None else handle.plugin
                weight = config.weights.get(identity, 1.0)
                for key, (cand, claimed) in _dedupe_report(report).items():
                    acc = pooled.setdefault(key, [0.0, 0.0, cand.key, False])
                    acc[0] += weight * cand.confidence
                    acc[1] += weight
                    acc[3] = acc[3] or claimed

            candidates = []
            for weighted_sum, weight_sum, rep_key, claimed in pooled.values():
                if weight_sum <= 0:
                    continue
                confidence = weighted_sum / weight_sum
                evidence = {"claimed": True} if claimed else {}
                candidates.append(
                    CandidateScore(key=rep_key, confidence=confidence, evidence=evidence)
                )

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="ok",
                candidates=candidates, children=reports,
            )
        except Exception as exc:
            logger.exception("linear judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"linear judge failed: {exc}", children=reports,
            )
