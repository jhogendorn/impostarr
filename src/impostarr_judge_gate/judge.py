"""`gate` judge: passes its one child's report through only when the child
is decisive about the claimed key.

One algorithm (`docs/specs/2026-09-03-court-vocabulary-design.md`, "New
judges"): read the child's claimed-key confidence -- the max confidence among
its candidates whose evidence carries `claimed: True`, `tier`'s rule -- and
copy the child's status, candidates, stats and reason iff that confidence is
>= `pass_above` or <= `pass_below` (unset: a low answer never passes).
Anything else, a child that is not `ok` or names no claimed-flagged
candidate included, is an abstain whose `evidence["gated"]` says what was
held back, so a sequencing judge above (`tier`, `fallback`) hears no answer
and moves on. Claimed key only: a top-pick gate has no coherent low-pass
meaning.

Unary like `calibrate`: any other arity is a court-document error. `pure`,
not `order_sensitive`: the one child is always heard.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import BaseModel, Field

from impostarr.dag import NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class GateConfig(BaseModel):
    pass_above: float = Field(
        ge=0.0, le=1.0,
        description="Pass the child through when its claimed-key confidence is at least this.",
    )
    pass_below: float | None = Field(
        default=None, ge=0.0, le=1.0,
        description=(
            "Also pass the child through when its claimed-key confidence is at most this. "
            "Unset: a low answer never passes."
        ),
    )


def _claimed_confidence(report: NodeReport) -> float | None:
    claimed = [c.confidence for c in report.candidates if c.evidence.get("claimed") is True]
    return max(claimed) if claimed else None


class GateJudge(JudgePlugin):
    name = "gate"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = GateConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, GateConfig)
        heard: list[NodeReport] = []
        try:
            if len(children) != 1:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="error",
                    reason=f"gate is unary: expected exactly one child, got {len(children)}",
                )

            child = await children[0].evaluate()
            heard = [child]
            confidence = _claimed_confidence(child) if child.status == "ok" else None
            if confidence is not None and (
                confidence >= config.pass_above
                or (config.pass_below is not None and confidence <= config.pass_below)
            ):
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status=child.status,
                    candidates=child.candidates, reason=child.reason, children=heard,
                    stats=child.stats,
                )

            if child.status != "ok":
                reason = f"gated: child status={child.status!r}"
            elif confidence is None:
                reason = "gated: no claimed-key candidate"
            elif config.pass_below is None:
                reason = f"gated: claimed {confidence:.2f} < {config.pass_above}"
            else:
                reason = (
                    f"gated: claimed {confidence:.2f} in "
                    f"({config.pass_below}, {config.pass_above})"
                )
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="abstain",
                reason=reason, children=heard,
                evidence={
                    "gated": {
                        "confidence": confidence,
                        "pass_above": config.pass_above,
                        "pass_below": config.pass_below,
                    }
                },
            )
        except Exception as exc:
            logger.exception("gate judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"gate judge failed: {exc}", children=heard,
            )
