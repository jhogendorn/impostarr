from __future__ import annotations

from impostarr.candidates import (
    CrossSeriesCandidate,
    InSeriesCandidate,
    JunkCandidate,
    candidate_key,
)
from impostarr.dag.adapter import sheet_from_ruling
from impostarr.dag.report import CandidateScore, NodeReport

CLAIMED = frozenset({10})
CLAIMED_KEY = CLAIMED
ALT = frozenset({11})


def IN(episode_ids: frozenset[int]) -> InSeriesCandidate:
    return InSeriesCandidate(episode_ids=episode_ids)


CROSS = CrossSeriesCandidate(external_ids={"tvdb": 5000})
JUNK = JunkCandidate()


def _report(
    *,
    kind: str = "judge",
    status: str = "ok",
    candidates: list[CandidateScore] | None = None,
    children: list[NodeReport] | None = None,
    plugin: str = "root",
) -> NodeReport:
    return NodeReport(
        node_path="court[0]",
        plugin=plugin,
        kind=kind,
        status=status,
        candidates=candidates or [],
        children=children or [],
    )


def _expert_leaf(node_path: str, *, status: str = "ok", claimed: bool = True) -> NodeReport:
    candidates = (
        [CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True})]
        if status == "ok"
        else []
    )
    return NodeReport(
        node_path=node_path, plugin="fake-expert", kind="expert", status=status,
        candidates=candidates,
    )


def test_claimed_present_maps_to_s_claimed():
    ruling = _report(
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True})],
        children=[_expert_leaf("court[0].hears[0]")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_claimed == 0.9
    assert sheet.s_alt is None
    assert sheet.applicable_count == 1


def test_claimed_absent_from_ruling_is_none():
    # Root reports only a non-claimed candidate -- defensive fallback, not
    # something the default (single-logodds-root) court can actually
    # produce given the executor's claimed-key rule, but the adapter must
    # not crash or fabricate a value.
    ruling = _report(
        candidates=[CandidateScore(key=IN(ALT), confidence=0.8, evidence={})],
        children=[_expert_leaf("court[0].hears[0]")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_claimed is None
    assert sheet.s_alt == 0.8
    assert sheet.alt_key == ALT
    assert sheet.alt_kind == "in_series"


def test_cross_series_alt():
    ruling = _report(
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.1, evidence={"claimed": True}),
            CandidateScore(key=CROSS, confidence=0.9, evidence={}),
        ],
        children=[_expert_leaf("court[0].hears[0]")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_claimed == 0.1
    assert sheet.s_alt == 0.9
    assert sheet.alt_key == candidate_key(CROSS)
    assert sheet.alt_kind == "cross_series"


def test_junk_alt_is_eligible_exactly_like_aggregate():
    # aggregate() never excluded junk from alt selection -- the highest-
    # scoring non-claimed key wins regardless of kind -- so the adapter
    # mirrors that (no junk-specific carve-out).
    ruling = _report(
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.1, evidence={"claimed": True}),
            CandidateScore(key=JUNK, confidence=0.9, evidence={}),
        ],
        children=[_expert_leaf("court[0].hears[0]")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_alt == 0.9
    assert sheet.alt_key == candidate_key(JUNK)
    assert sheet.alt_kind == "junk"


def test_zero_ok_experts_yields_all_none_sheet():
    ruling = _report(
        status="abstain",
        candidates=[],
        children=[_expert_leaf("court[0].hears[0]", status="abstain")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_claimed is None
    assert sheet.s_alt is None
    assert sheet.alt_key is None
    assert sheet.alt_kind is None
    assert sheet.applicable_count == 0
    assert sheet.per_candidate == {}
    assert sheet.outliers_excluded == []


def test_applicable_count_recursively_walks_nested_experts():
    nested_judge = _report(
        kind="judge",
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.6, evidence={"claimed": True})],
        children=[
            _expert_leaf("court[0].hears[0].hears[0]"),
            _expert_leaf("court[0].hears[0].hears[1]", status="abstain"),
        ],
    )
    tree = _report(
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.7, evidence={"claimed": True})],
        children=[nested_judge, _expert_leaf("court[0].hears[1]")],
    )
    sheet = sheet_from_ruling(tree, CLAIMED_KEY)
    # Two ok experts (nested + sibling) count; the abstained nested expert
    # and the two judge nodes themselves (kind="judge") do not.
    assert sheet.applicable_count == 2


def test_per_candidate_uses_key_repr():
    ruling = _report(
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.5, evidence={"claimed": True}),
            CandidateScore(key=IN(ALT), confidence=0.3, evidence={}),
        ],
        children=[_expert_leaf("court[0].hears[0]")],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.per_candidate == {"in_series:10": 0.5, "in_series:11": 0.3}


