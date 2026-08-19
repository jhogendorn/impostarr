from __future__ import annotations

import pytest

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_logodds import LogoddsConfig, LogoddsJudge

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


def _job14_children():
    """Job 14 (American Dad S05E07): subs-llm and transcript-llm both call
    the claimed episode a 90% match; whisper-subs reports 0% on it (per
    docs/scoring.md's worked example)."""
    return [
        _ok("subs-llm", "subs-llm", [(0.90, CLAIMED, True)]),
        _ok("transcript-llm", "transcript-llm", [(0.90, CLAIMED, True)]),
        _ok("whisper-subs", "whisper-subs", [(0.00, CLAIMED, True)]),
    ]


async def test_job14_logodds_alone_is_mid_band():
    judge = LogoddsJudge()
    report = await judge.weigh(
        _job14_children(), LogoddsConfig(reject_outliers=False), _FakeCtx()
    )
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.5417880323447795)


async def test_job14_with_outlier_rejection_matches():
    judge = LogoddsJudge()
    report = await judge.weigh(
        _job14_children(), LogoddsConfig(reject_outliers=True), _FakeCtx()
    )
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert cand.evidence["outliers_excluded"] == [
        {"child": "whisper-subs", "confidence": 0.0}
    ]


async def test_default_reject_outliers_is_false():
    assert LogoddsConfig().reject_outliers is False


async def test_symmetric_case_averages_to_half():
    judge = LogoddsJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.5)


async def test_single_report_returned_clamped_without_pooling():
    judge = LogoddsJudge()
    children = [_ok("a", "a", [(0.999999, CLAIMED, True)])]
    report = await judge.weigh(children, LogoddsConfig(eps=0.02), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.98)


async def test_pools_multiple_keys_independently():
    judge = LogoddsJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True), (0.2, ALT, False)]),
        _ok("b", "b", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    by_key = {c.key.episode_ids: c for c in report.candidates}
    assert by_key[frozenset({10})].confidence == pytest.approx(0.5)
    assert by_key[frozenset({11})].confidence == pytest.approx(0.2)


async def test_intra_child_dedupe_takes_max_confidence():
    judge = LogoddsJudge()
    children = [_ok("a", "a", [(0.4, CLAIMED, False), (0.9, CLAIMED, True)])]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert cand.evidence["claimed"] is True


async def test_abstain_and_error_children_excluded_from_pool_but_kept_in_children():
    judge = LogoddsJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _abstain("b", "b"),
        _error("c", "c"),
    ]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert len(report.children) == 3
    assert {c.status for c in report.children} == {"ok", "abstain", "error"}


async def test_zero_ok_children_abstains():
    judge = LogoddsJudge()
    children = [_abstain("a", "a"), _error("b", "b")]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.reason
    assert report.candidates == []


async def test_no_children_abstains():
    judge = LogoddsJudge()
    report = await judge.weigh([], LogoddsConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.children == []


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = LogoddsJudge()
    children = [_ok("a", "a", [(0.9, CLAIMED, True)])]
    report = await judge.weigh(children, LogoddsConfig(), _FakeCtx())
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_outlier_rejection_requires_min_agreeing():
    judge = LogoddsJudge()
    children = [
        _ok("a", "a", [(0.9, CLAIMED, True)]),
        _ok("b", "b", [(0.0, CLAIMED, True)]),
    ]
    report = await judge.weigh(
        children, LogoddsConfig(reject_outliers=True, outlier_min_agreeing=2), _FakeCtx()
    )
    [cand] = report.candidates
    # Only one high report -- rejection does not trigger, so the 0.0 stays pooled.
    assert "outliers_excluded" not in cand.evidence
    assert cand.confidence == pytest.approx(0.30000000000000004)


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = LogoddsJudge()
    report = await judge.weigh([_ExplodingHandle()], LogoddsConfig(), _FakeCtx())
    assert report.status == "error"
    assert report.reason
    assert report.candidates == []


def test_judge_metadata():
    assert LogoddsJudge.name == "logodds"
    assert LogoddsJudge.pure is True
    assert LogoddsJudge.order_sensitive is False
    assert LogoddsJudge.config_model is LogoddsConfig
