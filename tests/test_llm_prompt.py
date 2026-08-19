from __future__ import annotations

from impostarr.llm import build_episode_roster
from impostarr.sonarr import Episode

EPISODES = [
    {"id": 101, "season_number": 1, "episode_number": 1, "title": "Pilot", "overview": "It begins."},
    {"id": 102, "season_number": 1, "episode_number": 2, "title": "Second", "overview": None},
    {"id": 688, "season_number": 5, "episode_number": 17, "title": "Every Which Way But Lose", "overview": "Football dialogue."},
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


def test_synopsis_included_when_present_missing_renders_title_only():
    roster = build_episode_roster(EPISODES)

    pilot_line = next(line for line in roster.lines if "e101" in line)
    second_line = next(line for line in roster.lines if "e102" in line)

    assert "Pilot" in pilot_line
    assert "It begins." in pilot_line

    # No overview on episode 102 -- title-only line, episode still present
    # (not dropped).
    assert "Second" in second_line
    assert "e102" in second_line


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


def test_overview_from_sonarr_episode_model_reaches_the_rendered_roster():
    # End-to-end proof, not just a fixture dict: a Sonarr `Episode` parsed
    # from an API-shaped payload, model_dump()ed the way pipeline.py's
    # `_get_series_context` builds `SeriesContext.episodes`, must carry its
    # overview all the way to the rendered prompt line.
    episode = Episode.model_validate(
        {
            "id": 688,
            "seasonNumber": 5,
            "episodeNumber": 17,
            "title": "Every Which Way But Lose",
            "overview": "Football dialogue.",
            "episodeFileId": 1,
            "hasFile": True,
        }
    )

    roster = build_episode_roster([episode.model_dump()])

    line = next(line for line in roster.lines if "e688" in line)
    assert "Every Which Way But Lose" in line
    assert "Football dialogue." in line
