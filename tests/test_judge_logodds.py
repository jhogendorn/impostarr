from __future__ import annotations

import pytest

from impostarr.candidates import InSeriesCandidate, candidate_key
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
    config = LogoddsConfig(uncorroborated_alt_discount=1.0)
    report = await judge.weigh(children, config, _FakeCtx())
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


# ---------------------------------------------------------------------------
# uncorroborated_alt_discount (docs/specs/2026-09-03-court-vocabulary-design.md)
# ---------------------------------------------------------------------------

X = InSeriesCandidate(episode_ids=frozenset({20}))
KX, KY, KC = frozenset({20}), frozenset({21}), frozenset({10})
Y = InSeriesCandidate(episode_ids=frozenset({21}))


def _expert(label, cands):
    return _FakeHandle(
        label,
        label,
        NodeReport(
            node_path=f"court[0].hears[{label}]",
            plugin=label,
            kind="expert",
            status="ok",
            candidates=cands,
        ),
    )


def _claim(confidence, *, derived=False):
    evidence = {"claimed": True}
    if derived:
        evidence["derived"] = True
    return CandidateScore(key=CLAIMED, confidence=confidence, evidence=evidence)


def _alt(key, confidence):
    return CandidateScore(key=key, confidence=confidence)


def _by_key(report):
    return {candidate_key(c.key): c for c in report.candidates}


