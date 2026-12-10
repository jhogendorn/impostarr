"""Shared fixtures for the expert-plugin tests.

`maparr_show`/`maparr_episode`/`StubMaparr` are the contract-v2
replacements for the old Sonarr-shaped fixtures: `SeriesContext` now
carries maparr documents, and the services an expert reads through
(`ctx.refsubs`, `ctx.maparr`) take maparr episode ids. They live here
rather than in a test package of their own because this is where the
expert tests already look; `tests/test_pipeline.py`,
`tests/test_executor.py` and `tests/test_refsubs.py` import them from
`tests.plugins.conftest` directly.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from impostarr.plugins.base import ClaimedIdent, SeriesContext

# The fake show every helper below describes: maparr show 1, which is also
# Sonarr series 1 on instance "main".
SHOW_ID = 1


def maparr_show(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": SHOW_ID,
        "numbering": "tvdb",
        "title": "Show",
        "year": 2005,
        "synopsis": "A show about a show.",
        "alt": {
            "tvdb": {"id": 123456, "join": "spine"},
            "imdb": {"id": "tt0397306", "join": "title"},
            "tmdb": {"id": 1433, "join": "title"},
            "sonarr": {"main": {"id": SHOW_ID, "join": "spine"}},
        },
    }
    base.update(overrides)
    return base


def maparr_episode(
    episode_id: int,
    season: int,
    episode: int,
    *,
    sonarr_id: int | None = None,
    show: int = SHOW_ID,
    **overrides: Any,
) -> dict[str, Any]:
    """One spec-shaped maparr episode document. The Sonarr id defaults to
    `season * 1000 + episode`, so a test can name it without looking it up."""
    base = {
        "id": episode_id,
        "show": show,
        "numbering": "tvdb",
        "season": season,
        "episode": episode,
        "absolute": None,
        "title": f"Episode {season}x{episode}",
        "synopsis": f"Synopsis for {season}x{episode}.",
        "aka": [{"season": season, "episode": episode}],
        "alt": {
            "tvdb": {
                "id": 500000 + episode_id,
                "season": season,
                "episode": episode,
                "join": "spine",
            },
            "sonarr": {
                "main": {
                    "id": season * 1000 + episode if sonarr_id is None else sonarr_id,
                    "join": "spine",
                }
            },
        },
        "resources": {},
    }
    base.update(overrides)
    return base


def make_series(**overrides: Any) -> dict[str, Any]:
    """Alias for `maparr_show`, kept so the LLM expert tests read the way
    they always have."""
    return maparr_show(**overrides)


def make_episode(season: int, episode: int, **overrides: Any) -> dict[str, Any]:
    """One maparr episode document whose maparr id (and Sonarr id) is
    `season * 1000 + episode` -- so a test can write the roster ref
    `e1005` for S01E05 without looking anything up."""
    return maparr_episode(season * 1000 + episode, season, episode, **overrides)


class StubMaparr:
    """In-memory stand-in with `MaparrClient`'s method names and return
    shapes. `find_shows` accepts only the `alt.sonarr` queries production
    issues; `find_episodes` also accepts any `{"alt": ...}` query, matched
    as a recursive subset of the document's `alt`. Anything else returns
    `[]` rather than pretending to implement maparr's query language."""

    def __init__(self, show: dict[str, Any], episodes: list[dict[str, Any]]) -> None:
        self.show_doc = show
        self.episode_docs = list(episodes)

    # -- reads ---------------------------------------------------------

    async def health(self) -> dict[str, Any]:
        return {"ok": True}

    async def show(self, show_id: int) -> dict[str, Any] | None:
        return self.show_doc if self.show_doc.get("id") == show_id else None

    async def episode(self, episode_id: int) -> dict[str, Any] | None:
        for doc in self.episode_docs:
            if doc["id"] == episode_id:
                return doc
        return None

    async def episodes_for_show(
        self, show_id: int, *, specials: bool = True
    ) -> list[dict[str, Any]]:
        # `specials` is accepted because `pipeline._get_series_context`
        # passes it, and ignored because nothing exercises `specials=False`
        # -- filtering here would be untested behaviour pretending to be a
        # fixture. Give the stub specials-free episodes instead.
        del specials
        return [doc for doc in self.episode_docs if doc.get("show") == show_id]

    async def find_shows(self, query: dict) -> list[dict[str, Any]]:
        wanted = _sonarr_query(query)
        if wanted is None:
            return []
        instance, sonarr_id = wanted
        entry = (self.show_doc.get("alt") or {}).get("sonarr", {}).get(instance)
        return [self.show_doc] if entry and entry.get("id") == sonarr_id else []

    async def find_episodes(
        self, query: dict, *, show_id: int | None = None
    ) -> list[dict[str, Any]]:
        wanted = (query or {}).get("alt")
        if not wanted:
            return []
        return [
            doc
            for doc in self.episode_docs
            if _is_subset(wanted, doc.get("alt") or {})
            and (show_id is None or doc.get("show") == show_id)
        ]

    async def show_by_sonarr(self, instance: str, sonarr_series_id: int) -> dict | None:
        results = await self.find_shows({"alt": {"sonarr": {instance: {"id": sonarr_series_id}}}})
        return results[0] if results else None

    async def episode_by_sonarr(self, instance: str, sonarr_episode_id: int) -> dict | None:
        results = await self.find_episodes(
            {"alt": {"sonarr": {instance: {"id": sonarr_episode_id}}}}
        )
        return results[0] if results else None

    async def episodes_by_sonarr(self, instance: str, sonarr_episode_ids) -> dict[int, dict | None]:
        return {
            episode_id: await self.episode_by_sonarr(instance, episode_id)
            for episode_id in sonarr_episode_ids
        }


def _is_subset(wanted: Any, actual: Any) -> bool:
    if isinstance(wanted, dict):
        return isinstance(actual, dict) and all(
            key in actual and _is_subset(value, actual[key]) for key, value in wanted.items()
        )
    return wanted == actual


def _sonarr_query(query: dict) -> tuple[str, int] | None:
    sonarr = ((query or {}).get("alt") or {}).get("sonarr") or {}
    for instance, spec in sonarr.items():
        if isinstance(spec, dict) and "id" in spec:
            return instance, spec["id"]
    return None


def make_claimed(episode_ids: list[int], show: int = SHOW_ID) -> ClaimedIdent:
    return ClaimedIdent(show=show, episode_ids=episode_ids)


def make_ctx(
    series: dict[str, Any],
    episodes: list[dict[str, Any]],
    *,
    refsubs: Any = None,
    maparr: Any = None,
) -> SeriesContext:
    return SeriesContext(series=series, episodes=episodes, refsubs=refsubs, maparr=maparr)


def llm_response(body: dict[str, Any], model: str = "test-model") -> httpx.Response:
    return httpx.Response(
        200, json={"model": model, "choices": [{"message": {"content": json.dumps(body)}}]}
    )


def make_candidate(
    refs: list[str],
    confidence: float,
    season: int | None = None,
    episode: int | None = None,
    quotes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "refs": refs,
        "confidence": confidence,
        "season": season,
        "episode": episode,
        "numbering_convention": "aired",
        "evidence_quotes": quotes or [],
    }
