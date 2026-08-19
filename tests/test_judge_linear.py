from __future__ import annotations

import pytest

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_linear import LinearConfig, LinearJudge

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
    """pairs: list of (confidence, NormalizedCandidate, claimed)"""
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


async def test_weighted_arithmetic_mean_default_weight_1():
    judge = LinearJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.5)
    assert cand.evidence == {"claimed": True}


async def test_weights_applied_per_child_label():
    judge = LinearJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, LinearConfig(weights={"a": 3.0, "b": 1.0}), _FakeCtx())
    [cand] = report.candidates
    # (0.9*3 + 0.1*1) / 4 = 0.7
    assert cand.confidence == pytest.approx(0.7)


async def test_falls_back_to_plugin_name_when_no_label():
    judge = LinearJudge()
    children = [
        _ok(None, "whisper-subs", [(0.9, CLAIMED, True)]),
        _ok(None, "subs-llm", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(
        children, LinearConfig(weights={"whisper-subs": 3.0}), _FakeCtx()
    )
    [cand] = report.candidates
    assert cand.confidence == pytest.approx((0.9 * 3 + 0.1 * 1) / 4)


async def test_pools_multiple_keys_independently():
    judge = LinearJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True), (0.2, ALT, False)]),
        _ok("b", "b", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    by_key = {c.key.episode_ids: c for c in report.candidates}
    assert by_key[frozenset({10})].confidence == pytest.approx(0.5)
    assert by_key[frozenset({11})].confidence == pytest.approx(0.2)
    assert by_key[frozenset({11})].evidence == {}


async def test_intra_child_dedupe_takes_max_confidence():
    judge = LinearJudge()
    children = [_ok("a", "a", [(0.4, CLAIMED, False), (0.9, CLAIMED, True)])]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert cand.evidence == {"claimed": True}


async def test_abstain_and_error_children_excluded_from_pool_but_kept_in_children():
    judge = LinearJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _abstain("b", "b"),
        _error("c", "c"),
    ]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert len(report.children) == 3
    assert {c.status for c in report.children} == {"ok", "abstain", "error"}


async def test_zero_ok_children_abstains():
    judge = LinearJudge()
    children = [_abstain("a", "a"), _error("b", "b")]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.reason
    assert report.candidates == []
    assert len(report.children) == 2


async def test_no_children_abstains():
    judge = LinearJudge()
    report = await judge.weigh([], LinearConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.children == []


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = LinearJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, LinearConfig(), _FakeCtx())
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = LinearJudge()
    report = await judge.weigh([_ExplodingHandle()], LinearConfig(), _FakeCtx())
    assert report.status == "error"
    assert report.reason
    assert report.candidates == []


def test_judge_metadata():
    assert LinearJudge.name == "linear"
    assert LinearJudge.pure is True
    assert LinearJudge.order_sensitive is False
    assert LinearJudge.config_model is LinearConfig
