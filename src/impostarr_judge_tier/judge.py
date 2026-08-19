"""`tier` judge: hears children strictly in order, stopping early once a
running fusion is decisive enough.

One algorithm: after each child is heard, everything heard SO FAR (not just
the latest child) is re-fused by convening the judge named in `fuse_with`
(default `logodds`) via `ctx.resolve_judge` -- composition, per the spec's
"one thing per plugin" rule, never an embedded fusion algorithm of its own.
The fused judge sees the heard reports wrapped as handles via
`ctx.handle_for`, which replay verbatim rather than re-executing. Tiering
stops the moment `satisfied_when.claimed` is met by the running fusion;
later children are left unevaluated (the executor stamps them `skipped`).
`order_sensitive = True`, `pure = False`: tier may legitimately leave
children unheard, which is the whole point of tiering (only spend on paid
experts if the free tier wasn't decisive).

Reading the claimed key off a fused report: per the court design's
DECISION, the executor guarantees every expert's claimed-key candidate
carries `evidence["claimed"] = True`, and pooling judges preserve that flag
through fusion (see `impostarr_judge_linear`'s docstring). So tier reads the
max confidence among the running fusion's candidates whose evidence carries
`claimed: True`. If no candidate carries that flag yet (nothing heard so far
measured the claimed key), tier cannot confirm satisfaction and keeps
hearing -- this is a real limitation of the current wiring, not tier's own
judgment call: it always tiers on `claimed`, it never invents a claim.

Tier's own report re-labels the final running fusion as its own (status,
candidates, stats): the fused judge already did the real work, and its
candidates already carry the claimed-flag evidence for any judge further up
the tree (e.g. another tier) to read. `reason` carries tier-specific
metadata (fuse_with, satisfied_when, how many of how many children were
heard, and why it stopped) since `NodeReport` has no report-level evidence
field to merge structured annotations into -- only `CandidateScore.evidence`
does, and that per-candidate slot is reserved for what was actually
measured/derived about that one key, not the tiering process itself.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import BaseModel, Field

from impostarr.dag import NodeReport
from impostarr.plugins import ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)


class SatisfiedWhen(BaseModel):
    claimed: float = Field(
        description=(
            "Stop-hearing threshold for the running fused report's "
            "claimed-key confidence -- the max confidence among the fused "
            "candidates whose evidence carries claimed=True. Once that "
            "confidence meets or exceeds this value, tiering stops and "
            "later children are left unheard."
        )
    )


class TierConfig(BaseModel):
    fuse_with: str = Field(
        default="logodds",
        description=(
            "Name of the registered judge convened, via ctx.resolve_judge, "
            "to fuse everything heard so far after each child."
        ),
    )
    satisfied_when: SatisfiedWhen


def _claimed_confidence(report: NodeReport) -> float | None:
    claimed = [c.confidence for c in report.candidates if c.evidence.get("claimed") is True]
    return max(claimed) if claimed else None


class TierJudge(JudgePlugin):
    name = "tier"
    version = "1.0.0"
    pure = False
    order_sensitive = True
    config_model = TierConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, TierConfig)
        heard: list[NodeReport] = []
        try:
            if not children:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="abstain",
                    reason="no children",
                )

            try:
                fuse_judge = ctx.resolve_judge(config.fuse_with)
            except KeyError:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="error",
                    reason=f"tier: unknown fuse_with judge {config.fuse_with!r}",
                )

            fused: NodeReport | None = None
            stop_reason = "exhausted"
            for handle in children:
                report = await handle.evaluate()
                heard.append(report)
                handles = [ctx.handle_for(r) for r in heard]
                fused = await fuse_judge.weigh(handles, fuse_judge.config_model(), ctx)
                claimed_confidence = _claimed_confidence(fused)
                if claimed_confidence is not None and claimed_confidence >= config.satisfied_when.claimed:
                    stop_reason = "satisfied"
                    break

            assert fused is not None  # children non-empty => loop ran >= once
            note = (
                f"tier: heard {len(heard)}/{len(children)} children; "
                f"fuse_with={config.fuse_with}; "
                f"satisfied_when.claimed={config.satisfied_when.claimed}; "
                f"stop_reason={stop_reason}"
            )
            reason = f"{note}; {fused.reason}" if fused.reason else note

            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status=fused.status,
                candidates=fused.candidates, reason=reason, children=heard, stats=fused.stats,
            )
        except Exception as exc:
            logger.exception("tier judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"tier judge failed: {exc}", children=heard,
            )
