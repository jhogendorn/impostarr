"""The default court run end to end by the real executor and real judges,
with fake experts under the real expert names (no network): what the
verifier's confirmation, the `check` nodes and a missing decision model do
to the routed outcome."""

from __future__ import annotations

from typing import ClassVar

import pytest

from impostarr.config import Settings, Thresholds
from impostarr.dag.adapter import sheet_from_ruling
from impostarr.dag.document import parse_court_document
from impostarr.dag.executor import run_court
from impostarr.dag.loader import build_registry, load_court
from impostarr.db import init_db, make_session_factory
from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    CandidateScope,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.loader import LoadedPlugin, load_judges
from impostarr.scoring import InstanceFlags, Remap, route
from impostarr_expert_claim_verifier import ClaimVerifierConfig
from tests.test_executor import make_job, make_job_ctx

CLAIM, X = 100, 200
FLAT_COURT = """\
name: flat
court:
  - judge: tier
    config: {satisfied_when: {claimed: 0.8}}
    hears:
      - expert: whisper-subs
      - expert: subs-llm
      - expert: transcript-llm
"""

# Per expert name: None abstains, else (episode id, confidence) the expert names.
ANSWERS: dict[str, tuple[int, float] | None] = {}
# Decision model: None abstains (no endpoint), else episode id -> probability.
VERIFIER: dict[int, float] | None = None
CALLS: list[tuple[str, CandidateScope | None]] = []


@pytest.fixture(autouse=True)
def _reset():
    global VERIFIER
    ANSWERS.clear()
    CALLS.clear()
    VERIFIER = None


def _ident(episode_id: int) -> CandidateIdent:
    return CandidateIdent(series="claimed", episode_ids=[episode_id])


class _FakeExpert(IdentifierPlugin):
    contract_version = 2
    derived_claim: ClassVar[bool] = False

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        CALLS.append((self.name, None))
        answer = ANSWERS.get(self.name)
        if answer is None:
            return PluginResult(status="abstain", reason="fake")
        episode_id, confidence = answer
        candidates = [Candidate(confidence=confidence, ident=_ident(episode_id))]
        if episode_id != CLAIM and self.derived_claim:
            # The LLM experts' own disputed-claim stand-in.
            candidates.append(
                Candidate(
                    confidence=1 - confidence, ident=_ident(CLAIM), evidence={"derived": True}
                )
            )
        return PluginResult(status="ok", candidates=candidates)


class FakeWhisper(_FakeExpert):
    name, version = "whisper-subs", "1"


class FakeSubsLlm(_FakeExpert):
    name, version, derived_claim = "subs-llm", "1", True


class FakeTranscriptLlm(_FakeExpert):
    name, version, derived_claim = "transcript-llm", "1", True


class FakeVerifier(IdentifierPlugin):
    name, version, contract_version = "claim-verifier", "1", 2
    accepts_scope = True
    config_model = ClaimVerifierConfig

    async def identify(
        self,
        claimed: ClaimedIdent,
        assets: AssetBundle,
        ctx: SeriesContext,
        *,
        scope: CandidateScope | None = None,
    ) -> PluginResult:
        CALLS.append((self.name, scope))
        if VERIFIER is None:
            return PluginResult(status="abstain", reason="no decision model configured")
        asked = [next(iter(ids)) for ids in scope.candidates] if scope else [CLAIM]
        return PluginResult(
            status="ok",
            candidates=[Candidate(confidence=VERIFIER[i], ident=_ident(i)) for i in asked],
        )


def _registry():
    experts = [FakeWhisper(), FakeSubsLlm(), FakeTranscriptLlm(), FakeVerifier()]
    return build_registry([LoadedPlugin(plugin=e, config=None) for e in experts], load_judges())


@pytest.fixture
def session_factory(tmp_path):
    return make_session_factory(init_db(Settings(state_dir=tmp_path / "state")))


async def _run(session_factory, doc=None):
    registry = _registry()
    doc = doc or load_court("default", registry)
    ctx = make_job_ctx(
        make_job(session_factory),
        claimed=ClaimedIdent(show=1, episode_ids=[CLAIM]),
    )
    ruling = await run_court(doc, registry, ctx, session_factory)
    sheet = sheet_from_ruling(ruling, frozenset({CLAIM}))
    decision = route(sheet, Thresholds(), InstanceFlags(auto_remap=True, auto_replace=False))
    return ruling, sheet, decision


def _called(name: str) -> list[CandidateScope | None]:
    return [scope for called, scope in CALLS if called == name]


