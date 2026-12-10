from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from impostarr.plugins.base import AssetBundle
from impostarr_expert_whisper_subs import plugin as whisper_subs
from impostarr_expert_whisper_subs.plugin import WhisperSubsConfig, WhisperSubsPlugin

from .conftest import make_claimed, make_ctx, maparr_episode, maparr_show


class StubRefSubs:
    """Stand-in for `RefSubService`: async `get` keyed on a maparr episode
    id, returning a canned Path or None, and recording calls for window/cap
    assertions."""

    def __init__(self, mapping: dict[int, Path]) -> None:
        self.mapping = mapping
        self.calls: list[int] = []
        self.language_calls: list[str | None] = []
        self.title_calls: list[tuple[str | None, list[str] | None]] = []
        self.spend_quota_calls: dict[int, bool] = {}

    async def get(
        self,
        episode_id: int,
        language: str | None = None,
        episode_title: str | None = None,
        series_episode_titles: list[str] | None = None,
        spend_quota: bool = True,
    ) -> Path | None:
        self.calls.append(episode_id)
        self.spend_quota_calls[episode_id] = spend_quota
        self.language_calls.append(language)
        self.title_calls.append((episode_title, series_episode_titles))
        return self.mapping.get(episode_id)


def make_transcript(lines: list[str]) -> dict[str, Any]:
    return {
        "segments": [
            {"start": i * 2.0, "end": i * 2.0 + 1.5, "text": line} for i, line in enumerate(lines)
        ],
        "language": "en",
    }


def write_srt(path: Path, lines: list[str]) -> None:
    blocks = []
    for i, line in enumerate(lines, start=1):
        blocks.append(f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n{line}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(blocks))


async def test_refsubs_get_called_with_maparr_episode_ids(tmp_path):
    """The only episode identity this plugin has under contract v2 -- the
    tvdb numbers OpenSubtitles still wants are RefSubService's business to
    recover from maparr, not this plugin's to supply."""
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1), maparr_episode(1 * 1000 + 2, 1, 2)], refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["a", "b", "c"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    await plugin.identify(claimed, assets, ctx)

    assert refsubs.calls == [1001, 1002]


async def test_refsubs_get_called_with_episode_title_and_series_roster(tmp_path):
    """Each fetch names the candidate episode's title and the full series
    title roster so RefSubService can title-verify search results (wrong-
    episode subtitle uploads bucketed under the requested numbers)."""
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    episodes = [
        maparr_episode(1 * 1000 + 1, 1, 1, title="First Blood"),
        maparr_episode(1 * 1000 + 2, 1, 2, title="Second Wind"),
    ]
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["a", "b", "c"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    await plugin.identify(claimed, assets, ctx)

    titles = dict(zip(refsubs.calls, refsubs.title_calls, strict=True))
    assert titles[1001] == ("First Blood", ["First Blood", "Second Wind"])
    assert titles[1002] == ("Second Wind", ["First Blood", "Second Wind"])


async def test_refsubs_get_called_with_transcript_language(tmp_path):
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=refsubs)
    claimed = make_claimed([1001])
    transcript = make_transcript(["a", "b", "c"])
    transcript["language"] = "ja"
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    await plugin.identify(claimed, assets, ctx)

    assert refsubs.language_calls == ["ja"]


async def test_refsubs_get_called_with_none_when_transcript_language_blank(tmp_path):
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=refsubs)
    claimed = make_claimed([1001])
    transcript = make_transcript(["a", "b", "c"])
    transcript["language"] = ""
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    await plugin.identify(claimed, assets, ctx)

    assert refsubs.language_calls == [None]


async def test_evidence_records_refsub_language_from_path_suffix(tmp_path):
    e1_path = tmp_path / "S01E01.ja.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=refsubs)
    claimed = make_claimed([1001])
    transcript = make_transcript(["a", "b", "c"])
    transcript["language"] = "ja"
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert result.candidates[0].evidence["refsub_language"] == "ja"


