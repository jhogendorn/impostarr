from __future__ import annotations

import pytest

from impostarr.candidates import (
    CrossSeriesCandidate,
    InSeriesCandidate,
    JunkCandidate,
    candidate_key,
    candidate_key_from_ident,
)
from impostarr.plugins.base import CandidateIdent, ExternalIds


def test_in_series_key_is_episode_ids_frozenset():
    key = candidate_key(InSeriesCandidate(episode_ids=frozenset({1, 2})))
    assert key == frozenset({1, 2})


def test_in_series_key_ignores_ordering():
    a = candidate_key(InSeriesCandidate(episode_ids=frozenset({2, 1})))
    b = candidate_key(InSeriesCandidate(episode_ids=frozenset({1, 2})))
    assert a == b


def test_cross_series_key_is_sorted_tuple():
    key = candidate_key(CrossSeriesCandidate(external_ids={"tmdb": 2, "tvdb": 1}))
    assert key == ("cross", (("tmdb", 2), ("tvdb", 1)))


def test_junk_key():
    assert candidate_key(JunkCandidate()) == ("junk",)


def test_keys_are_hashable():
    keys = {
        candidate_key(InSeriesCandidate(episode_ids=frozenset({1}))),
        candidate_key(CrossSeriesCandidate(external_ids={"tvdb": 1})),
        candidate_key(JunkCandidate()),
    }
    assert len(keys) == 3


def test_rejects_non_normalized_candidate():
    with pytest.raises(TypeError):
        candidate_key("not a candidate")  # type: ignore[arg-type]


# -- candidate_key_from_ident ------------------------------------------------


def test_key_from_claimed_ident_is_its_own_episode_ids():
    key = candidate_key_from_ident(
        CandidateIdent(series="claimed", episode_ids=[8085, 8086])
    )
    assert key == InSeriesCandidate(episode_ids=frozenset({8085, 8086}))


def test_key_from_missing_ident_is_junk():
    """`ident is None` is an expert's negative evidence -- there is nothing
    to name, so it keys to junk."""
    assert candidate_key_from_ident(None) == JunkCandidate()


def test_key_from_external_ids_ident_is_cross_series():
    key = candidate_key_from_ident(CandidateIdent(series=ExternalIds(tvdb=73141)))
    assert key == CrossSeriesCandidate(external_ids={"tvdb": 73141})


def test_cross_series_key_is_show_level_and_drops_episode_ids():
    """A cross-series key names the show, exactly as it did before contract
    v2; any episode ids alongside it describe a different show's numbering
    and have no place in a key compared against this show's."""
    key = candidate_key_from_ident(
        CandidateIdent(series=ExternalIds(tvdb=73141), episode_ids=[1, 2])
    )
    assert key == CrossSeriesCandidate(external_ids={"tvdb": 73141})


def test_cross_series_key_omits_unset_external_ids():
    key = candidate_key_from_ident(
        CandidateIdent(series=ExternalIds(tvdb=73141, imdb="tt0397306"))
    )
    assert key.external_ids == {"tvdb": 73141, "imdb": "tt0397306"}


def test_key_from_ident_needs_no_episode_list():
    """The whole point of contract v2: keying is a pure read of the ident,
    with no `SeriesContext` to resolve numbers against and no
    `Unnormalizable` outcome to drop."""
    ident = CandidateIdent(series="claimed", episode_ids=[999999])
    assert candidate_key(candidate_key_from_ident(ident)) == frozenset({999999})
