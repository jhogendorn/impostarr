"""NodeReport: the uniform contract every court node emits.

Mirrors the spec's "NodeReport: the uniform node contract" section exactly.
An interior node's (judge's) output is indistinguishable in form from a
leaf's (expert's) — that is what makes the tree freely nestable, and why a
judge and an expert share this one model.

False-zero rule: a `confidence` of `0.0` on a `CandidateScore` means either
"I measured this and found no similarity" or a provenance-marked derived
disputation (`derived=True` — the node measured *something else* and is
implicitly disputing the key in question, e.g. the executor's claimed-key
rule, or an expert's own `max(0, 1 - llm_confidence)` inference). It never
means "I could not measure this" — that case is always `status="abstain"`.
A node whose `status` is not `"ok"` therefore carries no candidates at all:
there is nothing measured or derived to report.

`skipped` is executor-stamped, never self-reported: it means the executor
never evaluated this node (tier not reached, fallback already satisfied by
an earlier child), not that the node ran and had nothing to say. No plugin
ever constructs a `NodeReport` with `status="skipped"` itself; only the
executor does, when persisting the tree of unevaluated handles. Because a
`skipped` node was never evaluated, it cannot have children either — there
is no run to have consumed them.

Unlike `PluginResult`, `reason` stays optional even for `abstain`/`error`:
`NodeReport` also covers judges, whose abstain can be self-explanatory from
their children's reports, though the executor still records reasons where
it has them.

`evidence` is structured annotation about the node's own process (a gate's
threshold check, a `check` verdict, the scope an expert was asked under),
which `reason` (prose) and `CandidateScore.evidence` (per key) cannot carry.
A non-`ok` report still carries no candidates, but may carry `evidence`:
that is how a gated or discarded report names what it set aside and why.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ..candidates import NormalizedCandidate

NodeStatus = Literal["ok", "abstain", "error", "skipped"]


class CandidateScore(BaseModel):
    key: NormalizedCandidate
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: dict[str, Any] = Field(default_factory=dict)
    derived: bool = False


class NodeStats(BaseModel):
    duration_s: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost: float | None = None
    provider: str | None = None
    model: str | None = None
    # Additive, executor-stamped: `True`/`False` on every expert-kind report
    # (served from `_lookup_cache` or freshly `identify()`d, respectively --
    # see `dag/executor.py`'s "Caching" docstring section). The executor
    # itself never stamps a judge-kind report, so `cached` stays at the
    # default `None` there -- unless the judge copies a child's (or a fused
    # report's) whole `stats` through verbatim (`impostarr_judge_fallback`/
    # `_tier`), in which case a judge's report can surface a `True`/`False`
    # it inherited rather than one the executor assigned it. Existing
    # consumers that don't read this field are unaffected either way.
    cached: bool | None = None


class NodeReport(BaseModel):
    node_path: str
    label: str | None = None
    plugin: str
    kind: Literal["expert", "judge"]
    status: NodeStatus
    candidates: list[CandidateScore] = Field(default_factory=list)
    reason: str | None = None
    children: list[NodeReport] = Field(default_factory=list)
    stats: NodeStats = Field(default_factory=NodeStats)
    evidence: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _non_ok_has_no_candidates(self) -> NodeReport:
        if self.status != "ok" and self.candidates:
            raise ValueError(f"status={self.status!r} reports carry no candidates")
        return self

    @model_validator(mode="after")
    def _skipped_has_no_children(self) -> NodeReport:
        if self.status == "skipped" and self.children:
            raise ValueError("skipped reports carry no children")
        return self


NodeReport.model_rebuild()