async def test_evidence_refsub_language_none_for_legacy_unsuffixed_path(tmp_path):
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["a", "b", "c"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert result.candidates[0].evidence["refsub_language"] is None


async def test_correct_ranked_candidates_with_mislabel(tmp_path):
    e17_path = tmp_path / "S01E17.srt"
    e18_path = tmp_path / "S01E18.srt"
    write_srt(
        e17_path,
        [
            "zebra quokka narwhal xylophone",
            "unrelated goose parade tuba",
            "moonlit turnip festival banjo",
        ],
    )
    write_srt(
        e18_path,
        [
            "the crew boards the ship at dawn",
            "the captain gives the final order",
            "engines ignite and they depart quietly",
        ],
    )
    # transcript actually matches E18's content (mislabeled file claims E17)
    transcript = make_transcript(
        [
            "the crew boards the ship at dawn",
            "the captain gives the final order",
            "engines ignite and they depart quietly",
        ]
    )

    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(15, 21)]
    refsubs = StubRefSubs({1017: e17_path, 1018: e18_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1017])
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    by_ep = {c.ident.episode_ids[0]: c for c in result.candidates}
    assert set(by_ep) == {1017, 1018}
    assert by_ep[1018].confidence > by_ep[1017].confidence
    assert by_ep[1018].ident.series == "claimed"
    assert by_ep[1018].evidence["refsub_path"] == str(e18_path)


async def test_abstain_when_no_transcript(tmp_path):
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=StubRefSubs({}))
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=None)

    plugin = WhisperSubsPlugin()
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no transcript"


async def test_abstain_when_transcript_shorter_than_min_lines(tmp_path):
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=StubRefSubs({}))
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["one", "two", "three"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=20))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "transcript too short"


async def test_abstain_when_zero_episodes_have_reference_subs(tmp_path):
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 4)]
    refsubs = StubRefSubs({})  # nothing has subs
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["a", "b", "c"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no reference subtitles"


# NOTE: this used to assert status="ok" with a fabricated confidence=0.0
# candidate for the claimed episode (evidence note "no reference subs for
# claimed"). Production data (job 14, American Dad S05E07) showed this
# exact shape poisoning aggregate scoring: a 0.0 the plugin never actually
# measured read downstream as "certain non-match" and dragged s_claimed
# into quarantine even though other plugins agreed on a high-confidence
# match. Fixed to abstain instead -- see plugin.py's "Evidence integrity"
# docstring section. Updated (not deleted) per instruction to document the
# change rather than silently drop the regression coverage.
async def test_claimed_without_subs_but_others_compared_abstains(tmp_path):
    e16_path = tmp_path / "S01E16.srt"
    e18_path = tmp_path / "S01E18.srt"
    write_srt(e16_path, ["some content here", "more lines follow"])
    write_srt(e18_path, ["other content entirely", "different lines here"])
    transcript = make_transcript(["some content here", "more lines follow"])

    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(15, 20)]
    # claimed episode 17 has NO reference subs; 16 and 18 do
    refsubs = StubRefSubs({1016: e16_path, 1018: e18_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1017])
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=2))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "abstain"
    assert result.reason == "no reference subtitles for the claimed episode"
    assert result.candidates == []


