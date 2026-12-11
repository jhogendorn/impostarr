from __future__ import annotations

import pytest
from pydantic import ValidationError

from impostarr.candidates import CrossSeriesCandidate, InSeriesCandidate
from impostarr.dag import CandidateScore, NodeReport, NodeStats
from impostarr.plugins import CandidateScope
from impostarr_judge_check import CheckConfig, CheckJudge

CLAIMED = InSeriesCandidate(episode_ids=frozenset({10}))
X = InSeriesCandidate(episode_ids=frozenset({11}))
Y = InSeriesCandidate(episode_ids=frozenset({12}))


class _FakeHandle:
    def __init__(self, report):
        self.label = report.label
        self.plugin = report.plugin
        self.kind = report.kind
        self._report = report
        self.scopes: list[CandidateScope | None] = []

    async def evaluate(self, *, scope=None) -> NodeReport:
        self.scopes.append(scope)
        return self._report


def _report(plugin, status="ok", candidates=()):
    return NodeReport(
        node_path=f"court[0].{plugin}", plugin=plugin, kind="expert", status=status,
        candidates=list(candidates) if status == "ok" else [], reason=f"{plugin} says",
        stats=NodeStats(model=plugin),
    )


def _claim(confidence, **kw):
    return CandidateScore(key=CLAIMED, confidence=confidence, evidence={"claimed": True}, **kw)


def subject(*candidates, status="ok"):
    return _FakeHandle(_report("subs-llm", status, candidates))


def checker(x=None, status="ok"):
    candidates = [_claim(0.0, derived=True)]
    if x is not None:
        candidates.insert(0, CandidateScore(key=X, confidence=x))
    return _FakeHandle(_report("claim-verifier", status, candidates))


async def _weigh(children, **cfg) -> NodeReport:
    cfg.setdefault("min_confidence", 0.5)
    return await CheckJudge().weigh(children, CheckConfig(**cfg), ctx=None)


def _names_x():
    return subject(
        CandidateScore(key=X, confidence=0.9),
        CandidateScore(key=CLAIMED, confidence=0.1, evidence={"claimed": True, "derived": True}),
    )


def _adopted(report: NodeReport, subj: _FakeHandle) -> None:
    assert report.status == subj._report.status
    assert report.candidates == subj._report.candidates
    assert report.stats == subj._report.stats
    assert report.reason == subj._report.reason


def test_check_metadata_and_config():
    assert CheckJudge.name == "check"
    assert CheckJudge.order_sensitive is True
    assert CheckJudge.pure is False
    assert CheckJudge.scoped_children == (1,)
    with pytest.raises(ValidationError):
        CheckConfig()
    cfg = CheckConfig(min_confidence=0.5)
    assert (cfg.corroborate_at, cfg.on_fail, cfg.on_unchecked, cfg.skip_claimed) == (
        0.8, "discard", "discard", False,
    )


async def test_corroborated_adopts_the_subject_and_scopes_the_checker_to_its_top():
    subj, chk = _names_x(), checker(0.5)
    report = await _weigh([subj, chk], corroborate_at=0.35)

    assert chk.scopes == [CandidateScope(candidates=(frozenset({11}),))]
    _adopted(report, subj)
    assert report.children == [subj._report, chk._report]
    assert report.evidence == {
        "checked": {"candidate": [11], "checker_confidence": 0.5, "verdict": "corroborated"}
    }


async def test_corroborate_at_defaults_to_0_8():
    report = await _weigh([_names_x(), checker(0.79)])
    assert report.evidence["checked"]["verdict"] == "refuted"


async def test_refuted_discards_by_default():
    subj, chk = _names_x(), checker(0.2)
    report = await _weigh([subj, chk], corroborate_at=0.35)

    assert report.status == "abstain"
    assert report.candidates == []
    assert report.children == [subj._report, chk._report]
    assert report.evidence == {
        "checked": {"candidate": [11], "checker_confidence": 0.2, "verdict": "refuted"}
    }


