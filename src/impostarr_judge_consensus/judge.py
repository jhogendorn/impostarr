"""`consensus` judge: intra-group vote over `ok` children -> one signal.

One algorithm: a candidate key survives only if at least `quorum` (default
0.5) of the `ok` children reported it at all; its confidence is then the
plain arithmetic mean of the agreeing children's confidences for that key
(no weighting -- that is `linear`'s job, a different judge). A key reported
by too few children is dropped entirely, not down-weighted -- distinct from
`linear`/`logodds`, which pool every reported key regardless of coverage.

A dropped key is not an error: the report status stays `"ok"` (the children
that did run were measured and pooled correctly; the group simply didn't
agree enough on that particular key to keep it) even if every key ends up
dropped, in which case the report is `"ok"` with an empty `candidates` list
-- distinct from "could not measure anything" (`abstain`), which is reserved
for zero `ok` children.

Pooling, per-child dedupe (`impostarr.dag.dedupe_candidates()`), and the
abstain/error/no-op rules are the same shape as `impostarr_judge_linear`
(see that package's docstring).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field

from impostarr.dag import CandidateScore, NodeReport, dedupe_candidates
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class ConsensusConfig(BaseModel):
    quorum: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum fraction of ok children that must report a candidate "
            "key for it to survive; below this, the key is dropped entirely "
            "(not down-weighted)."
        ),
    )


class ConsensusJudge(JudgePlugin):
    name = "consensus"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = ConsensusConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, ConsensusConfig)
        reports: list[NodeReport] = []
        try:
            if not children:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no children",
                )

            reports = list(await asyncio.gather(*(h.evaluate() for h in children)))
            ok_reports = [r for r in reports if r.status == "ok"]
            if not ok_reports:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no ok children", children=reports,
                )

            # key -> (list of confidences, representative NormalizedCandidate, claimed)
            pooled: dict[Any, list] = {}
            for report in ok_reports:
                for key, (cand, claimed) in dedupe_candidates(report).items():
                    acc = pooled.setdefault(key, [[], cand.key, False])
                    acc[0].append(cand.confidence)
                    acc[2] = acc[2] or claimed

            total = len(ok_reports)
            candidates = []
            for confidences, rep_key, claimed in pooled.values():
                if len(confidences) / total < config.quorum:
                    continue
                confidence = sum(confidences) / len(confidences)
                evidence = {"claimed": True} if claimed else {}
                candidates.append(
                    CandidateScore(key=rep_key, confidence=confidence, evidence=evidence)
                )

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="ok",
                candidates=candidates, children=reports,
            )
        except Exception as exc:
            logger.exception("consensus judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"consensus judge failed: {exc}", children=reports,
            )