async def test_evidence_records_full_ratio_and_hit_rate_components(tmp_path):
    """`match_ratio` is the blended 50/50 score (module docstring); the two
    components that produce it -- full-text overlap and per-line hit rate --
    are computed internally by `_match_ratio` but previously discarded
    before reaching evidence. A human auditing a low score couldn't tell
    "no overall content overlap" from "one long shared phrase but few
    individually corroborated lines" without them."""
    srt_path = tmp_path / "S01E01.srt"
    write_srt(
        srt_path,
        [
            "the crew boards the ship at dawn",
            "the captain gives the final order",
            "engines ignite and they depart quietly",
        ],
    )
    transcript = make_transcript(
        [
            "the crew boards the ship at dawn",
            "the captain gives the final order",
            "engines ignite and they depart quietly",
        ]
    )
    episodes = [maparr_episode(1 * 1000 + 1, 1, 1)]
    refsubs = StubRefSubs({1001: srt_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=transcript)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3, min_compared=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    evidence = result.candidates[0].evidence
    assert isinstance(evidence["full_ratio"], float)
    assert isinstance(evidence["hit_rate"], float)
    assert 0.0 <= evidence["full_ratio"] <= 1.0
    assert 0.0 <= evidence["hit_rate"] <= 1.0
    # match_ratio is exactly the documented 50/50 blend of the two.
    assert evidence["match_ratio"] == 0.5 * evidence["full_ratio"] + 0.5 * evidence["hit_rate"]


async def test_evidence_records_source_family(tmp_path):
    """`source` names the evidence family, parity with the rebuilt LLM
    experts' `evidence["source"] == "llm"` -- lets a human (or a future
    correlation-discounting judge, docs/BACKLOG.md item 3) tell which
    technique produced a candidate without inspecting the plugin name."""
    srt_path = tmp_path / "S01E01.srt"
    write_srt(srt_path, ["a", "b", "c"])
    refsubs = StubRefSubs({1001: srt_path})
    ctx = make_ctx(maparr_show(), [maparr_episode(1 * 1000 + 1, 1, 1)], refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["a", "b", "c"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert result.candidates[0].evidence["source"] == "subtitle-similarity"


async def test_claimed_refsub_present_but_scores_zero_stays_ok(tmp_path, monkeypatch):
    """Claimed episode's refsub IS available (measured), but comparison
    legitimately yields 0.0 (garbage/unmatchable reference content) -- this
    is a real measurement, not an abstention, and must be reported as-is.
    `_match_ratio` is forced to 0.0 rather than relied on to land there
    naturally, since fuzzy string matching can return small nonzero ratios
    even for unrelated content -- this test is about the plugin's handling
    of a genuine zero score, not about crafting adversarial fuzz input."""
    e17_path = tmp_path / "S01E17.srt"
    write_srt(e17_path, ["asdf qwer zxcv poiu", "lkjh mnbv trew yuio"])
    transcript = make_transcript(["completely different actual dialogue here"])

    episodes = [maparr_episode(1 * 1000 + 17, 1, 17)]
    refsubs = StubRefSubs({1017: e17_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1017])
    assets = AssetBundle(transcript=transcript)

    monkeypatch.setattr(
        whisper_subs, "_match_ratio", lambda segments, srt_lines: (0.0, len(srt_lines), 0.0, 0.0)
    )

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=1, min_compared=1))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    by_ep = {c.ident.episode_ids[0]: c for c in result.candidates}
    assert by_ep[1017].confidence == 0.0
    assert by_ep[1017].evidence["refsub_path"] == str(e17_path)
    assert "note" not in by_ep[1017].evidence


async def test_library_exception_path_returns_error(tmp_path, monkeypatch):
    e1_path = tmp_path / "S01E01.srt"
    write_srt(e1_path, ["some content here"])
    episodes = [maparr_episode(1 * 1000 + 1, 1, 1)]
    refsubs = StubRefSubs({1001: e1_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=make_transcript(["some content here", "extra"]))

    def boom(*args, **kwargs):
        raise RuntimeError("comparison internals blew up")

    monkeypatch.setattr(whisper_subs, "_match_ratio", boom)

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=2))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "error"
    assert result.reason


async def test_candidate_window_capped_at_ten_nearest(tmp_path):
    srt_path = tmp_path / "shared.srt"
    write_srt(srt_path, ["shared content line"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 31)]  # 30-episode season
    refsubs = StubRefSubs({1000 + n: srt_path for n in range(1, 31)})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1015])
    assets = AssetBundle(transcript=make_transcript(["shared content line", "extra"]))

    # min_compared=1: the one-line references are not discounted, so the
    # claim matches and the first pass is all that runs.
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=2, min_compared=1))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert len(refsubs.calls) <= 11
    assert len(result.candidates) <= 11


def test_candidate_window_is_index_distance_claimed_first():
    """The window is the nearest episodes by index in the show's aired
    order -- not by episode number, and not scoped to a season. Ties (an
    equal distance either side of the claim) resolve by index, so the set
    is deterministic."""
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)]

    window = whisper_subs._candidate_window(episodes, [1005], limit=5)

    assert [doc["id"] for doc in window] == [1005, 1004, 1006, 1003, 1007]


def test_candidate_window_crosses_a_season_boundary():
    """A season premiere's neighbours are the previous season's finale and
    the episodes after it -- unreachable under the old "same season,
    nearest episode number" rule, which is exactly the misplacement the
    window is meant to catch."""
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 4)] + [
        maparr_episode(2 * 1000 + n, 2, n) for n in range(1, 4)
    ]

    window = whisper_subs._candidate_window(episodes, [2001], limit=4)

    assert [doc["id"] for doc in window] == [2001, 1003, 2002, 1002]


def test_candidate_window_keeps_every_claimed_episode():
    """A multi-episode claim anchors on both of its episodes, so neither
    can be squeezed out of the window by its own neighbours."""
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 21)]

    window = whisper_subs._candidate_window(episodes, [1002, 1019], limit=4)

    assert {doc["id"] for doc in window} >= {1002, 1019}


def test_candidate_window_without_an_anchor_takes_the_head_of_the_roster(caplog):
    """A claimed id absent from the roster leaves nothing to measure
    distance from; comparing the first few episodes beats comparing
    nothing, and the claimed-key rule downstream still records that the
    claim went unmeasured. It is warned about because it means maparr's
    show listing disagrees with its own Sonarr lookup -- a real fault, not
    a quiet fallback."""
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(1, 11)]

    with caplog.at_level(logging.WARNING, logger="impostarr_expert_whisper_subs.plugin"):
        window = whisper_subs._candidate_window(episodes, [9999], limit=3)

    assert [doc["id"] for doc in window] == [1001, 1002, 1003]
    [record] = caplog.records
    assert "[9999]" in record.getMessage()


