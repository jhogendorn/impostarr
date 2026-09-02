"""Claim resolution: what Sonarr believes a local file is.

This is production truth, never a guess -- the evaluator asks Sonarr the
same question production `discovery.py` would (series scan + episodefile
path match), rather than parsing the filename. `resolve_file` translates a
local filesystem path to the Sonarr-side path -- the inverse of
`discovery.Discoverer._map_local_path`'s sonarr->local translation, sharing
its `longest_prefix_map` helper -- then finds the one `Series` whose `path`
prefixes it, the one `EpisodeFile` under that series whose path matches
exactly, and finally the episode ids linked to that file via
`Episode.episode_file_id` (the same linkage `discovery.py`'s
`_episode_ids_by_file` uses). Zero or multiple matches at the series or
episodefile stage raise `ClaimError` naming the stage -- an ambiguous or
unknown claim is a hard error, never a guess. A series with no `path` set
cannot prefix-match anything and is silently skipped, not an error.

`ClaimCache` memoizes `all_series()`/`episode_files()`/`episodes()` across
`resolve_file` calls within one evaluator run: Sonarr's roster is read-only
for the life of a run, so re-fetching it once per answers-file row would be
pure waste. Pass one explicitly across a batch; omitted, a fresh
(uncached) one is used per call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..config import SonarrInstance
from ..discovery import longest_prefix_map
from ..sonarr import SonarrClient
from ..sonarr.types import Episode, EpisodeFile, Series


class ClaimError(Exception):
    """Raised when `resolve_file` can't resolve a local path to exactly
    one Sonarr claim. The message names the failing stage: "path mapping"
    (no configured mapping covers the local path), "series" (zero or
    multiple series whose `path` prefixes the translated Sonarr path), or
    "episodefile" (zero or multiple episode files under that series with
    an exact path match)."""


@dataclass(frozen=True)
class ResolvedFile:
    """What Sonarr says a local file is: the matched `EpisodeFile`, the
    series it belongs to, and the linked episode ids -- production truth
    for one file, as resolved by `resolve_file`."""

    episode_file: EpisodeFile
    series_id: int
    episode_ids: frozenset[int]


@dataclass
class ClaimCache:
    """Plain per-run cache for `resolve_file`'s Sonarr roster reads. One
    process, read-only data -- no invalidation."""

    _series: list[Series] | None = None
    _episode_files: dict[int, list[EpisodeFile]] = field(default_factory=dict)
    _episodes: dict[int, list[Episode]] = field(default_factory=dict)

    async def all_series(self, client: SonarrClient) -> list[Series]:
        if self._series is None:
            self._series = await client.all_series()
        return self._series

    async def episode_files(self, client: SonarrClient, series_id: int) -> list[EpisodeFile]:
        if series_id not in self._episode_files:
            self._episode_files[series_id] = await client.episode_files(series_id)
        return self._episode_files[series_id]

    async def episodes(self, client: SonarrClient, series_id: int) -> list[Episode]:
        if series_id not in self._episodes:
            self._episodes[series_id] = await client.episodes(series_id)
        return self._episodes[series_id]


def _find_series(all_series: list[Series], sonarr_path: PurePosixPath) -> Series:
    """Longest `series.path` prefix match over `all_series`; raises
    `ClaimError` for zero matches or a tie for longest."""
    candidates: list[tuple[Series, PurePosixPath]] = []
    for series in all_series:
        if series.path is None:
            continue
        prefix = PurePosixPath(series.path)
        if sonarr_path == prefix or sonarr_path.is_relative_to(prefix):
            candidates.append((series, prefix))
    if not candidates:
        raise ClaimError(f"series: no series path prefixes {sonarr_path}")

    longest_len = max(len(prefix.parts) for _, prefix in candidates)
    longest = [series for series, prefix in candidates if len(prefix.parts) == longest_len]
    if len(longest) > 1:
        ids = [series.id for series in longest]
        raise ClaimError(f"series: ambiguous match for {sonarr_path} -- series {ids} tie")
    return longest[0]


def _find_episode_file(files: list[EpisodeFile], sonarr_path: PurePosixPath) -> EpisodeFile:
    """Exact-path match over one series' episode files; raises `ClaimError`
    for zero or multiple matches."""
    matches = [f for f in files if PurePosixPath(f.path) == sonarr_path]
    if not matches:
        raise ClaimError(f"episodefile: no episode file matches {sonarr_path}")
    if len(matches) > 1:
        ids = [f.id for f in matches]
        raise ClaimError(f"episodefile: ambiguous match for {sonarr_path} -- files {ids}")
    return matches[0]


async def resolve_file(
    client: SonarrClient,
    instance_cfg: SonarrInstance,
    local_path: Path,
    cache: ClaimCache | None = None,
) -> ResolvedFile:
    """Resolve `local_path` to what `instance_cfg`'s Sonarr believes it
    is. See the module docstring for the stage-by-stage contract."""
    if cache is None:
        cache = ClaimCache()

    mappings = [(Path(m.local), PurePosixPath(m.sonarr)) for m in instance_cfg.path_mappings]
    sonarr_path = longest_prefix_map(local_path, mappings)
    if sonarr_path is None:
        raise ClaimError(f"path mapping: no mapping covers local path {local_path}")

    all_series = await cache.all_series(client)
    series = _find_series(all_series, sonarr_path)

    episode_files = await cache.episode_files(client, series.id)
    episode_file = _find_episode_file(episode_files, sonarr_path)

    episodes = await cache.episodes(client, series.id)
    episode_ids = frozenset(
        ep.id for ep in episodes if ep.has_file and ep.episode_file_id == episode_file.id
    )

    return ResolvedFile(episode_file=episode_file, series_id=series.id, episode_ids=episode_ids)
