from __future__ import annotations

import pytest

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr_judge_fallback import FallbackConfig, FallbackJudge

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


def _ok(label, plugin, pairs, reason=None):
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
            reason=reason,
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


async def test_first_ok_child_wins_verbatim():
    judge = FallbackJudge()
    children = [
        _abstain("a", "a"),
        _ok("b", "b", [(0.9, CLAIMED, True)], reason="matched"),
        _ok("c", "c", [(0.1, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, FallbackConfig(), _FakeCtx())
    assert report.status == "ok"
    [cand] = report.candidates
    assert cand.confidence == pytest.approx(0.9)
    assert report.reason == "matched"
    assert report.plugin == "fallback"


async def test_later_children_never_evaluated():
    judge = FallbackJudge()
    evaluated = []

    class _TrackedHandle(_FakeHandle):
        async def evaluate(self):
            evaluated.append(self.plugin)
            return await super().evaluate()

    children = [
        _TrackedHandle("a", "a", _ok("a", "a", [(0.9, CLAIMED, True)])._report),
        _TrackedHandle("b", "b", _ok("b", "b", [(0.1, CLAIMED, True)])._report),
    ]
    report = await judge.weigh(children, FallbackConfig(), _FakeCtx())
    assert evaluated == ["a"]
    assert len(report.children) == 1


async def test_all_children_evaluated_when_none_ok():
    judge = FallbackJudge()
    children = [_abstain("a", "a"), _error("b", "b")]
    report = await judge.weigh(children, FallbackConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.reason
    assert len(report.children) == 2
    assert report.candidates == []


async def test_no_children_abstains():
    judge = FallbackJudge()
    report = await judge.weigh([], FallbackConfig(), _FakeCtx())
    assert report.status == "abstain"
    assert report.children == []


async def test_children_field_only_holds_what_was_heard():
    judge = FallbackJudge()
    children = [
        _abstain("a", "a"),
        _abstain("b", "b"),
        _ok("c", "c", [(0.7, CLAIMED, True)]),
        _ok("d", "d", [(0.3, CLAIMED, True)]),
    ]
    report = await judge.weigh(children, FallbackConfig(), _FakeCtx())
    assert [c.plugin for c in report.children] == ["a", "b", "c"]


async def test_never_fabricates_candidates_for_unmeasured_keys():
    judge = FallbackJudge()
    children = [
        _abstain("a", "a"),
        _ok("b", "b", [(0.9, CLAIMED, True)]),
        _ok("c", "c", [(0.1, ALT, False)]),
    ]
    report = await judge.weigh(children, FallbackConfig(), _FakeCtx())
    # "c" is never evaluated (winner already found at "b"), so its ALT
    # candidate must not appear -- fallback's report is exactly the
    # winning child's keys, nothing invented or borrowed from later children.
    keys = {c.key.episode_ids for c in report.candidates}
    assert keys == {frozenset({10})}


async def test_weigh_never_raises_on_internal_failure():
    class _ExplodingHandle:
        label = "boom"
        plugin = "boom"
        kind = "expert"

        async def evaluate(self):
            raise RuntimeError("kaboom")

    judge = FallbackJudge()
    report = await judge.weigh([_ExplodingHandle()], FallbackConfig(), _FakeCtx())
    assert report.status == "error"
    assert report.reason
    assert report.candidates == []


def test_judge_metadata():
    assert FallbackJudge.name == "fallback"
    assert FallbackJudge.pure is False
    assert FallbackJudge.order_sensitive is True
    assert FallbackJudge.config_model is FallbackConfig
