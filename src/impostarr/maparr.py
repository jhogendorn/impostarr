"""Client for maparr, the external service that owns episode numbering.

maparr is the single source of truth for how one episode's identity maps
across numbering systems (tvdb/tvmaze/scene/addic7ed/sonarr/...) -- see
`docs/specs/2026-09-03-maparr-design.md`. Impostarr has no fallback mode:
`bootstrap.build_engine` refuses to start with an empty `maparr.url`
(`config.MaparrConfig`), and `main.create_app`'s lifespan polls `health()`
(retrying with backoff) before starting the worker pool, because every job downstream depends on
maparr being reachable to resolve numbering.

One `MaparrClient` per process, sharing one `httpx.AsyncClient` (mirrors
`RefSubService`) -- there is nothing per-Sonarr-instance about maparr
itself. Every read is memoised in-process by `(method, args)` for
`cfg.cache_ttl_s`: maparr's documents change rarely (an operator editing a
mapping, or a new episode airing), so re-fetching them on every plugin call
within a job (often several) would be pure waste. "Not found" is
deliberately never cached -- a 404 (unknown id) or an empty list (maparr
answers a show/episode search with no match as `200 []`) -- because
caching it would freeze a job's view of maparr stale for the full
TTL right when an operator is most likely to be fixing exactly that gap.
Startup fails closed (`health()` raises `MaparrUnavailable` on anything but
a 200, including transport errors and timeouts) because a healthy-looking
process that can't reach maparr would silently fail every job instead of
refusing to serve traffic.

No single-flight: two concurrent misses on the same key each issue their
own GET rather than one waiting on the other's result. Deliberate --
maparr reads are idempotent GETs, so the redundant request is harmless and
whichever response lands last simply wins the memo slot; the added
complexity of a per-key lock buys nothing here. The memo itself is
unbounded and never evicts proactively -- entries are only replaced when a
key is re-requested after its TTL expires -- so its size is bounded only
by how many distinct `(method, args)` keys a process sees over its
lifetime, same tradeoff `RefSubService`'s on-disk cache makes.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from impostarr.config import MaparrConfig


class MaparrError(Exception):
    """4xx response other than 404, or a malformed response body."""


class MaparrUnavailable(MaparrError):
    """Transport failure, timeout, a 5xx, or a non-200 `health()` response:
    maparr failing rather than the request being wrong, so worth retrying."""


@dataclass(frozen=True)
class EpisodeLabel:
    """The routes' display shape for one episode, built from a maparr
    document by `label_from_document`."""

    id: int
    season: int | None
    episode: int | None
    title: str | None
    tvdb_id: int | None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "season": self.season,
            "episode": self.episode,
            "title": self.title,
            "tvdb_id": self.tvdb_id,
        }


_NOT_FOUND = object()


class MaparrClient:
    def __init__(
        self,
        cfg: MaparrConfig,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self._base_url = cfg.url.rstrip("/")
        self.http = http
        self._clock = clock
        # (method_name, args) -> (expires_at, value). See module docstring
        # for why 404s and empty lists never land here.
        self._memo: dict[tuple[str, Any], tuple[float, Any]] = {}

    def invalidate(self) -> None:
        self._memo.clear()

    async def health(self) -> dict:
        try:
            response = await self.http.get(f"{self._base_url}/api/v1/health")
        except httpx.HTTPError as exc:
            raise MaparrUnavailable(f"maparr health check failed: {exc}") from exc
        if response.status_code != 200:
            raise MaparrUnavailable(
                f"maparr health check failed: {response.status_code} {response.text}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise MaparrUnavailable(f"maparr health check returned malformed body: {exc}") from exc
        if not isinstance(body, dict):
            raise MaparrUnavailable(f"maparr health check returned non-object body: {body!r}")
        return body

    async def show(self, show_id: int) -> dict | None:
        return await self._cached(
            "show", (show_id,), f"{self._base_url}/api/v1/show/{show_id}", None, empty=None
        )

    async def episode(self, episode_id: int) -> dict | None:
        return await self._cached(
            "episode",
            (episode_id,),
            f"{self._base_url}/api/v1/episode/{episode_id}",
            None,
            empty=None,
        )

    async def episodes_for_show(self, show_id: int, *, specials: bool = True) -> list[dict]:
        params = {"specials": "true" if specials else "false"}
        return await self._cached(
            "episodes_for_show",
            (show_id, specials),
            f"{self._base_url}/api/v1/show/{show_id}/episode/",
            params,
            empty=[],
        )

    async def find_shows(self, query: dict) -> list[dict]:
        encoded = json.dumps(query, sort_keys=True)
        return await self._cached(
            "find_shows", (encoded,), f"{self._base_url}/api/v1/show/", {"query": encoded}, empty=[]
        )

    async def find_episodes(self, query: dict, *, show_id: int | None = None) -> list[dict]:
        encoded = json.dumps(query, sort_keys=True)
        url = (
            f"{self._base_url}/api/v1/show/{show_id}/episode/"
            if show_id is not None
            else f"{self._base_url}/api/v1/episode/"
        )
        return await self._cached(
            "find_episodes", (encoded, show_id), url, {"query": encoded}, empty=[]
        )

    async def show_by_sonarr(self, instance: str, sonarr_series_id: int) -> dict | None:
        results = await self.find_shows({"alt": {"sonarr": {instance: {"id": sonarr_series_id}}}})
        return results[0] if results else None

    async def episode_by_sonarr(self, instance: str, sonarr_episode_id: int) -> dict | None:
        results = await self.find_episodes(
            {"alt": {"sonarr": {instance: {"id": sonarr_episode_id}}}}
        )
        return results[0] if results else None

    async def episodes_by_sonarr(
        self, instance: str, sonarr_episode_ids: Iterable[int]
    ) -> dict[int, dict | None]:
        # Sequential, not gathered: the memo makes repeated ids free, so
        # this stays simple without needing a concurrency-limited gather.
        out: dict[int, dict | None] = {}
        for episode_id in sonarr_episode_ids:
            out[episode_id] = await self.episode_by_sonarr(instance, episode_id)
        return out

    # -- internals -----------------------------------------------------

    async def _cached(
        self, method: str, args: tuple, url: str, params: dict | None, *, empty: Any
    ) -> Any:
        key = (method, args)
        cached = self._memo.get(key)
        if cached is not None:
            expires_at, value = cached
            if self._clock() < expires_at:
                return value
            del self._memo[key]

        result = await self._request(url, params)
        if result is _NOT_FOUND:
            return empty
        # `empty` doubles as the expected container shape: a list-shaped
        # call (episodes_for_show/find_shows/find_episodes) with `empty=[]`
        # rejects a body that isn't a list, a dict-shaped call
        # (show/episode) with `empty=None` rejects a body that isn't a
        # dict -- e.g. find_shows() returning a bare object would otherwise
        # reach `results[0]` in show_by_sonarr() as a raw KeyError.
        expected_type = list if isinstance(empty, list) else dict
        if not isinstance(result, expected_type):
            raise MaparrError(
                f"maparr response malformed: {url} -> expected {expected_type.__name__}, "
                f"got {type(result).__name__}"
            )
        if result != []:
            self._memo[key] = (self._clock() + self.cfg.cache_ttl_s, result)
        return result

    async def _request(self, url: str, params: dict | None) -> Any:
        headers = {"X-Api-Key": self.cfg.api_key}
        try:
            response = await self.http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise MaparrUnavailable(f"maparr request failed: {url}: {exc}") from exc
        if response.status_code == 404:
            return _NOT_FOUND
        if response.status_code >= 500:
            raise MaparrUnavailable(
                f"maparr request failed: {url} -> {response.status_code} {response.text}"
            )
        if response.status_code >= 400:
            raise MaparrError(
                f"maparr request failed: {url} -> {response.status_code} {response.text}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise MaparrError(f"maparr response malformed: {url}: {exc}") from exc


def label_from_document(doc: dict) -> EpisodeLabel:
    """Season/episode/tvdb_id come from `doc["alt"]["tvdb"]` (absent ->
    `None` fields); title from `doc["title"]`."""
    tvdb = (doc.get("alt") or {}).get("tvdb") or {}
    return EpisodeLabel(
        id=doc["id"],
        season=tvdb.get("season"),
        episode=tvdb.get("episode"),
        title=doc.get("title"),
        tvdb_id=tvdb.get("id"),
    )


def sonarr_episode_id(doc: dict, instance: str) -> int | None:
    sonarr = (doc.get("alt") or {}).get("sonarr") or {}
    entry = sonarr.get(instance)
    return entry.get("id") if entry else None


def external_ids_snapshot(doc: dict) -> dict[str, int | str]:
    """`{system: alt[system]["id"]}` for every system with an id, excluding
    `sonarr` -- sonarr's `alt` entries are keyed by Sonarr instance name,
    not a single id, so they don't fit this flat `{system: id}` shape."""
    alt = doc.get("alt") or {}
    return {
        system: entry["id"]
        for system, entry in alt.items()
        if system != "sonarr" and isinstance(entry, dict) and "id" in entry
    }
