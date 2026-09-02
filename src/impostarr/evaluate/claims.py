"""Claim resolution: what Sonarr believes a local file is.

This is production truth, never a guess -- the evaluator asks Sonarr the
same question production `discovery.py` would (series scan + episodefile
path match), rather than parsing the filename. `resolve_file` walks four
stages, each of which raises `ClaimError` naming itself on an unresolvable
or ambiguous result:

- "path mapping": translate the local path to its Sonarr-side path, the
  inverse of `discovery.Discoverer._map_local_path`'s sonarr->local
  direction (reusing its `longest_prefix_map` helper for the actual
  translation). Unlike that direction -- read-only and fine to silently
  keep the first-declared mapping on a tie -- a tied longest local-prefix
  match here is ambiguous *configuration*, not a routine default, and is
  a hard error.
- "series": the one `Series` (from `client.all_series()`) whose `path` is
  the longest prefix of the translated path. A series with no `path` set
  cannot prefix-match anything and is silently skipped, not an error.
- "episodefile": the one `EpisodeFile` under that series
  (`client.episode_files(series_id)`) whose path matches exactly.
- "episodes": the episode ids linked to that file via
  `Episode.episode_file_id`/`has_file` (the same linkage `discovery.py`'s
  `_episode_ids_by_file` uses) -- an empty join means Sonarr has the file
  but no episode claims it, exactly as unresolvable as the earlier stages.

`ClaimCache` memoizes one `SonarrClient`'s `all_series()`/`episode_files()`/
`episodes()` reads across `resolve_file` calls within one evaluator run:
Sonarr's roster is read-only for the life of a run, so re-fetching it once
per answers-file row would be pure waste. `resolve_file` takes a `cache`
as its only Sonarr handle -- there is no separate `client` parameter,
since the cache already carries the client it wraps (a bare `client`
parameter alongside `cache` would go unused whenever a cache is passed,
which is every real call site). A one-off caller with no batch to
amortize across just wraps its client in a throwaway `ClaimCache(client)`.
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
    one Sonarr claim. The message names the failing stage -- "path
    mapping", "series", "episodefile", or "episodes" -- see the module
    docstring for what each one matches and why a zero, multiple, or tied
    match there is an error."""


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
    """Plain per-run cache for one `SonarrClient`'s roster reads. One
    process, read-only data -- no invalidation. Returned lists/dicts are
    the cached objects themselves, not copies; callers must not mutate
    them.
    """

    client: SonarrClient
    _series: list[Series] | None = field(default=None, init=False, repr=False)
    _episode_files: dict[int, list[EpisodeFile]] = field(
        default_factory=dict, init=False, repr=False
    )
    _episodes: dict[int, list[Episode]] = field(default_factory=dict, init=False, repr=False)

    async def all_series(self) -> list[Series]:
        if self._series is None:
            self._series = await self.client.all_series()
        return self._series

    async def episode_files(self, series_id: int) -> list[EpisodeFile]:
        if series_id not in self._episode_files:
            self._episode_files[series_id] = await self.client.episode_files(series_id)
        return self._episode_files[series_id]

    async def episodes(self, series_id: int) -> list[Episode]:
        if series_id not in self._episodes:
            self._episodes[series_id] = await self.client.episodes(series_id)
        return self._episodes[series_id]


def _translate_local_path(instance_cfg: SonarrInstance, local_path: Path) -> PurePosixPath:
    """'path mapping' stage: longest local-prefix match over
    `instance_cfg.path_mappings`, translating `local_path` to its
    Sonarr-side path. Raises `ClaimError` for zero matches, or a tie for
    longest -- `longest_prefix_map` itself doesn't disambiguate ties
    (silently keeps the first-declared mapping, which is fine for
    discovery's read-only sonarr->local direction), so this checks for one
    itself before calling it, mirroring `_find_series`'s tie check."""
    mappings = [(Path(m.local), PurePosixPath(m.sonarr)) for m in instance_cfg.path_mappings]
    local_roots = [frm for frm, _ in mappings]

    matches = [root for root in local_roots if local_path.is_relative_to(root)]
    if matches:
        longest_len = max(len(root.parts) for root in matches)
        tied = [root for root in matches if len(root.parts) == longest_len]
        if len(tied) > 1:
            raise ClaimError(
                f"path mapping: ambiguous match for {local_path} -- local roots "
                f"{[str(root) for root in tied]} tie"
            )

    translated = longest_prefix_map(local_path, mappings)
    if translated is None:
        raise ClaimError(
            f"path mapping: no mapping covers local path {local_path} "
            f"(configured local roots: {[str(root) for root in local_roots]})"
        )
    return PurePosixPath(translated)


def _find_series(all_series: list[Series], sonarr_path: PurePosixPath) -> Series:
    """'series' stage: longest `series.path` prefix match over
    `all_series`; raises `ClaimError` for zero matches or a tie for
    longest."""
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
    """'episodefile' stage: exact-path match over one series' episode
    files; raises `ClaimError` for zero or multiple matches."""
    matches = [f for f in files if PurePosixPath(f.path) == sonarr_path]
    if not matches:
        raise ClaimError(f"episodefile: no episode file matches {sonarr_path}")
    if len(matches) > 1:
        ids = [f.id for f in matches]
        raise ClaimError(f"episodefile: ambiguous match for {sonarr_path} -- files {ids}")
    return matches[0]


async def resolve_file(
    cache: ClaimCache,
    instance_cfg: SonarrInstance,
    local_path: Path,
) -> ResolvedFile:
    """Resolve `local_path` to what `instance_cfg`'s Sonarr believes it
    is. See the module docstring for the stage-by-stage contract."""
    sonarr_path = _translate_local_path(instance_cfg, local_path)

    all_series = await cache.all_series()
    series = _find_series(all_series, sonarr_path)

    episode_files = await cache.episode_files(series.id)
    episode_file = _find_episode_file(episode_files, sonarr_path)

    episodes = await cache.episodes(series.id)
    episode_ids = frozenset(
        ep.id for ep in episodes if ep.has_file and ep.episode_file_id == episode_file.id
    )
    if not episode_ids:
        raise ClaimError(
            f"episodes: no episode links episode file {episode_file.id} ({sonarr_path})"
        )

    return ResolvedFile(episode_file=episode_file, series_id=series.id, episode_ids=episode_ids)
