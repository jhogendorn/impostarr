from __future__ import annotations

import json
from typing import Any

import httpx

from impostarr.plugins.base import ClaimedIdent, SeriesContext


def make_series(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": 1,
        "title": "Show",
        "tvdb_id": 123456,
        "tmdb_id": None,
        "imdb_id": None,
        "title_slug": "show",
    }
    base.update(overrides)
    return base


def make_episode(season: int, episode: int, **overrides: Any) -> dict[str, Any]:
    base = {
        "id": season * 1000 + episode,
        "season_number": season,
        "episode_number": episode,
        "episode_file_id": 0,
        "has_file": True,
    }
    base.update(overrides)
    return base


def make_claimed(season: int, episodes: list[int], episode_ids: list[int] | None = None) -> ClaimedIdent:
    ids = episode_ids if episode_ids is not None else [season * 1000 + e for e in episodes]
    return ClaimedIdent(season=season, episodes=episodes, episode_ids=ids, source="tvdb")


def make_ctx(series: dict[str, Any], episodes: list[dict[str, Any]]) -> SeriesContext:
    return SeriesContext(series=series, episodes=episodes)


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
