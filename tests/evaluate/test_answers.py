"""Tests for `impostarr.evaluate.answers`: expectation parsing, resolution
to maparr episode ids through a stub client, and answers-file loading.

The stub show's maparr ids (101..) are deliberately unrelated to its
season/episode numbers, and tvdb and tvmaze number the same episodes
differently (tvmaze S04E16 is tvdb S05E16), so a resolution that passed
numbers through, or ignored the system, would return the wrong ids.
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
from tests.plugins.conftest import SHOW_ID, StubMaparr, maparr_episode, maparr_show


def _doc(episode_id: int, tvdb: tuple[int, int], tvmaze: tuple[int, int] | None = None, **kw):
    doc = maparr_episode(episode_id, *tvdb, **kw)
    if tvmaze is not None:
        doc["alt"]["tvmaze"] = {
            "id": 9000 + episode_id, "season": tvmaze[0], "episode": tvmaze[1], "join": "title",
        }
    return doc


@pytest.fixture
def maparr() -> StubMaparr:
    return StubMaparr(
        maparr_show(),
        [
            _doc(101, (5, 15), (4, 15)),
            _doc(102, (5, 16), (4, 16)),
            _doc(103, (5, 17), (4, 17)),
            # same numbers under tvdb in a different show: must never match.
            _doc(201, (5, 16), (4, 16), show=2),
        ],
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("maparr:26", Expectation(system="maparr", ids=(26,))),
        ("maparr:26+27", Expectation(system="maparr", ids=(26, 27))),
        ("tvdb:S05E18", Expectation(system="tvdb", season=5, episodes=(18,))),
        ("tvdb:s05e18", Expectation(system="tvdb", season=5, episodes=(18,))),
        ("tvdb:S05E01-E02", Expectation(system="tvdb", season=5, episodes=(1, 2))),
        ("tvmaze:S04E16", Expectation(system="tvmaze", season=4, episodes=(16,))),
        ("scene:S04E16", Expectation(system="scene", season=4, episodes=(16,))),
        ("addic7ed:S04E09", Expectation(system="addic7ed", season=4, episodes=(9,))),
    ],
)
def test_parse_accepts(text, expected):
    assert parse_expectation(text) == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("S05E18", "no source"),
        ("declared:S05E18", "unresolvable source"),
        ("nope:S05E18", "unresolvable source"),
        ("TVDB:S05E18", "unresolvable source"),
        ("tvdb:not-a-tuple", "not a valid expectation tuple"),
        ("tvmaze:garbage", "not a valid expectation tuple"),
        ("tvdb:S05E05-E02", "descending range"),
        ("maparr:S05E18", "not a valid maparr expectation"),
        ("maparr:", "not a valid maparr expectation"),
        ("maparr:26+", "not a valid maparr expectation"),
    ],
)
def test_parse_rejects(text, message):
    with pytest.raises(ValueError, match=message):
        parse_expectation(text)


async def test_resolve_maparr_ids_are_the_ids_themselves(maparr):
    result = await resolve_expectation(parse_expectation("maparr:26+27"), maparr, SHOW_ID)

    assert result == frozenset({26, 27})


async def test_resolve_returns_the_stub_documents_ids_not_the_numbers(maparr):
    result = await resolve_expectation(parse_expectation("tvdb:S05E16"), maparr, SHOW_ID)

    assert result == frozenset({102})


async def test_resolve_follows_the_named_system(maparr):
    # tvmaze 4x16 and tvdb 5x16 are the same episode; tvdb 4x16 does not exist.
    assert await resolve_expectation(parse_expectation("tvmaze:S04E16"), maparr, SHOW_ID) == {102}
    with pytest.raises(ValueError, match="does not resolve"):
        await resolve_expectation(parse_expectation("tvdb:S04E16"), maparr, SHOW_ID)


async def test_resolve_range_is_the_union(maparr):
    result = await resolve_expectation(parse_expectation("tvdb:S05E15-E17"), maparr, SHOW_ID)

    assert result == frozenset({101, 102, 103})


async def test_resolve_is_scoped_to_the_show(maparr):
    result = await resolve_expectation(parse_expectation("tvdb:S05E16"), maparr, 2)

    assert result == frozenset({201})


async def test_resolve_unknown_number_raises(maparr):
    with pytest.raises(ValueError, match="0 maparr episodes"):
        await resolve_expectation(parse_expectation("tvdb:S05E99"), maparr, SHOW_ID)


async def test_resolve_partial_range_raises(maparr):
    with pytest.raises(ValueError, match="does not resolve"):
        await resolve_expectation(parse_expectation("tvdb:S05E17-E18"), maparr, SHOW_ID)


async def test_resolve_ambiguous_number_raises():
    ambiguous = StubMaparr(maparr_show(), [_doc(101, (5, 16)), _doc(102, (5, 16))])

    with pytest.raises(ValueError, match="2 maparr episodes"):
        await resolve_expectation(parse_expectation("tvdb:S05E16"), ambiguous, SHOW_ID)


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
            expect=Expectation(system="tvdb", season=5, episodes=(18,)),
        ),
        AnswerEntry(
            path=Path("/media/tv/Show/S05E19.mkv"),
            expect=Expectation(system="tvdb", season=5, episodes=(19,)),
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
