from __future__ import annotations

import math

import pytest

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_calibrate import CalibrateConfig, CalibrateJudge

CLAIMED = InSeriesCandidate(episode_ids=frozenset({10}))
ALT = InSeriesCandidate(episode_ids=frozenset({11}))
_EPS = 0.02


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


def _expected(confidence: float, scale: float, shift: float) -> float:
    c = min(max(confidence, _EPS), 1.0 - _EPS)
    logit = math.log(c / (1.0 - c))
    calibrated_logit = scale * logit + shift
    return 1.0 / (1.0 + math.exp(-calibrated_logit))


async def test_identity_defaults_pass_through_approximately():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(_expected(0.9, 1.0, 0.0))
    assert cand.confidence == pytest.approx(0.9, abs=1e-9)


async def test_shift_moves_confidence_in_logit_space():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.5, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(shift=1.0), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(_expected(0.5, 1.0, 1.0))


async def test_scale_stretches_confidence_in_logit_space():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(scale=2.0), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(_expected(0.9, 2.0, 0.0))


async def test_clamps_extreme_confidence_before_logit():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.0, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(_expected(0.0, 1.0, 0.0))


async def test_recalibrates_every_candidate_and_preserves_evidence():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True), (0.3, ALT, False)])]
    report = await judge.weigh(children, CalibrateConfig(shift=0.5), _FakeCtx())
    by_key = {c.key.episode_ids: c for c in report.candidates}
    assert by_key[frozenset({10})].confidence == pytest.approx(_expected(0.9, 1.0, 0.5))
    assert by_key[frozenset({10})].evidence == {"claimed": True}
    assert by_key[frozenset({11})].confidence == pytest.approx(_expected(0.3, 1.0, 0.5))
    assert by_key[frozenset({11})].evidence == {}


async def test_zero_children_is_error_not_abstain():
    judge = CalibrateJudge()
    report = await judge.weigh([], CalibrateConfig(), _FakeCtx())
    assert report.status == "error"
    assert "unary" in report.reason.lower()


async def test_two_children_is_error():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)]), _ok("b", "b", [(0.1, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(), _FakeCtx())
    assert report.status == "error"
    assert "unary" in report.reason.lower()
    assert report.candidates == []


async def test_non_ok_child_abstains():
    judge = CalibrateJudge()
    report = await judge.weigh([_abstain("a", "a")], CalibrateConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.reason
    assert len(report.children) == 1


async def test_error_child_abstains():
    judge = CalibrateJudge()
    report = await judge.weigh([_error("a", "a")], CalibrateConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert len(report.children) == 1


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = CalibrateJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, CalibrateConfig(), _FakeCtx())
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = CalibrateJudge()
    report = await judge.weigh([_ExplodingHandle()], CalibrateConfig(), _FakeCtx())
    assert report.status == "error"
    assert report.reason
    assert report.candidates == []


def test_judge_metadata():
    assert CalibrateJudge.name == "calibrate"
    assert CalibrateJudge.pure is True
    assert CalibrateJudge.order_sensitive is False
    assert CalibrateJudge.config_model is CalibrateConfig


def test_default_scale_and_shift_are_identity():
    cfg = CalibrateConfig()
    assert cfg.scale == pytest.approx(1.0)
    assert cfg.shift == pytest.approx(0.0)