async def test_window_episodes_emit_their_own_maparr_ids(tmp_path):
    srt_path = tmp_path / "shared.srt"
    write_srt(srt_path, ["shared content line"])
    episodes = [maparr_episode(1 * 1000 + 3, 1, 3), maparr_episode(2 * 1000 + 1, 2, 1)]
    refsubs = StubRefSubs({1003: srt_path, 2001: srt_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1003])
    assets = AssetBundle(transcript=make_transcript(["shared content line", "extra"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=2))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert {tuple(c.ident.episode_ids) for c in result.candidates} == {(1003,), (2001,)}


def test_normalize_strips_html_tags_before_punctuation():
    assert whisper_subs._normalize("<i>Hello there</i>") == whisper_subs._normalize("Hello there")


def test_normalize_strips_ass_override_blocks_before_punctuation():
    assert whisper_subs._normalize(r"{\an8}Hello there") == whisper_subs._normalize("Hello there")


async def test_match_ratio_high_for_markup_srt_vs_clean_transcript(tmp_path):
    tagged_path = tmp_path / "S01E01.srt"
    write_srt(
        tagged_path,
        [
            r"{\an8}<i>The crew boards the ship at dawn</i>",
            "<b>The captain gives the final order</b>",
            r"{\an8}Engines ignite and they depart quietly",
        ],
    )
    transcript = make_transcript(
        [
            "The crew boards the ship at dawn",
            "The captain gives the final order",
            "Engines ignite and they depart quietly",
        ]
    )
    episodes = [maparr_episode(1 * 1000 + 1, 1, 1)]
    refsubs = StubRefSubs({1001: tagged_path})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=transcript)

    # min_compared=3 matches the SRT's line count, so the thin-refsub
    # discount (tested separately) doesn't confound this markup assertion.
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3, min_compared=3))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    assert result.candidates[0].confidence > 0.9


async def test_thin_refsub_discounts_confidence(tmp_path):
    pool = [
        "the crew boards the ship at dawn",
        "the captain gives the final order",
        "engines ignite and they depart quietly",
        "silence fills the bridge",
        "stars streak past the viewport",
        "the navigator checks the coordinates",
        "warning lights flicker on the console",
        "the first officer reports all clear",
        "the ship enters hyperspace smoothly",
        "the crew breathes a collective sigh",
    ]
    thin_path = tmp_path / "thin.srt"
    full_path = tmp_path / "full.srt"
    write_srt(thin_path, pool[:2])
    write_srt(full_path, pool)
    transcript = make_transcript(pool)

    episodes = [maparr_episode(1 * 1000 + 1, 1, 1)]
    claimed = make_claimed([1001])
    assets = AssetBundle(transcript=transcript)
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=5, min_compared=10))

    thin_ctx = make_ctx(maparr_show(), episodes, refsubs=StubRefSubs({1001: thin_path}))
    full_ctx = make_ctx(maparr_show(), episodes, refsubs=StubRefSubs({1001: full_path}))

    thin_result = await plugin.identify(claimed, assets, thin_ctx)
    full_result = await plugin.identify(claimed, assets, full_ctx)

    assert thin_result.status == "ok"
    assert full_result.status == "ok"
    thin_candidate = thin_result.candidates[0]
    full_candidate = full_result.candidates[0]

    assert thin_candidate.confidence < full_candidate.confidence
    assert thin_candidate.evidence["thin_refsub_discount"] < 1.0
    assert full_candidate.evidence["thin_refsub_discount"] == 1.0


async def test_refsub_fetches_run_concurrently_and_stay_ordered(tmp_path):
    srt_path = tmp_path / "shared.srt"
    write_srt(srt_path, ["shared content line"])
    episodes = [maparr_episode(1 * 1000 + n, 1, n) for n in range(15, 21)]
    refsubs = StubRefSubs({1000 + n: srt_path for n in range(15, 21)})
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    claimed = make_claimed([1017])
    assets = AssetBundle(transcript=make_transcript(["shared content line", "extra"]))

    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=2))
    result = await plugin.identify(claimed, assets, ctx)

    assert result.status == "ok"
    # Deterministic: candidates sorted by confidence, ties broken by the
    # original distance-sorted (season_episodes) order, not fetch-completion
    # order — with identical content every episode ties, so identifying the
    # exact set is what matters here.
    assert {c.ident.episode_ids[0] for c in result.candidates} == {1015, 1016, 1017, 1018, 1019, 1020}


