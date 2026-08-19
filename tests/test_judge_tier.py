from __future__ import annotations

import pytest
from pydantic import BaseModel

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_tier import SatisfiedWhen, TierConfig, TierJudge

CLAIMED = InSeriesCandidate(episode_ids=frozenset({10}))
ALT = InSeriesCandidate(episode_ids=frozenset({11}))


class _FakeHandle:
    def __init__(self, label, plugin, report):
        self.label = label
        self.plugin = plugin
        self.kind = report.kind
        self._report = report

    async def evaluate(self) -> NodeReport:
        return self._report


def _ok(label, plugin, pairs):
    candidates = [
        CandidateScore(
            key=key, confidence=confidence, evidence={"claimed": True} if claimed else {}
        )
        for confidence, key, claimed in pairs
    ]
    return _FakeHandle(
        label,
        plugin,
        NodeReport(
            node_path=f"court[0].hears[{plugin}]",
            plugin=plugin,
            kind="expert",
            status="ok",
            candidates=candidates,
        ),
    )


def _abstain(label, plugin, reason="nothing to measure"):
    return _FakeHandle(
        label,
        plugin,
        NodeReport(
            node_path=f"court[0].hears[{plugin}]",
            plugin=plugin,
            kind="expert",
            status="abstain",
            reason=reason,
        ),
    )


class _AvgConfig(BaseModel):
    pass


class _AvgJudge:
    """Minimal self-contained fusing judge for tier's tests -- pools ok
    children's candidates per key by plain mean, preserving evidence
    claimed=True if any pooled candidate had it. Deliberately not a real
    impostarr_judge_logodds import: tier's production code never imports
    another judge package either (composition happens only through
    ctx.resolve_judge), so this test double keeps the test as
    self-contained as the code it exercises."""

    name = "avg"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = _AvgConfig

    async def weigh(self, children, config, ctx):
        reports = [await h.evaluate() for h in children]
        ok = [r for r in reports if r.status == "ok"]
        if not ok:
            return NodeReport(
                node_path="", plugin=self.name, kind="judge", status="abstain",
                reason="no ok children", children=reports,
            )
        pooled: dict = {}
        for r in ok:
            for c in r.candidates:
                key = c.key.episode_ids
                acc = pooled.setdefault(key, [[], c.key, False])
                acc[0].append(c.confidence)
                acc[2] = acc[2] or (c.evidence.get("claimed") is True)
        candidates = [
            CandidateScore(
                key=rep_key,
                confidence=sum(confs) / len(confs),
                evidence={"claimed": True} if claimed else {},
            )
            for confs, rep_key, claimed in pooled.values()
        ]
        return NodeReport(
            node_path="", plugin=self.name, kind="judge", status="ok",
            candidates=candidates, children=reports,
        )


class _WrappedHandle:
    def __init__(self, report):
        self.label = report.label
        self.plugin = report.plugin
        self.kind = report.kind
        self._report = report

    async def evaluate(self) -> NodeReport:
        return self._report


class _FakeCtx:
    def __init__(self, judges):
        self._judges = judges

    def resolve_judge(self, name):
        return self._judges[name]

    def handle_for(self, report):
        return _WrappedHandle(report)


def _ctx():
    return _FakeCtx({"avg": _AvgJudge()})


async def test_satisfied_on_first_child_leaves_rest_unheard():
    judge = TierJudge()
    heard_marker = []

    class _TrackedHandle(_FakeHandle):
        async def evaluate(self):
            heard_marker.append(self.plugin)
            return await super().evaluate()

    children = [
        _TrackedHandle("a", "a", _ok("a", "a", [(0.95, CLAIMED, True)])._report),
        _TrackedHandle("b", "b", _ok("b", "b", [(0.99, CLAIMED, True)])._report),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.9))
    report = await judge.weigh(children, config, _ctx())
    assert heard_marker == ["a"]
    assert len(report.children) == 1
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.95)
    assert "satisfied" in report.reason


async def test_not_satisfied_until_second_child_cumulative_fusion():
    judge = TierJudge()
    children = [
        _ok("a", "a", [(0.5, CLAIMED, True)]),
        _ok("b", "b", [(0.9, CLAIMED, True)]),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.6))
    report = await judge.weigh(children, config, _ctx())
    assert len(report.children) == 2
    [cand] = report.candidates
    # cumulative mean of 0.5 and 0.9 -- everything heard so far, not just the latest.
    assert cand.confidence == pytest.approx(0.7)


async def test_exhausted_without_satisfaction_hears_all_children():
    judge = TierJudge()
    children = [
        _ok("a", "a", [(0.3, CLAIMED, True)]),
        _ok("b", "b", [(0.2, CLAIMED, True)]),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.99))
    report = await judge.weigh(children, config, _ctx())
    assert len(report.children) == 2
    assert "exhausted" in report.reason


async def test_no_claimed_flag_never_satisfies():
    judge = TierJudge()
    # High confidence but nothing carries evidence["claimed"] -- tier can
    # never confirm satisfaction and must hear everything.
    children = [
        _ok("a", "a", [(0.99, CLAIMED, False)]),
        _ok("b", "b", [(0.99, CLAIMED, False)]),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh(children, config, _ctx())
    assert len(report.children) == 2
    assert "exhausted" in report.reason


async def test_unknown_fuse_with_is_error():
    judge = TierJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    config = TierConfig(fuse_with="nonexistent", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh(children, config, _ctx())
    assert report.status == "error"
    assert "nonexistent" in report.reason


async def test_no_children_abstains():
    judge = TierJudge()
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh([], config, _ctx())
    assert report.status == "abstain"
    assert report.children == []


async def test_abstain_children_are_preserved_and_fused_over():
    judge = TierJudge()
    children = [
        _abstain("a", "a"),
        _ok("b", "b", [(0.9, CLAIMED, True)]),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh(children, config, _ctx())
    assert len(report.children) == 2
    assert {c.status for c in report.children} == {"abstain", "ok"}
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = TierJudge()
    children = [
        _ok("a", "a", [(0.95, CLAIMED, True)]),
        _ok("b", "b", [(0.99, ALT, False)]),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.9))
    report = await judge.weigh(children, config, _ctx())
    # Satisfied after "a" alone -- "b" (and its ALT candidate) is never
    # heard, so ALT must not appear in tier's report.
    assert len(report.children) == 1
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_all_children_non_ok_abstains_with_children_preserved():
    judge = TierJudge()
    children = [
        _abstain("a", "a"),
        _abstain("b", "b"),
    ]
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh(children, config, _ctx())
    assert report.status == "abstain"
    assert report.reason
    assert report.candidates == []
    assert len(report.children) == 2
    assert {c.status for c in report.children} == {"abstain"}


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = TierJudge()
    config = TierConfig(fuse_with="avg", satisfied_when=SatisfiedWhen(claimed=0.5))
    report = await judge.weigh([_ExplodingHandle()], config, _ctx())
    assert report.status == "error"
    assert report.reason


def test_judge_metadata():
    assert TierJudge.name == "tier"
    assert TierJudge.pure is False
    assert TierJudge.order_sensitive is True
    assert TierJudge.config_model is TierConfig


def test_default_fuse_with_is_logodds():
    assert TierConfig(satisfied_when=SatisfiedWhen(claimed=0.9)).fuse_with == "logodds"
