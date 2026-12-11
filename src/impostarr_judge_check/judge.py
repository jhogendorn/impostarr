"""`check` judge: a second expert checks the subject's top candidate before
the subject's answer counts.

One algorithm (`docs/specs/2026-09-03-court-vocabulary-design.md`, "New
judges", with its two amendments): two children, a *subject* and a
*checker* (an expert that `accepts_scope`). Hear the subject; take its top
candidate -- the highest-confidence non-derived `in_series` candidate,
ties to the ascending episode-id string as the adapter breaks them; scope
the checker to that one candidate; adopt the subject's answer (status,
candidates, stats, reason) when the checker scores it >= `corroborate_at`.
`evidence["checked"]` always records the candidate, the checker's score and
the verdict:

- `corroborated`: adopted.
- `claimed` (only with `skip_claimed`): the top candidate is the claimed
  key, so it is not an alternate; adopted without hearing the checker,
  since the court verifies the claim elsewhere.
- `refuted` (scored below `corroborate_at`), `unscored` (checker `ok` but
  silent on the candidate: the claimed-key rule guarantees a claimed entry,
  not a scoped one) follow `on_fail`: the checker was asked and did not
  back the candidate.
- `under_threshold` (subject not `ok`, no top candidate, or top below
  `min_confidence`; the checker is never heard), `checker_abstained`,
  `checker_error` follow `on_unchecked`: the checker gave no opinion. So a
  court can let the subject stand when nothing checked it and still drop it
  when a checker disagrees.

`discard` is an abstain carrying the evidence, so a `tier`/`fallback` above
moves on; `pass-through` adopts the subject with the failed verdict
recorded. `order_sensitive` (the checker must not start unscoped), not
`pure` (under_threshold and claimed leave the checker unheard).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field

from impostarr.dag import CandidateScore, NodeReport
from impostarr.plugins import CandidateScope, ChildHandle, JudgeContext, JudgePlugin

logger = logging.getLogger(__name__)

Policy = Literal["discard", "pass-through"]


class CheckConfig(BaseModel):
    min_confidence: float = Field(
        ge=0.0, le=1.0,
        description="The subject's top candidate is checked only at or above this confidence.",
    )
    corroborate_at: float = Field(
        default=0.8, ge=0.0, le=1.0,
        description="The checker's score for that candidate that corroborates it.",
    )
    on_fail: Policy = Field(
        default="discard",
        description="Verdicts refuted and unscored: abstain, or adopt the subject anyway.",
    )
    on_unchecked: Policy = Field(
        default="discard",
        description=(
            "Verdicts under_threshold, checker_abstained and checker_error: abstain, or "
            "adopt the subject."
        ),
    )
    skip_claimed: bool = Field(
        default=False,
        description="Adopt a subject whose top candidate is the claim without checking it.",
    )


def _top(report: NodeReport) -> CandidateScore | None:
    eligible = [
        c for c in report.candidates
        if c.key.kind == "in_series" and not c.derived and c.evidence.get("derived") is not True
    ]
    by_ids = sorted(eligible, key=lambda c: ",".join(str(i) for i in sorted(c.key.episode_ids)))
    return max(by_ids, key=lambda c: c.confidence, default=None)


def _score_for(report: NodeReport, ids: frozenset[int]) -> float | None:
    scores = [
        c.confidence for c in report.candidates
        if c.key.kind == "in_series" and c.key.episode_ids == ids and not c.derived
    ]
    return max(scores, default=None)


class CheckJudge(JudgePlugin):
    name = "check"
    version = "1.0.0"
    pure = False
    order_sensitive = True
    scoped_children = (1,)
    config_model = CheckConfig

    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        assert isinstance(config, CheckConfig)
        heard: list[NodeReport] = []
        try:
            if len(children) != 2:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status="error",
                    reason=f"check needs two children (subject, checker), got {len(children)}",
                )

            subject = await children[0].evaluate()
            heard = [subject]
            top = _top(subject) if subject.status == "ok" else None
            ids = top.key.episode_ids if top is not None else None
            score: float | None = None
            if top is None:
                verdict = "under_threshold"
            elif config.skip_claimed and top.evidence.get("claimed") is True:
                verdict = "claimed"
            elif top.confidence < config.min_confidence:
                verdict = "under_threshold"
            else:
                checker = await children[1].evaluate(
                    scope=CandidateScope(candidates=(ids,))
                )
                heard.append(checker)
                if checker.status == "abstain":
                    verdict = "checker_abstained"
                elif checker.status != "ok":
                    verdict = "checker_error"
                else:
                    score = _score_for(checker, ids)
                    if score is None:
                        verdict = "unscored"
                    elif score >= config.corroborate_at:
                        verdict = "corroborated"
                    else:
                        verdict = "refuted"

            evidence = {
                "checked": {
                    "candidate": sorted(ids) if ids is not None else None,
                    "checker_confidence": score,
                    "verdict": verdict,
                }
            }
            if verdict in ("under_threshold", "checker_abstained", "checker_error"):
                adopt = config.on_unchecked == "pass-through"
            else:
                adopt = verdict in ("corroborated", "claimed") or config.on_fail == "pass-through"
            if adopt:
                return NodeReport(
                    node_path="", plugin=self.name, kind="judge", status=subject.status,
                    candidates=subject.candidates, reason=subject.reason, children=heard,
                    stats=subject.stats, evidence=evidence,
                )
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="abstain",
                reason=f"not corroborated: {verdict}", children=heard, evidence=evidence,
            )
        except Exception as exc:
            logger.exception("check judge failed")
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="error",
                reason=f"check judge failed: {exc}", children=heard,
            )