def test_within_ruling_dedupe_takes_max():
    # A raw expert leaf as the ruling root (no pooling judge above it) can
    # carry two candidates that normalize to the same key -- mirrors
    # aggregate()'s old within-plugin dedupe.
    ruling = NodeReport(
        node_path="court[0]", plugin="fake-expert", kind="expert", status="ok",
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.3, evidence={"claimed": True}),
            CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True}),
        ],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.s_claimed == 0.9
    assert sheet.applicable_count == 1


def test_alt_support_counts_ok_experts_whose_top_pick_is_the_alternate():
    def leaf(path, cands):
        return NodeReport(
            node_path=path, plugin=f"e-{path}", kind="expert", status="ok", candidates=cands,
        )

    claim = CandidateScore(key=IN(CLAIMED), confidence=0.3, evidence={"claimed": True})
    ruling = _report(
        candidates=[claim, CandidateScore(key=IN(ALT), confidence=0.9)],
        children=[
            leaf("a", [CandidateScore(key=IN(ALT), confidence=0.9), claim]),
            leaf("b", [CandidateScore(key=IN(ALT), confidence=0.85), claim]),
            # Names ALT, but its own top pick is something else.
            leaf("c", [CandidateScore(key=IN(frozenset({12})), confidence=0.7),
                       CandidateScore(key=IN(ALT), confidence=0.2), claim]),
            # Top pick is the claim.
            leaf("d", [CandidateScore(key=IN(CLAIMED), confidence=0.6, evidence={"claimed": True}),
                       CandidateScore(key=IN(ALT), confidence=0.5)]),
        ],
    )
    sheet = sheet_from_ruling(ruling, CLAIMED_KEY)
    assert sheet.alt_key == ALT
    assert sheet.alt_support == 2


def _leaf(path: str, plugin: str, top: frozenset[int], status: str = "ok") -> NodeReport:
    cands = [
        CandidateScore(key=IN(top), confidence=0.9),
        CandidateScore(key=IN(CLAIMED), confidence=0.1, evidence={"claimed": True}),
    ]
    return NodeReport(
        node_path=path, plugin=plugin, kind="expert", status=status,
        candidates=cands if status == "ok" else [],
    )


def _ruling_with(*children: NodeReport) -> NodeReport:
    return _report(
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.1, evidence={"claimed": True}),
            CandidateScore(key=IN(ALT), confidence=0.9),
        ],
        children=list(children),
    )


def test_a_non_ok_ancestor_hides_its_subtree():
    """A gate's abstain, a check's discard, an errored judge: the experts
    below were heard but their answers never reached the ruling."""
    gated = _report(status="abstain", children=[_leaf("g.0", "claim-verifier", ALT)])
    discarded = _report(
        status="abstain",
        children=[_leaf("d.0", "subs-llm", ALT), _leaf("d.1", "claim-verifier", ALT)],
    )
    errored = _report(status="error", children=[_leaf("x.0", "other", ALT)])
    sheet = sheet_from_ruling(
        _ruling_with(_leaf("w", "whisper-subs", ALT), gated, discarded, errored), CLAIMED_KEY
    )

    assert sheet.applicable_count == 1
    assert sheet.alt_support == 1


def test_alt_support_counts_one_expert_heard_twice_once():
    check_a = _report(
        children=[_leaf("a.0", "subs-llm", ALT), _leaf("a.1", "claim-verifier", ALT)]
    )
    check_b = _report(
        children=[_leaf("b.0", "transcript-llm", ALT), _leaf("b.1", "claim-verifier", ALT)]
    )
    sheet = sheet_from_ruling(_ruling_with(check_a, check_b), CLAIMED_KEY)

    assert sheet.applicable_count == 4
    assert sheet.alt_support == 3