async def test_verifier_confirmation_stops_the_tier_before_the_llms(session_factory):
    global VERIFIER
    VERIFIER = {CLAIM: 0.9}

    ruling, _, decision = await _run(session_factory)

    assert decision.outcome == "matched"
    assert _called("subs-llm") == _called("transcript-llm") == []
    assert [c.label or c.plugin for c in ruling.children] == ["whisper-subs", "verify"]


async def test_raw_0_66_clears_the_bar_after_calibration(session_factory):
    global VERIFIER
    VERIFIER = {CLAIM: 0.66}

    _, sheet, decision = await _run(session_factory)

    assert sheet.s_claimed >= Thresholds().quarantine
    assert decision.outcome == "matched"


async def test_corroborated_alternate_reaches_fusion_and_routes_a_remap(session_factory):
    global VERIFIER
    VERIFIER = {CLAIM: 0.3, X: 0.6}
    ANSWERS["subs-llm"] = (X, 0.9)

    ruling, sheet, decision = await _run(session_factory)

    assert _called("claim-verifier")[1:] == [CandidateScope(candidates=(frozenset({X}),))]
    check = ruling.children[2]
    assert check.status == "ok"
    assert check.evidence["checked"]["verdict"] == "corroborated"
    assert sheet.alt_key == frozenset({X})
    assert decision.action == Remap(target_episode_ids=frozenset({X}))
    assert decision.outcome == "remediate"  # subs-llm and the verifier back X


async def test_refuted_alternate_is_discarded_and_no_remap_is_proposed(session_factory):
    global VERIFIER
    VERIFIER = {CLAIM: 0.3, X: 0.2}
    ANSWERS["subs-llm"] = (X, 0.9)

    ruling, sheet, decision = await _run(session_factory)

    check = ruling.children[2]
    assert (check.status, check.evidence["checked"]["verdict"]) == ("abstain", "refuted")
    assert sheet.alt_key is None
    assert not isinstance(decision.action, Remap)


@pytest.mark.parametrize(
    "answers",
    [
        {"subs-llm": (CLAIM, 0.9), "transcript-llm": (CLAIM, 0.85)},
        {"subs-llm": (X, 0.9), "transcript-llm": (X, 0.85)},
        {"subs-llm": (X, 0.95), "transcript-llm": (CLAIM, 0.7)},
        {"whisper-subs": (CLAIM, 0.3), "subs-llm": (X, 0.9), "transcript-llm": (X, 0.6)},
        {"whisper-subs": (CLAIM, 0.9), "subs-llm": (X, 0.9)},
        {"subs-llm": (X, 0.9)},
        {},
        {"subs-llm": (X, 0.45), "transcript-llm": (CLAIM, 0.7)},
        {"whisper-subs": (CLAIM, 0.5), "subs-llm": (X, 0.4), "transcript-llm": (X, 0.45)},
    ],
)
async def test_without_a_decision_model_the_court_routes_like_the_flat_court(
    tmp_path, answers
):
    new, flat = await _both_courts(tmp_path, answers)

    assert (new[1].outcome, new[1].action, new[1].auto) == (
        flat[1].outcome, flat[1].action, flat[1].auto,
    )
    assert new[0].alt_support == flat[0].alt_support


async def test_without_a_decision_model_a_weak_lone_llm_alternate_still_counts(tmp_path):
    """An alternate below the check's min_confidence is never put to the
    checker, so it is unchecked and passes through like any other answer the
    verifier did not rule on: the flat court's outcome, not a silent drop."""
    new, flat = await _both_courts(tmp_path, {"subs-llm": (X, 0.45)})

    assert new[1].outcome == flat[1].outcome == "quarantine"
    assert new[1].action == flat[1].action


async def _both_courts(tmp_path, answers):
    out = []
    for name, doc in (("default", None), ("flat", parse_court_document(FLAT_COURT))):
        ANSWERS.clear()
        ANSWERS.update(answers)
        factory = make_session_factory(init_db(Settings(state_dir=tmp_path / name)))
        _, sheet, decision = await _run(factory, doc)
        out.append((sheet, decision))
    return out


async def test_both_llms_corroborated_ask_the_verifier_once_and_count_it_once(session_factory):
    global VERIFIER
    VERIFIER = {CLAIM: 0.3, X: 0.6}
    ANSWERS["subs-llm"] = (X, 0.9)
    ANSWERS["transcript-llm"] = (X, 0.85)

    ruling, sheet, decision = await _run(session_factory)

    scoped = CandidateScope(candidates=(frozenset({X}),))
    assert _called("claim-verifier") == [None, scoped]  # the second is a cache hit
    second_checker = ruling.children[3].children[1]
    assert second_checker.stats.cached is True
    assert sheet.alt_support == 3  # subs-llm, transcript-llm, claim-verifier
    assert decision.action == Remap(target_episode_ids=frozenset({X}))
