from __future__ import annotations

from impostarr.candidates import CrossSeriesCandidate, candidate_key
from impostarr.config import Thresholds
from impostarr.scoring import InstanceFlags, Remap, Replace, ScoreSheet, route

CLAIMED = frozenset({10})
ALT = frozenset({11})
CROSS_KEY = candidate_key(CrossSeriesCandidate(external_ids={"tvdb": 5000}))
JUNK_KEY = ("junk",)

DEFAULT_THRESHOLDS = Thresholds()  # quarantine=0.8 auto=0.4 alt=0.8 alt_margin=0.2 auto_min_evidence=2
FLAGS_ON = InstanceFlags(auto_remap=True, auto_replace=True)
FLAGS_OFF = InstanceFlags(auto_remap=False, auto_replace=False)
FLAGS_ON_APPROVAL_REQUIRED = InstanceFlags(auto_remap=True, auto_replace=True, approval_required=True)


def sheet(
    *,
    s_claimed: float | None,
    s_alt: float | None = None,
    alt_key=None,
    alt_kind=None,
    applicable_count: int,
    alt_support: int = 0,
) -> ScoreSheet:
    return ScoreSheet(
        s_claimed=s_claimed,
        s_alt=s_alt,
        alt_key=alt_key,
        alt_kind=alt_kind,
        applicable_count=applicable_count,
        alt_support=alt_support,
    )


# ---------------------------------------------------------------------------
# route() — table-driven over outcome/action/auto
#
# `ScoreSheet`s below are built by hand rather than via the deleted
# `scoring.aggregate()` (fusion moved to judge packages, see docs/scoring.md
# and tests/test_judge_*.py) -- the numbers mirror what a weight-1.0 linear
# pool of the same per-plugin confidences would have produced, since every
# case here only ever needs route()'s own threshold/margin logic exercised,
# not any particular fusion strategy.
# ---------------------------------------------------------------------------


def test_route_inconclusive_all_abstain():
    decision = route(sheet(s_claimed=None, applicable_count=0), DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "inconclusive"
    assert decision.action is None
    assert decision.auto is False
    assert "no applicable evidence" in decision.reason


def test_route_inconclusive_all_error():
    decision = route(sheet(s_claimed=None, applicable_count=0), DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "inconclusive"
    assert decision.action is None


def test_route_matched_single_plugin_below_min_evidence():
    # min-evidence gates auto REMEDIATION only, not matching.
    s = sheet(s_claimed=0.95, applicable_count=1)
    assert s.applicable_count < DEFAULT_THRESHOLDS.auto_min_evidence
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "matched"
    assert decision.action is None
    assert decision.auto is False


def test_route_mid_band_quarantine():
    decision = route(sheet(s_claimed=0.6, applicable_count=1), DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"
    assert decision.action is None
    assert decision.auto is False


def test_route_low_credible_same_series_alt_both_flags_on_remediate_remap():
    s = sheet(
        s_claimed=0.075, s_alt=0.875, alt_key=ALT, alt_kind="in_series", applicable_count=2,
        alt_support=2,
    )
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "remediate"
    assert decision.auto is True
    assert isinstance(decision.action, Remap)
    assert decision.action.target_episode_ids == ALT


def test_route_low_credible_same_series_alt_auto_remap_off_quarantine_proposed():
    s = sheet(s_claimed=0.075, s_alt=0.875, alt_key=ALT, alt_kind="in_series", applicable_count=2)
    flags = InstanceFlags(auto_remap=False, auto_replace=True)
    decision = route(s, DEFAULT_THRESHOLDS, flags)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Remap)
    assert decision.action.target_episode_ids == ALT


def test_route_low_credible_cross_series_alt_replace():
    s = sheet(
        s_claimed=0.075, s_alt=0.875, alt_key=CROSS_KEY, alt_kind="cross_series", applicable_count=2
    )
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "remediate"
    assert decision.auto is True
    assert isinstance(decision.action, Replace)


def test_route_low_credible_cross_series_alt_auto_replace_off_quarantine_proposed():
    # Pins the replace-side flag gate, mirroring the remap-side test above:
    # auto_replace off -> proposed Replace stays in quarantine, not remediate.
    s = sheet(
        s_claimed=0.075, s_alt=0.875, alt_key=CROSS_KEY, alt_kind="cross_series", applicable_count=2
    )
    flags = InstanceFlags(auto_remap=True, auto_replace=False)
    decision = route(s, DEFAULT_THRESHOLDS, flags)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Replace)


def test_route_low_credible_junk_replace():
    s = sheet(s_claimed=0.075, s_alt=0.875, alt_key=JUNK_KEY, alt_kind="junk", applicable_count=2)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "remediate"
    assert isinstance(decision.action, Replace)


def test_route_low_no_alt_replace():
    s = sheet(s_claimed=0.075, applicable_count=2)
    assert s.s_alt is None
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "remediate"
    assert isinstance(decision.action, Replace)


def test_route_low_alt_below_alt_threshold_replace_not_remap():
    # s_alt (0.5) is below thresholds.alt (0.8): not credible even though
    # alt_kind is in_series and margin would otherwise pass.
    s = sheet(s_claimed=0.1, s_alt=0.5, alt_key=ALT, alt_kind="in_series", applicable_count=2)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert isinstance(decision.action, Replace)


def test_route_low_alt_margin_failure_replace_not_remap():
    # s_alt clears thresholds.alt but the margin over s_claimed is too small:
    # credible requires BOTH conditions, so this falls to Replace.
    thresholds = Thresholds(auto=0.4, alt=0.3, alt_margin=0.2, auto_min_evidence=2)
    s = sheet(s_claimed=0.35, s_alt=0.45, alt_key=ALT, alt_kind="in_series", applicable_count=2)
    assert s.s_alt - s.s_claimed < thresholds.alt_margin
    decision = route(s, thresholds, FLAGS_ON)
    assert isinstance(decision.action, Replace)


def test_route_below_min_evidence_low_score_quarantine_with_proposed_action():
    s = sheet(s_claimed=0.1, applicable_count=1)
    assert s.applicable_count < DEFAULT_THRESHOLDS.auto_min_evidence
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Replace)