async def test_refuted_pass_through_adopts_with_the_verdict_recorded():
    subj = _names_x()
    report = await _weigh([subj, checker(0.2)], corroborate_at=0.35, on_fail="pass-through")

    _adopted(report, subj)
    assert report.evidence["checked"]["verdict"] == "refuted"


async def test_unscored_when_the_checker_did_not_score_the_candidate():
    report = await _weigh([_names_x(), checker(None)], corroborate_at=0.35)

    assert report.status == "abstain"
    assert report.evidence == {
        "checked": {"candidate": [11], "checker_confidence": None, "verdict": "unscored"}
    }


@pytest.mark.parametrize(
    ("status", "verdict"), [("abstain", "checker_abstained"), ("error", "checker_error")]
)
async def test_unchecked_follows_on_unchecked_not_on_fail(status, verdict):
    subj, chk = _names_x(), checker(status=status)

    discarded = await _weigh([subj, chk], on_fail="pass-through")
    assert discarded.status == "abstain"
    assert discarded.children == [subj._report, chk._report]
    assert discarded.evidence["checked"]["verdict"] == verdict

    kept = await _weigh([subj, chk], on_unchecked="pass-through")
    _adopted(kept, subj)
    assert kept.evidence["checked"]["verdict"] == verdict


@pytest.mark.parametrize(
    "subj",
    [
        subject(status="abstain"),
        subject(CandidateScore(key=X, confidence=0.49), _claim(0.1)),
        # Only derived or non-in-series candidates: nothing to check.
        subject(
            CandidateScore(key=CrossSeriesCandidate(external_ids={"tvdb": 9}), confidence=0.9),
            _claim(0.9, derived=True),
            CandidateScore(key=Y, confidence=0.9, evidence={"derived": True}),
        ),
    ],
)
async def test_under_threshold_never_hears_the_checker(subj):
    chk = checker(0.9)
    report = await _weigh([subj, chk])

    assert chk.scopes == []
    assert report.status == "abstain"
    assert report.children == [subj._report]
    assert report.evidence["checked"]["verdict"] == "under_threshold"
    assert report.evidence["checked"]["checker_confidence"] is None


async def test_under_threshold_is_unchecked_not_failed():
    # The checker was never asked, so the answer is unchecked, not refuted.
    subj = subject(CandidateScore(key=X, confidence=0.3), _claim(0.1))

    discarded = await _weigh([subj, checker(0.9)], on_fail="pass-through")
    assert discarded.status == "abstain"

    report = await _weigh([subj, checker(0.9)], on_unchecked="pass-through")
    _adopted(report, subj)
    assert report.children == [subj._report]
    assert report.evidence["checked"]["verdict"] == "under_threshold"


async def test_skip_claimed_adopts_a_claimed_top_without_the_checker():
    subj = subject(_claim(0.9), CandidateScore(key=X, confidence=0.1))
    chk = checker(0.0)
    report = await _weigh([subj, chk], skip_claimed=True)

    assert chk.scopes == []
    _adopted(report, subj)
    assert report.children == [subj._report]
    assert report.evidence == {
        "checked": {"candidate": [10], "checker_confidence": None, "verdict": "claimed"}
    }


async def test_without_skip_claimed_a_claimed_top_is_checked():
    subj = subject(_claim(0.9))
    chk = _FakeHandle(_report("claim-verifier", candidates=[_claim(0.85)]))
    report = await _weigh([subj, chk])

    assert chk.scopes == [CandidateScope(candidates=(frozenset({10}),))]
    assert report.evidence["checked"]["verdict"] == "corroborated"


async def test_top_candidate_ties_break_on_ascending_ids():
    subj = subject(CandidateScore(key=Y, confidence=0.9), CandidateScore(key=X, confidence=0.9))
    chk = checker(0.9)
    await _weigh([subj, chk])

    assert chk.scopes == [CandidateScope(candidates=(frozenset({11}),))]


@pytest.mark.parametrize("n", [1, 3])
async def test_check_needs_exactly_two_children(n):
    report = await _weigh([_names_x() for _ in range(n)])
    assert report.status == "error"
    assert "two children" in (report.reason or "")
