from __future__ import annotations

import pytest

from impostarr.llm import build_episode_roster
from tests.plugins.conftest import maparr_episode

EPISODES = [
    maparr_episode(101, 1, 1, title="Pilot", synopsis="It begins."),
    maparr_episode(102, 1, 2, title="Second", synopsis=None),
    maparr_episode(
        688, 5, 17, title="Every Which Way But Lose", synopsis="Football dialogue."
    ),
]


def test_roster_covers_whole_series_not_scoped_to_claimed_season():
    roster = build_episode_roster(EPISODES)

    # All three episodes, spanning season 1 and season 5, are represented --
    # nothing filters by a "claimed" season since this builder never
    # receives one.
    assert roster.resolve("e101") == 101
    assert roster.resolve("e102") == 102
    assert roster.resolve("e688") == 688
    assert len(roster.lines) == 3


def test_roster_line_names_the_maparr_id():
    roster = build_episode_roster(EPISODES)

    assert roster.lines[0] == "[e101] Pilot — It begins."


def test_synopsis_included_when_present_missing_renders_title_only():
    roster = build_episode_roster(EPISODES)

    pilot_line = next(line for line in roster.lines if "e101" in line)
    second_line = next(line for line in roster.lines if "e102" in line)

    assert "Pilot" in pilot_line
    assert "It begins." in pilot_line

    # No synopsis on episode 102 -- title-only line, episode still present
    # (not dropped).
    assert second_line == "[e102] Second"


def test_missing_title_does_not_render_the_literal_string_none():
    # doc.get("title") only defaults when the key is absent; a maparr
    # document carries "title": None for an episode its lane system does
    # not name, so the key is present with a None value.
    roster = build_episode_roster([maparr_episode(201, 1, 1, title=None)])

    line = next(line for line in roster.lines if "e201" in line)
    assert "None" not in line


def test_ref_resolution_round_trips_unknown_ref_returns_none():
    roster = build_episode_roster(EPISODES)

    assert roster.resolve("e688") == 688
    assert roster.resolve("e999999") is None


def test_resolve_is_bracket_tolerant():
    roster = build_episode_roster(EPISODES)

    # Observed under json_object mode: some providers wrap the ref in
    # brackets as literally emitted in the prompt (e.g. "[e688]").
    assert roster.resolve("[e688]") == 688
    assert roster.resolve("e688") == 688


def test_malformed_episode_document_missing_id_raises():
    # `id` is direct-indexed (never defaulted) so a malformed document fails
    # loudly instead of silently producing a bogus roster entry.
    with pytest.raises(KeyError):
        build_episode_roster([{"season": 1, "episode": 1}])


def test_unnumbered_episode_sorts_last_rather_than_crashing():
    # A document whose lane system does not number it still earns a roster
    # line -- the model can identify it by title/synopsis alone.
    unnumbered = maparr_episode(300, 1, 9, title="Extra")
    unnumbered["season"] = unnumbered["episode"] = None

    roster = build_episode_roster([unnumbered, *EPISODES])

    assert [line.split("]")[0] for line in roster.lines] == [
        "[e101", "[e102", "[e688", "[e300"
    ]