async def test_spec_worked_example_discounts_alt_and_drops_its_derived_dispute():
    children = [
        _expert("a", [_claim(0.9)]),
        _expert("b", [_alt(X, 0.9), _claim(0.1, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    cands = _by_key(report)
    assert cands[KC].confidence == pytest.approx(0.9)
    assert cands[KC].evidence["uncorroborated_disputes_excluded"] == ["b"]
    assert cands[KX].confidence == pytest.approx(0.45)
    assert cands[KX].evidence["uncorroborated"] == {"reporter": "b", "discount": 0.5}


async def test_executor_derived_zero_counts_as_derived_dispute():
    children = [
        _expert("a", [_claim(0.9)]),
        _expert(
            "b",
            [
                _alt(X, 0.9),
                CandidateScore(
                    key=CLAIMED, confidence=0.0, evidence={"claimed": True}, derived=True
                ),
            ],
        ),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    assert _by_key(report)[KC].confidence == pytest.approx(0.9)


async def test_alt_named_by_two_experts_is_not_discounted_and_keeps_disputes():
    children = [
        _expert("a", [_claim(0.4)]),
        _expert("b", [_alt(X, 0.9), _claim(0.1, derived=True)]),
        _expert("c", [_alt(X, 0.9), _claim(0.1, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    cands = _by_key(report)
    assert cands[KX].confidence == pytest.approx(0.9)
    assert "uncorroborated" not in cands[KX].evidence
    assert cands[KC].confidence < 0.4
    assert "uncorroborated_disputes_excluded" not in cands[KC].evidence


async def test_measured_alt_in_match_range_is_corroborated_by_its_measurement():
    # Mislabel row 1: whisper-subs measured the claim (0.454) and the true
    # episode (0.904); each LLM names a different, wrong episode.
    children = [
        _expert("whisper-subs", [_alt(X, 0.904), _alt(Y, 0.53), _claim(0.454)]),
        _expert("subs-llm", [_alt(InSeriesCandidate(episode_ids=frozenset({30})), 0.95),
                             _claim(0.05, derived=True)]),
        _expert("transcript-llm", [_alt(InSeriesCandidate(episode_ids=frozenset({31})), 0.75),
                                   _claim(0.25, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    ranked = sorted(
        (c for c in report.candidates if not c.evidence.get("claimed")),
        key=lambda c: -c.confidence,
    )
    assert candidate_key(ranked[0].key) == KX
    assert ranked[0].confidence == pytest.approx(0.904)
    assert all(c.confidence < 0.8 for c in ranked[1:])
    # A measured alternate below corroborate_at is still only one opinion.
    assert _by_key(report)[KY].confidence == pytest.approx(0.265)


async def test_derived_alt_from_non_measuring_expert_is_discounted_even_when_high():
    children = [
        _expert("whisper-subs", [_claim(0.5)]),
        _expert("subs-llm", [_alt(X, 0.95), _claim(0.05, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    assert _by_key(report)[KX].confidence == pytest.approx(0.475)


async def test_single_ok_child_is_never_discounted():
    children = [_expert("subs-llm", [_alt(X, 0.95), _claim(0.05, derived=True)])]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    cands = _by_key(report)
    assert cands[KX].confidence == pytest.approx(0.95)
    assert cands[KC].confidence == pytest.approx(0.05)


async def test_discount_of_one_disables_the_rule():
    children = [
        _expert("a", [_claim(0.9)]),
        _expert("b", [_alt(X, 0.9), _claim(0.1, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(
        children, LogoddsConfig(uncorroborated_alt_discount=1.0), _FakeCtx()
    )
    cands = _by_key(report)
    assert cands[KX].confidence == pytest.approx(0.9)
    assert cands[KC].confidence == pytest.approx(0.5)


async def test_disputes_are_kept_when_dropping_them_would_leave_the_claim_unheard():
    children = [
        _expert("b", [_alt(X, 0.9), _claim(0.1, derived=True)]),
        _expert("c", [_alt(Y, 0.8), _claim(0.2, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    claimed = _by_key(report)[KC]
    assert claimed.confidence < 0.2
    assert "uncorroborated_disputes_excluded" not in claimed.evidence


async def test_measured_match_is_not_diluted_by_a_weak_second_mention():
    # Mislabel row 2: whisper-subs measures the true episode at 0.892; one LLM
    # names it only as a 0.35 third pick. The measurement stands.
    children = [
        _expert("whisper-subs", [_alt(X, 0.892), _claim(0.515)]),
        _expert("subs-llm", [_alt(Y, 0.95), _claim(0.05, derived=True)]),
        _expert("transcript-llm", [_alt(InSeriesCandidate(episode_ids=frozenset({31})), 0.85),
                                   _alt(X, 0.35), _claim(0.15, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    x = _by_key(report)[KX]
    assert x.confidence == pytest.approx(0.892)
    assert x.evidence["measured_match"] == {"reporter": "whisper-subs", "confidence": 0.892}


Z = InSeriesCandidate(episode_ids=frozenset({30}))
KZ = frozenset({30})


def _mislabel_with_llm_consensus():
    # Mislabel row 1 after the LLM experts were given the whole episode:
    # whisper-subs measured the true episode (0.904), and both LLMs now agree
    # on the same wrong cross-season episode.
    return [
        _expert("whisper-subs", [_alt(X, 0.904), _claim(0.454)]),
        _expert("subs-llm", [_alt(Z, 0.95), _claim(0.05, derived=True)]),
        _expert("transcript-llm", [_alt(Z, 0.85), _claim(0.15, derived=True)]),
    ]


async def test_measured_match_outranks_an_alternate_two_opinions_share():
    report = await LogoddsJudge().weigh(
        _mislabel_with_llm_consensus(), LogoddsConfig(), _FakeCtx()
    )
    cands = _by_key(report)
    assert cands[KX].confidence == pytest.approx(0.904)
    assert cands[KZ].confidence < cands[KX].confidence
    assert cands[KZ].confidence < 0.8
    assert cands[KZ].evidence["outranked"] == {"by": "whisper-subs", "discount": 0.5}
    # Their disputes rest on the outranked pick, so the claim keeps its measurement.
    assert cands[KC].confidence == pytest.approx(0.454)
    assert cands[KC].evidence["uncorroborated_disputes_excluded"] == [
        "subs-llm", "transcript-llm"
    ]


async def test_shared_alternate_stands_when_nobody_measured_a_match():
    children = [
        _expert("whisper-subs", [_alt(X, 0.6), _claim(0.3)]),
        _expert("subs-llm", [_alt(Z, 0.95), _claim(0.05, derived=True)]),
        _expert("transcript-llm", [_alt(Z, 0.85), _claim(0.15, derived=True)]),
    ]
    report = await LogoddsJudge().weigh(children, LogoddsConfig(), _FakeCtx())
    cands = _by_key(report)
    assert cands[KZ].confidence > 0.9
    assert "outranked" not in cands[KZ].evidence


async def test_measured_match_does_not_outrank_when_the_discount_is_off():
    report = await LogoddsJudge().weigh(
        _mislabel_with_llm_consensus(),
        LogoddsConfig(uncorroborated_alt_discount=1.0),
        _FakeCtx(),
    )
    cands = _by_key(report)
    assert cands[KZ].confidence > 0.9
    assert "outranked" not in cands[KZ].evidence
