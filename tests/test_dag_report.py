from __future__ import annotations

import pytest
from pydantic import ValidationError

from impostarr.candidates import InSeriesCandidate, JunkCandidate
from impostarr.dag import CandidateScore, NodeReport, NodeStats


def test_construct_ok_leaf_report():
    report = NodeReport(
        node_path="court[0]",
        label="whisper",
        plugin="whisper-subs",
        kind="expert",
        status="ok",
        candidates=[
            CandidateScore(
                key=InSeriesCandidate(episode_ids=frozenset({1})),
                confidence=0.9,
                evidence={"similarity": 0.9},
            )
        ],
        stats=NodeStats(duration_s=1.2),
    )
    assert report.node_path == "court[0]"
    assert report.candidates[0].confidence == 0.9
    assert report.candidates[0].derived is False
    assert report.children == []


def test_construct_judge_report_with_children():
    child = NodeReport(
        node_path="court[0].hears[0]",
        label=None,
        plugin="whisper-subs",
        kind="expert",
        status="ok",
        candidates=[
            CandidateScore(key=JunkCandidate(), confidence=0.0, evidence={}),
        ],
    )
    parent = NodeReport(
        node_path="court[0]",
        label="pool",
        plugin="logodds",
        kind="judge",
        status="ok",
        candidates=[
            CandidateScore(key=JunkCandidate(), confidence=0.0, evidence={}, derived=True),
        ],
        children=[child],
    )
    assert parent.children[0] is child
    assert parent.children[0].node_path == "court[0].hears[0]"


def test_non_ok_report_rejects_candidates():
    with pytest.raises(ValidationError, match="candidates"):
        NodeReport(
            node_path="court[0]",
            label=None,
            plugin="whisper-subs",
            kind="expert",
            status="abstain",
            reason="no subtitle track",
            candidates=[
                CandidateScore(key=JunkCandidate(), confidence=0.0, evidence={}),
            ],
        )


@pytest.mark.parametrize("status", ["abstain", "error", "skipped"])
def test_non_ok_statuses_accept_empty_candidates(status):
    report = NodeReport(
        node_path="court[0]",
        label=None,
        plugin="whisper-subs",
        kind="expert",
        status=status,
        reason="reason text" if status != "skipped" else None,
        candidates=[],
    )
    assert report.status == status


def test_confidence_above_one_is_invalid():
    with pytest.raises(ValidationError):
        CandidateScore(key=JunkCandidate(), confidence=1.5, evidence={})


def test_confidence_below_zero_is_invalid():
    with pytest.raises(ValidationError):
        CandidateScore(key=JunkCandidate(), confidence=-0.1, evidence={})


@pytest.mark.parametrize("confidence", [0.0, 1.0])
def test_confidence_inclusive_endpoints_are_valid(confidence):
    score = CandidateScore(key=JunkCandidate(), confidence=confidence, evidence={})
    assert score.confidence == confidence


def test_skipped_report_rejects_children():
    child = NodeReport(
        node_path="court[0].hears[0]",
        label=None,
        plugin="whisper-subs",
        kind="expert",
        status="skipped",
        candidates=[],
    )
    with pytest.raises(ValidationError, match="children"):
        NodeReport(
            node_path="court[0]",
            label=None,
            plugin="tier",
            kind="judge",
            status="skipped",
            candidates=[],
            children=[child],
        )


def test_report_evidence_defaults_empty_and_round_trips():
    report = NodeReport(node_path="court[0]", plugin="gate", kind="judge", status="abstain")
    assert report.evidence == {}

    gated = report.model_copy(update={"evidence": {"gated": {"confidence": 0.4}}})
    assert NodeReport.model_validate(gated.model_dump(mode="json")) == gated
