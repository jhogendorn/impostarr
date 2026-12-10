from __future__ import annotations

import pytest
from pydantic import ValidationError

from impostarr.plugins.base import (
    CONTRACT_VERSION,
    Candidate,
    CandidateIdent,
    ClaimedIdent,
    ExternalIds,
    IdentifierPlugin,
    PluginResult,
)


def _claimed_candidate(**overrides) -> Candidate:
    defaults = {
        "confidence": 0.9,
        "ident": CandidateIdent(series="claimed", episode_ids=[101]),
        "evidence": {},
    }
    defaults.update(overrides)
    return Candidate(**defaults)


def test_junk_candidate_carries_no_numbers():
    candidate = Candidate(confidence=0.7, ident=None, evidence={})
    assert candidate.ident is None


def test_claimed_ident_requires_episode_ids():
    # A candidate naming the claimed series must say which episode(s) of it
    # -- an empty id list would key to the empty in-series set.
    with pytest.raises(ValidationError, match="episode_ids is required"):
        CandidateIdent(series="claimed")


def test_cross_series_ident_may_omit_episode_ids():
    # "this is a different show entirely" is a legitimate claim to make
    # without knowing which episode of that show.
    ident = CandidateIdent(series=ExternalIds(tvdb=9))
    assert ident.episode_ids == []


def test_claimed_ident_carries_maparr_ids_only():
    claimed = ClaimedIdent(show=1, episode_ids=[101, 102])
    assert claimed.model_dump() == {"show": 1, "episode_ids": [101, 102]}


def test_contract_version_default_is_the_old_contract():
    # A plugin that never heard of CONTRACT_VERSION declares 1, so the
    # loader can refuse it rather than feed it maparr documents.
    class Bare(IdentifierPlugin):
        name = "bare"
        version = "1.0.0"

        async def identify(self, claimed, assets, ctx):  # pragma: no cover
            raise NotImplementedError

    assert Bare.contract_version == 1
    assert CONTRACT_VERSION == 2


def test_confidence_bounds():
    with pytest.raises(ValidationError):
        _claimed_candidate(confidence=1.1)
    with pytest.raises(ValidationError):
        _claimed_candidate(confidence=-0.1)
    # bounds inclusive
    _claimed_candidate(confidence=0.0)
    _claimed_candidate(confidence=1.0)


def test_external_ids_requires_at_least_one():
    with pytest.raises(ValidationError, match="at least one"):
        ExternalIds()
    ExternalIds(tvdb=123)
    ExternalIds(imdb="tt123")


def test_ok_status_requires_claimed_candidate():
    with pytest.raises(ValidationError, match="claimed"):
        PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=0.5,
                    ident=CandidateIdent(series=ExternalIds(tvdb=9)),
                    evidence={},
                )
            ],
        )


def test_ok_status_with_claimed_candidate_accepted():
    result = PluginResult(status="ok", candidates=[_claimed_candidate()])
    assert result.status == "ok"


def test_ok_status_requires_at_least_one_candidate():
    with pytest.raises(ValidationError, match="claimed"):
        PluginResult(status="ok", candidates=[])


def test_abstain_requires_reason():
    with pytest.raises(ValidationError, match="reason is required"):
        PluginResult(status="abstain")
    result = PluginResult(status="abstain", reason="no reference subtitles")
    assert result.reason == "no reference subtitles"


def test_error_requires_reason():
    with pytest.raises(ValidationError, match="reason is required"):
        PluginResult(status="error")
    result = PluginResult(status="error", reason="library raised")
    assert result.reason == "library raised"