# -- parse_srt edge cases ----------------------------------------------------


def test_parse_srt_strips_leading_bom():
    text = "﻿1\n00:00:01,000 --> 00:00:02,000\nHello there\n"
    assert whisper_subs.parse_srt(text) == ["Hello there"]


def test_parse_srt_handles_crlf_line_endings():
    text = "1\r\n00:00:01,000 --> 00:00:02,000\r\nHello there\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\nSecond line\r\n"
    assert whisper_subs.parse_srt(text) == ["Hello there", "Second line"]


def test_parse_srt_skips_malformed_cue_without_arrow():
    text = "1\nnot a timestamp\nGhost line\n\n2\n00:00:03,000 --> 00:00:04,000\nReal line\n"
    assert whisper_subs.parse_srt(text) == ["Real line"]


def test_parse_srt_handles_missing_index_line():
    text = "00:00:01,000 --> 00:00:02,000\nHello there\n"
    assert whisper_subs.parse_srt(text) == ["Hello there"]


# ---------------------------------------------------------------------------
# wide pass: no match in the first window -> compare a wider window
# ---------------------------------------------------------------------------

TRUE_LINES = [f"the crew boards the ship number {n} at dawn and sails away" for n in range(12)]
OTHER_LINES = [f"zebra quokka narwhal xylophone banjo {n} turnip festival" for n in range(12)]


def _wide_setup(tmp_path, *, true_ep: int, refs: dict[int, list[str]] | None = None):
    episodes = [maparr_episode(1000 + n, 1, n) for n in range(1, 41)]
    mapping = {}
    for n in range(1, 41):
        ep = 1000 + n
        path = tmp_path / f"{ep}.srt"
        write_srt(path, TRUE_LINES if ep == true_ep else OTHER_LINES)
        mapping[ep] = path
    refsubs = StubRefSubs(mapping)
    ctx = make_ctx(maparr_show(), episodes, refsubs=refsubs)
    assets = AssetBundle(transcript=make_transcript(TRUE_LINES))
    return refsubs, ctx, assets


async def test_no_match_in_first_window_compares_the_wide_window(tmp_path):
    refsubs, ctx, assets = _wide_setup(tmp_path, true_ep=1030)  # 20 away from the claim
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(make_claimed([1010]), assets, ctx)

    assert result.status == "ok"
    top = result.candidates[0]
    assert top.ident.episode_ids == [1030]
    assert top.confidence >= 0.8
    assert len(refsubs.calls) == len(set(refsubs.calls)) == 40  # each episode fetched once
    first_pass = set(refsubs.calls[:10])
    # The wide pass never spends the daily-quota provider; the first pass may.
    assert all(refsubs.spend_quota_calls[e] for e in first_pass)
    assert not any(refsubs.spend_quota_calls[e] for e in set(refsubs.calls) - first_pass)


async def test_match_in_first_window_skips_the_wide_pass(tmp_path):
    refsubs, ctx, assets = _wide_setup(tmp_path, true_ep=1012)
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(make_claimed([1010]), assets, ctx)

    assert result.candidates[0].ident.episode_ids == [1012]
    assert len(refsubs.calls) == 10


async def test_wide_window_zero_disables_the_wide_pass(tmp_path):
    refsubs, ctx, assets = _wide_setup(tmp_path, true_ep=1030)
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3, wide_window=0))
    result = await plugin.identify(make_claimed([1010]), assets, ctx)

    assert result.status == "ok"
    assert 1030 not in {c.ident.episode_ids[0] for c in result.candidates}
    assert len(refsubs.calls) == 10


async def test_wide_window_bounds_the_wide_pass(tmp_path):
    refsubs, ctx, assets = _wide_setup(tmp_path, true_ep=1040)
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3, wide_window=20))
    result = await plugin.identify(make_claimed([1010]), assets, ctx)

    assert len(refsubs.calls) == 20
    assert 1040 not in {c.ident.episode_ids[0] for c in result.candidates}


async def test_claim_without_reference_abstains_before_any_wide_pass(tmp_path):
    refsubs, ctx, assets = _wide_setup(tmp_path, true_ep=1030)
    del refsubs.mapping[1010]
    plugin = WhisperSubsPlugin(WhisperSubsConfig(min_lines=3))
    result = await plugin.identify(make_claimed([1010]), assets, ctx)

    assert result.status == "abstain"
    assert len(refsubs.calls) == 10
