from __future__ import annotations

import pytest
from pydantic import ValidationError

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport, NodeStats
from impostarr_judge_gate import GateConfig, GateJudge

CLAIMED = InSeriesCandidate(episode_ids=frozenset({10}))
ALT = InSeriesCandidate(episode_ids=frozenset({11}))


class _FakeHandle:
    def __init__(self, report):
        self.label = report.label
        self.plugin = report.plugin
        self.kind = report.kind
        self._report = report

    async def evaluate(self, *, scope=None) -> NodeReport:
        return self._report


def _child(claimed: float | None, status: str = "ok", alt: float = 0.3) -> _FakeHandle:
    candidates = [CandidateScore(key=ALT, confidence=alt)]
    if claimed is not None:
        candidates.append(
            CandidateScore(key=CLAIMED, confidence=claimed, evidence={"claimed": True})
        )
    if status != "ok":
        candidates = []
    return _FakeHandle(
        NodeReport(
            node_path="court[0].hears[0]", plugin="calibrate", kind="judge", status=status,
            candidates=candidates, reason="child reason",
            stats=NodeStats(model="m") if status == "ok" else NodeStats(),
        )
    )


async def _weigh(children, **cfg) -> NodeReport:
    return await GateJudge().weigh(children, GateConfig(**cfg), ctx=None)


def test_gate_metadata():
    assert GateJudge.name == "gate"
    assert GateJudge.pure is True
    assert GateJudge.order_sensitive is False


def test_pass_above_is_required():
    with pytest.raises(ValidationError):
        GateConfig()


@pytest.mark.parametrize(
    ("claimed", "cfg"),
    [
        (0.8, {"pass_above": 0.8}),
        (0.95, {"pass_above": 0.8}),
        (0.15, {"pass_above": 0.85, "pass_below": 0.15}),
        (0.02, {"pass_above": 0.85, "pass_below": 0.15}),
    ],
)
async def test_decisive_claim_passes_the_child_through(claimed, cfg):
    child = _child(claimed)
    report = await _weigh([child], **cfg)

    assert report.status == "ok"
    assert report.candidates == child._report.candidates
    assert report.stats == child._report.stats
    assert report.children == [child._report]
    assert report.evidence == {}


@pytest.mark.parametrize(
    ("claimed", "cfg", "reason"),
    [
        (0.79, {"pass_above": 0.8}, "gated: claimed 0.79 < 0.8"),
        (0.01, {"pass_above": 0.8}, "gated: claimed 0.01 < 0.8"),
        (0.42, {"pass_above": 0.85, "pass_below": 0.15}, "gated: claimed 0.42 in (0.15, 0.85)"),
    ],
)
async def test_undecided_claim_abstains(claimed, cfg, reason):
    child = _child(claimed, alt=0.99)
    report = await _weigh([child], **cfg)

    assert report.status == "abstain"
    assert report.candidates == []
    assert report.children == [child._report]
    assert report.reason == reason
    assert report.evidence == {
        "gated": {
            "confidence": claimed,
            "pass_above": cfg["pass_above"],
            "pass_below": cfg.get("pass_below"),
        }
    }


async def test_top_pick_alone_never_passes():
    """Claimed-key only: a high alternate does not open the gate."""
    report = await _weigh([_child(None, alt=0.99)], pass_above=0.8)

    assert report.status == "abstain"
    assert report.reason == "gated: no claimed-key candidate"
    assert report.evidence["gated"]["confidence"] is None


@pytest.mark.parametrize("status", ["abstain", "error"])
async def test_child_not_ok_abstains(status):
    child = _child(0.9, status=status)
    report = await _weigh([child], pass_above=0.8)

    assert report.status == "abstain"
    assert report.reason == f"gated: child status={status!r}"
    assert report.children == [child._report]


@pytest.mark.parametrize("n", [0, 2])
async def test_gate_is_unary(n):
    report = await _weigh([_child(0.9) for _ in range(n)], pass_above=0.8)

    assert report.status == "error"
    assert "unary" in (report.reason or "")
