"""Tests for `impostarr.evaluate.claims`: resolving a local file to what
Sonarr believes it is.

Uses a plain fake `SonarrClient` (mirroring `tests/plugins/test_whisper_subs.
py`'s `StubRefSubs` style) rather than respx: `resolve_file` only calls
three read methods (`all_series`, `episode_files`, `episodes`), each
trivial to fake with canned lists and call-count tracking -- no HTTP
plumbing needed to exercise the matching/caching logic under test.
"""

from __future__ import annotations

import pytest

from impostarr.config import PathMapping, SonarrInstance
from impostarr.evaluate.claims import ClaimCache, ClaimError, resolve_file
from impostarr.sonarr.types import Episode, EpisodeFile, Series


class FakeSonarrClient:
    """Canned `all_series`/`episode_files`/`episodes` responses, with call
    logs so cache-behavior tests can assert a read happens at most once."""

    def __init__(
        self,
        series: list[Series],
        episode_files: dict[int, list[EpisodeFile]],
        episodes: dict[int, list[Episode]],
    ) -> None:
        self._series = series
        self._episode_files = episode_files
        self._episodes = episodes
        self.all_series_calls = 0
        self.episode_files_calls: list[int] = []
        self.episodes_calls: list[int] = []

    async def all_series(self) -> list[Series]:
        self.all_series_calls += 1
        return self._series

    async def episode_files(self, series_id: int) -> list[EpisodeFile]:
        self.episode_files_calls.append(series_id)
        return self._episode_files.get(series_id, [])

    async def episodes(self, series_id: int) -> list[Episode]:
        self.episodes_calls.append(series_id)
        return self._episodes.get(series_id, [])


def make_instance_cfg(tmp_path, **overrides) -> SonarrInstance:
    defaults: dict = {
        "name": "main",
        "url": "http://sonarr.test:8989",
        "api_key": "test-api-key",
        "path_mappings": [PathMapping(sonarr="/tv", local=str(tmp_path / "tv"))],
        "staging_dir": str(tmp_path / "staging"),
        "watch_dirs": [],
    }
    defaults.update(overrides)
    return SonarrInstance(**defaults)


def make_series(id_: int, path: str | None, **overrides) -> Series:
    base = {
        "id": id_,
        "title": "Show",
        "tvdbId": 123456,
        "imdbId": None,
        "tmdbId": None,
        "titleSlug": "show",
        "path": path,
    }
    base.update(overrides)
    return Series.model_validate(base)


def make_episode_file(id_: int, series_id: int, path: str, **overrides) -> EpisodeFile:
    base = {"id": id_, "seriesId": series_id, "path": path, "size": 100}
    base.update(overrides)
    return EpisodeFile.model_validate(base)


def make_episode(id_: int, episode_file_id: int, **overrides) -> Episode:
    base = {
        "id": id_,
        "seasonNumber": 1,
        "episodeNumber": 1,
        "episodeFileId": episode_file_id,
        "hasFile": True,
    }
    base.update(overrides)
    return Episode.model_validate(base)


async def test_resolve_file_happy_path(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    sonarr_path = "/tv/Show/S01E01.mkv"

    series = make_series(42, "/tv/Show")
    ep_file = make_episode_file(9001, 42, sonarr_path)
    episode = make_episode(555, 9001)
    client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})

    result = await resolve_file(client, cfg, local_path)

    assert result.series_id == 42
    assert result.episode_file.id == 9001
    assert result.episode_ids == frozenset({555})


async def test_resolve_file_applies_longest_local_prefix_mapping(tmp_path):
    # Mirrors tests/test_discovery.py's
    # test_poll_once_path_mapping_picks_longest_prefix, reversed direction.
    cfg = make_instance_cfg(
        tmp_path,
        path_mappings=[
            PathMapping(sonarr="/tv", local=str(tmp_path / "tv1")),
            PathMapping(sonarr="/tv/Show", local=str(tmp_path / "tv2" / "ShowSpecial")),
        ],
    )
    local_path = tmp_path / "tv2" / "ShowSpecial" / "Season 01" / "ep.mkv"
    sonarr_path = "/tv/Show/Season 01/ep.mkv"

    series = make_series(42, "/tv/Show")
    ep_file = make_episode_file(9001, 42, sonarr_path)
    episode = make_episode(555, 9001)
    client = FakeSonarrClient([series], {42: [ep_file]}, {42: [episode]})

    result = await resolve_file(client, cfg, local_path)

    assert result.episode_file.path == sonarr_path


