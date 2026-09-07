"""Tests for `impostarr.evaluate.answers`: expectation-tuple parsing,
resolution to Sonarr episode ids, and answers-file loading.

Fixture episode dicts are Sonarr `Episode.model_dump()`-shaped, the shape
`normalize.py`'s matchers (which `resolve_expectation` still drives) read.
The helper lived in `tests/test_normalize.py` until contract v2 retired
that module's subject.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from impostarr.evaluate.answers import (
    AnswerEntry,
    Expectation,
    load_answers,
    parse_expectation,
    resolve_expectation,
)


def ep(
    id: int,
    season_number: int,
    episode_number: int,
    *,
    absolute_episode_number: int | None = None,
    scene_season_number: int | None = None,
    scene_episode_number: int | None = None,
    scene_absolute_episode_number: int | None = None,
) -> dict:
    return {
        "id": id,
        "season_number": season_number,
        "episode_number": episode_number,
        "absolute_episode_number": absolute_episode_number,
        "scene_season_number": scene_season_number,
        "scene_episode_number": scene_episode_number,
        "scene_absolute_episode_number": scene_absolute_episode_number,
    }


def test_parse_tvdb_single_episode():
    exp = parse_expectation("tvdb:S05E18")

    assert exp == Expectation(source="tvdb", season=5, episodes=(18,))


def test_parse_tvdb_range_is_multi_episode():
    exp = parse_expectation("tvdb:S05E01-E02")

    assert exp == Expectation(source="tvdb", season=5, episodes=(1, 2))


@pytest.mark.parametrize("source", ["tmdb", "scene", "absolute"])
def test_parse_accepts_every_resolvable_source(source):
    exp = parse_expectation(f"{source}:S01E01")

    assert exp == Expectation(source=source, season=1, episodes=(1,))


def test_parse_is_case_insensitive_on_the_number_part_only():
    exp = parse_expectation("tvdb:s05e18")

    assert exp == Expectation(source="tvdb", season=5, episodes=(18,))


def test_parse_rejects_bare_number_with_no_source():
    with pytest.raises(ValueError, match="no source"):
        parse_expectation("S05E18")


def test_parse_rejects_declared_source():
    with pytest.raises(ValueError, match="never resolvable"):
        parse_expectation("declared:S05E18")


def test_parse_rejects_unknown_source():
    with pytest.raises(ValueError, match="unresolvable source"):
        parse_expectation("tvmaze:S05E18")


def test_parse_rejects_malformed_tuple():
    with pytest.raises(ValueError):
        parse_expectation("tvdb:not-a-tuple")


def test_parse_rejects_descending_range():
    with pytest.raises(ValueError, match="descending range"):
        parse_expectation("tvdb:S05E05-E02")


def test_resolve_expectation_happy_path():
    episodes = [ep(101, 5, 17), ep(102, 5, 18)]
    exp = parse_expectation("tvdb:S05E18")

    result = resolve_expectation(exp, episodes)

    assert result == frozenset({102})


def test_resolve_expectation_multi_episode_union():
    episodes = [ep(101, 5, 1), ep(102, 5, 2), ep(103, 5, 3)]
    exp = parse_expectation("tvdb:S05E01-E02")

    result = resolve_expectation(exp, episodes)

    assert result == frozenset({101, 102})


def test_resolve_expectation_absolute_source():
    episodes = [ep(101, 1, 1, absolute_episode_number=1), ep(201, 2, 1, absolute_episode_number=13)]
    exp = parse_expectation("absolute:S01E13")

    result = resolve_expectation(exp, episodes)

    assert result == frozenset({201})


def test_resolve_expectation_unresolvable_raises():
    episodes = [ep(101, 5, 1)]
    exp = parse_expectation("tvdb:S05E99")

    with pytest.raises(ValueError):
        resolve_expectation(exp, episodes)


def test_resolve_expectation_partial_multi_episode_match_raises():
    episodes = [ep(101, 5, 1)]
    exp = parse_expectation("tvdb:S05E01-E02")

    with pytest.raises(ValueError):
        resolve_expectation(exp, episodes)


def test_load_answers_round_trip(tmp_path):
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        "files:\n"
        "  - path: /media/tv/Show/S05E18.mkv\n"
        '    expect: "tvdb:S05E18"\n'
        "  - path: /media/tv/Show/S05E19.mkv\n"
        '    expect: "tvdb:S05E19"\n'
    )

    entries = load_answers(answers_path)

    assert entries == [
        AnswerEntry(
            path=Path("/media/tv/Show/S05E18.mkv"),
            expect=Expectation(source="tvdb", season=5, episodes=(18,)),
        ),
        AnswerEntry(
            path=Path("/media/tv/Show/S05E19.mkv"),
            expect=Expectation(source="tvdb", season=5, episodes=(19,)),
        ),
    ]


def test_load_answers_rejects_wrong_top_level_shape(tmp_path):
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text("not_files: []\n")

    with pytest.raises(ValueError, match="top-level 'files:' list"):
        load_answers(answers_path)


def test_load_answers_bad_row_error_names_file_and_row(tmp_path):
    answers_path = tmp_path / "answers.yml"
    answers_path.write_text(
        "files:\n"
        "  - path: /media/tv/Show/S05E18.mkv\n"
        '    expect: "tvdb:S05E18"\n'
        "  - path: /media/tv/Show/S05E19.mkv\n"
        # missing 'expect' key on the second row
        "\n"
    )

    with pytest.raises(ValueError, match=re.escape(str(answers_path)) + r".*files\[1\]"):
        load_answers(answers_path)