# ---------------------------------------------------------------------------
# exact boundary cases
# ---------------------------------------------------------------------------


def test_route_boundary_s_claimed_equals_quarantine_is_matched():
    s = sheet(s_claimed=DEFAULT_THRESHOLDS.quarantine, applicable_count=1)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "matched"


def test_route_boundary_s_claimed_equals_auto_is_quarantine():
    s = sheet(s_claimed=DEFAULT_THRESHOLDS.auto, applicable_count=1)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"


def test_route_approval_required_demotes_otherwise_auto_remap_to_quarantine():
    # Same fixture as test_route_low_credible_same_series_alt_both_flags_on_
    # remediate_remap, which asserts auto=True/remediate with these flags
    # minus approval_required. approval_required=True must short-circuit
    # auto to False regardless of auto_remap/auto_replace/evidence.
    s = sheet(s_claimed=0.075, s_alt=0.875, alt_key=ALT, alt_kind="in_series", applicable_count=2)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON_APPROVAL_REQUIRED)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Remap)
    assert decision.action.target_episode_ids == ALT
    assert "approval_required" in decision.reason


def test_route_boundary_alt_margin_exact_is_credible():
    thresholds = Thresholds(auto=0.3, alt=0.4, alt_margin=0.2, auto_min_evidence=2)
    # s_claimed=0.2, s_alt=0.4: alt >= 0.4 threshold exactly, margin 0.4-0.2=0.2 exactly.
    s = sheet(s_claimed=0.2, s_alt=0.4, alt_key=ALT, alt_kind="in_series", applicable_count=1)
    decision = route(s, thresholds, FLAGS_ON)
    # Credible (boundary satisfied) + in_series alt -> Remap, regardless of auto.
    assert isinstance(decision.action, Remap)
    assert decision.action.target_episode_ids == ALT


# ---------------------------------------------------------------------------
# remap evidence counts the alternate's backers, not every applicable expert
# ---------------------------------------------------------------------------


def test_route_auto_remap_needs_auto_min_evidence_backers_of_the_alternate():
    # Three experts measured something, but only one of them backs ALT.
    s = sheet(
        s_claimed=0.075, s_alt=0.904, alt_key=ALT, alt_kind="in_series", applicable_count=3,
        alt_support=1,
    )
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Remap)
    assert "alt_support=1" in decision.reason


def test_route_auto_replace_still_counts_applicable_experts():
    s = sheet(s_claimed=0.075, applicable_count=2, alt_support=0)
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "remediate"
    assert isinstance(decision.action, Replace)


def test_route_review_band_proposes_credible_remap_never_auto():
    # Measured claim 0.454 sits in [auto, quarantine); a measured 0.904 elsewhere.
    s = sheet(
        s_claimed=0.454, s_alt=0.904, alt_key=ALT, alt_kind="in_series", applicable_count=3,
        alt_support=3,
    )
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"
    assert decision.auto is False
    assert isinstance(decision.action, Remap)
    assert decision.action.target_episode_ids == ALT


def test_route_review_band_without_credible_alt_proposes_nothing():
    s = sheet(
        s_claimed=0.5, s_alt=0.475, alt_key=ALT, alt_kind="in_series", applicable_count=3,
        alt_support=1,
    )
    decision = route(s, DEFAULT_THRESHOLDS, FLAGS_ON)
    assert decision.outcome == "quarantine"
    assert decision.action is None
