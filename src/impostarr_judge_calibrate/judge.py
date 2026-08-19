"""`calibrate` judge: unary confidence remapping, in log-odds space.

One algorithm: exactly one child; every one of its candidates' confidences
is clamped, transformed to log-odds, remapped by `scale`/`shift`, and mapped
back through the logistic function -- `calibrated = sigmoid(scale *
logit(confidence) + shift)`. Identity defaults (`scale=1.0`, `shift=0.0`)
are a deliberate no-op: this judge is the *hook* for calibration (Platt
scaling is exactly this affine-in-logit-space transform; isotonic
regression would be a different, non-affine judge), not a source of fitted
parameters -- those are future work (measured plugin reliability curves),
tracked in `docs/BACKLOG.md`'s evidence-fusion spike.

`eps` (clamp bound before the logit transform, since `logit(0)`/`logit(1)`
are `-inf`/`+inf`) is a fixed internal constant rather than a config field
-- the brief's config surface for this judge is exactly `scale`/`shift`, and
this module keeps the same clamp value as `impostarr_judge_logodds`'s
default (`0.02`) for consistency, without exposing a knob nothing calibrate-
specific needs yet.

Being unary (not a pooling judge) it validates arity rather than aggregating
multiple children -- a court document wiring more or fewer than one child
under `calibrate:` is a structural error, reported as `status="error"`
(not `abstain`: this is a misconfiguration, not "ran and found nothing").
A single child that itself didn't run `ok` is not a structural error, so it
follows the shared "no ok children" rule and abstains instead.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence

from pydantic import BaseModel, Field

from impostarr.dag import CandidateScore, NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)

_EPS = 0.02


class CalibrateConfig(BaseModel):
    scale: float = Field(
        default=1.0,
        description=(
            "Multiplier applied to the child's confidence in log-odds space "
            "before mapping back through the logistic function. 1.0 is "
            "identity (no stretch)."
        ),
    )
    shift: float = Field(
        default=0.0,
        description=(
            "Additive offset applied to the child's confidence in log-odds "
            "space before mapping back through the logistic function. 0.0 "
            "is identity (no shift)."
        ),
    )


def _calibrate(confidence: float, scale: float, shift: float) -> float:
    c = min(max(confidence, _EPS), 1.0 - _EPS)
    logit = math.log(c / (1.0 - c))
    calibrated_logit = scale * logit + shift
    return 1.0 / (1.0 + math.exp(-calibrated_logit))


class CalibrateJudge(JudgePlugin):
    name = "calibrate"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = CalibrateConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, CalibrateConfig)
        reports: list[NodeReport] = []
        try:
            if len(children) != 1:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="error",
                    reason=(
                        f"calibrate is unary: expected exactly one child, got {len(children)}"
                    ),
                )

            report = await children[0].evaluate()
            reports = [report]
            if report.status != "ok":
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason=f"child status={report.status!r}", children=reports,
                )

            candidates = [
                CandidateScore(
                    key=cand.key,
                    confidence=_calibrate(cand.confidence, config.scale, config.shift),
                    evidence=dict(cand.evidence),
                    derived=cand.derived,
                )
                for cand in report.candidates
            ]

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="ok",
                candidates=candidates, children=reports,
            )
        except Exception as exc:
            logger.exception("calibrate judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"calibrate judge failed: {exc}", children=reports,
            )