async def test_resolve_file_unmapped_local_path_raises_path_mapping_stage(tmp_path):
    cfg = make_instance_cfg(tmp_path, path_mappings=[])
    client = FakeSonarrClient([], {}, {})

    with pytest.raises(ClaimError, match="path mapping"):
        await resolve_file(client, cfg, tmp_path / "tv" / "Show" / "ep.mkv")


async def test_resolve_file_unknown_file_raises_episodefile_stage(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "missing.mkv"

    series = make_series(42, "/tv/Show")
    # An episode file exists under the series, but its path doesn't match.
    ep_file = make_episode_file(9001, 42, "/tv/Show/other.mkv")
    client = FakeSonarrClient([series], {42: [ep_file]}, {42: []})

    with pytest.raises(ClaimError, match="episodefile"):
        await resolve_file(client, cfg, local_path)


async def test_resolve_file_multiple_episodefile_matches_raises_episodefile_stage(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "ep.mkv"
    sonarr_path = "/tv/Show/ep.mkv"

    series = make_series(42, "/tv/Show")
    ep_file_a = make_episode_file(9001, 42, sonarr_path)
    ep_file_b = make_episode_file(9002, 42, sonarr_path)
    client = FakeSonarrClient([series], {42: [ep_file_a, ep_file_b]}, {42: []})

    with pytest.raises(ClaimError, match="episodefile"):
        await resolve_file(client, cfg, local_path)


async def test_resolve_file_no_series_match_raises_series_stage(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "ep.mkv"

    series = make_series(1, "/tv/OtherShow")
    client = FakeSonarrClient([series], {}, {})

    with pytest.raises(ClaimError, match="series"):
        await resolve_file(client, cfg, local_path)


async def test_resolve_file_ambiguous_series_prefix_raises_series_stage(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "ep.mkv"

    series_a = make_series(1, "/tv/Show")
    series_b = make_series(2, "/tv/Show")
    client = FakeSonarrClient([series_a, series_b], {}, {})

    with pytest.raises(ClaimError, match="series"):
        await resolve_file(client, cfg, local_path)


async def test_resolve_file_series_without_path_is_skipped(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    local_path = tmp_path / "tv" / "Show" / "S01E01.mkv"
    sonarr_path = "/tv/Show/S01E01.mkv"

    unpathed = make_series(1, None)
    series = make_series(42, "/tv/Show")
    ep_file = make_episode_file(9001, 42, sonarr_path)
    episode = make_episode(555, 9001)
    client = FakeSonarrClient([unpathed, series], {42: [ep_file]}, {42: [episode]})

    result = await resolve_file(client, cfg, local_path)

    assert result.series_id == 42


async def test_claim_cache_reuses_reads_across_calls_in_same_series(tmp_path):
    cfg = make_instance_cfg(tmp_path)
    sonarr_path_a = "/tv/Show/ep1.mkv"
    sonarr_path_b = "/tv/Show/ep2.mkv"

    series = make_series(42, "/tv/Show")
    ep_file_a = make_episode_file(9001, 42, sonarr_path_a)
    ep_file_b = make_episode_file(9002, 42, sonarr_path_b)
    episode_a = make_episode(555, 9001)
    episode_b = make_episode(556, 9002, episodeNumber=2)
    client = FakeSonarrClient(
        [series], {42: [ep_file_a, ep_file_b]}, {42: [episode_a, episode_b]}
    )

    cache = ClaimCache()
    result_a = await resolve_file(client, cfg, tmp_path / "tv" / "Show" / "ep1.mkv", cache=cache)
    result_b = await resolve_file(client, cfg, tmp_path / "tv" / "Show" / "ep2.mkv", cache=cache)

    assert result_a.episode_ids == frozenset({555})
    assert result_b.episode_ids == frozenset({556})
    assert client.all_series_calls == 1
    assert client.episode_files_calls == [42]
    assert client.episodes_calls == [42]
