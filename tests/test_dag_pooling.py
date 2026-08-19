from __future__ import annotations

from impostarr.candidates import InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport
from impostarr.dag.pooling import dedupe_candidates

CLAIMED = InSeriesCandidate(episode_ids=frozenset({10}))
ALT = InSeriesCandidate(episode_ids=frozenset({11}))


def _report(pairs: list[tuple[float, object, bool]]) -> NodeReport:
    candidates = [
        CandidateScore(
            key=key, confidence=confidence, evidence={"claimed": True} if claimed else {}
        )
        for confidence, key, claimed in pairs
    ]
    return NodeReport(node_path="court[0]", plugin="p", kind="expert", status="ok", candidates=candidates)


def test_single_candidate_per_key_passes_through():
    report = _report([(0.9, CLAIMED, True)])
    deduped = dedupe_candidates(report)
    key = frozenset({10})
    cand, claimed = deduped[key]
    assert cand.confidence == 0.9
    assert claimed is True


def test_two_candidates_same_key_take_max_confidence():
    report = _report([(0.4, CLAIMED, False), (0.9, CLAIMED, True)])
    deduped = dedupe_candidates(report)
    [(cand, claimed)] = deduped.values()
    assert cand.confidence == 0.9
    assert claimed is True


def test_claimed_flag_ors_across_duplicates_even_when_lower_confidence_wins_is_not_the_claimed_one():
    # The higher-confidence duplicate lacks the claimed flag, but the lower
    # one has it -- the OR must still surface True.
    report = _report([(0.9, CLAIMED, False), (0.4, CLAIMED, True)])
    deduped = dedupe_candidates(report)
    [(cand, claimed)] = deduped.values()
    assert cand.confidence == 0.9
    assert claimed is True


def test_distinct_keys_kept_independently():
    report = _report([(0.9, CLAIMED, True), (0.2, ALT, False)])
    deduped = dedupe_candidates(report)
    assert set(deduped.keys()) == {frozenset({10}), frozenset({11})}
    assert deduped[frozenset({11})][0].confidence == 0.2
    assert deduped[frozenset({11})][1] is False


def test_no_candidates_yields_empty_dict():
    report = NodeReport(
        node_path="court[0]", plugin="p", kind="expert", status="abstain", reason="nothing"
    )
    assert dedupe_candidates(report) == {}
