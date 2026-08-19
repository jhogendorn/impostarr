from __future__ import annotations

import pytest

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_consensus import ConsensusConfig, ConsensusJudge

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


class _FakeCtx:
    def resolve_judge(self, name):
        raise KeyError(name)

    def handle_for(self, report):
        raise NotImplementedError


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


def _error(label, plugin, reason="boom"):
    return _FakeHandle(
        label,
        plugin,
        NodeReport(
            node_path=f"court[0].hears[{plugin}]",
            plugin=plugin,
            kind="expert",
            status="error",
            reason=reason,
        ),
    )


async def test_key_at_quorum_survives_with_mean_confidence():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.7, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, ConsensusConfig(quorum=0.5), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.8)
    assert cand.evidence["claimed"] is True


async def test_key_below_quorum_dropped():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", []),
        _ok("c", "c", []),
    ]
    # only 1/3 children reported the claimed key -- below default quorum 0.5
    report = await judge.weigh(children, ConsensusConfig(quorum=0.5), _FakeCtx())
    assert report.status == "ok"
    assert report.candidates == []


async def test_default_quorum_is_half():
    assert ConsensusConfig().quorum == pytest.approx(0.5)


async def test_two_of_three_meets_default_quorum():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.7, CLAIMED, True)]),
        _ok("c", "c", []),
    ]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.8)


async def test_pools_multiple_keys_independently():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True), (0.4, ALT, False)]),
        _ok("b", "b", [(0.7, CLAIMED, True), (0.6, ALT, False)]),
    ]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    by_key = {c.key.episode_ids: c for c in report.candidates}
    assert by_key[frozenset({10})].confidence == pytest.approx(0.8)
    assert by_key[frozenset({11})].confidence == pytest.approx(0.5)


async def test_intra_child_dedupe_takes_max_confidence():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.4, CLAIMED, False), (0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.8, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.85)


async def test_abstain_and_error_children_excluded_from_pool_but_kept_in_children():
    judge = ConsensusJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.7, CLAIMED, True)]),
        _abstain("c", "c"),
        _error("d", "d"),
    ]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.8)
    assert len(report.children) == 4
    assert {c.status for c in report.children} == {"ok", "abstain", "error"}


async def test_zero_ok_children_abstains():
    judge = ConsensusJudge()
    children = [_abstain("a", "a"), _error("b", "b")]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.reason
    assert report.candidates == []


async def test_no_children_abstains():
    judge = ConsensusJudge()
    report = await judge.weigh([], ConsensusConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.children == []


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = ConsensusJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, ConsensusConfig(), _FakeCtx())
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = ConsensusJudge()
    report = await judge.weigh([_ExplodingHandle()], ConsensusConfig(), _FakeCtx())
    assert report.status == "error"
    assert report.reason
    assert report.candidates == []


def test_judge_metadata():
    assert ConsensusJudge.name == "consensus"
    assert ConsensusJudge.pure is True
    assert ConsensusJudge.order_sensitive is False
    assert ConsensusJudge.config_model is ConsensusConfig
