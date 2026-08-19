from __future__ import annotations

import pytest

from impostarr.candidates import (
    CrossSeriesCandidate,
    InSeriesCandidate,
    JunkCandidate,
    candidate_key,
)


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
