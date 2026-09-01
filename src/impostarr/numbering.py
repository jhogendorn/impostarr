"""The episode-numbering type: season/episode never travels without its source.

Different databases genuinely disagree about what "S05E16" of a show is —
TVDB, TMDB, scene/release-group order, and Wikipedia/aired order all number
some shows differently (American Dad is the canonical local example, where
the same episode is S05E16, 5x16-of-a-different-season, and S4E16 depending
on who you ask). A bare `(season, episode)` pair is therefore a claim with a
missing premise, and comparing two of them from different sources silently
produces the "every episode looks wrong" failure class
(`docs/american-dad-s05-ground-truth.md`).

The rule, stated in `CLAUDE.md`'s invariants: **every episode number carries
the database it comes from, and numbers from different sources never
compare.** In code that means:

- Any model or function that carries season/episode numbers carries a
  `source` alongside them — either by embedding these types or by declaring
  its own `source` field (`CandidateIdent`, `ClaimedIdent`, `HumanIdent`).
- Cross-source identity questions are answered by resolving each side to
  Sonarr episode ids (`normalize.py`, the one sanctioned conversion point,
  which maps each *resolvable* source through Sonarr's per-episode
  scene/absolute mapping fields) and comparing the ids — never by comparing
  the numbers themselves.
- `"declared"` is deliberately not a `ResolvableSource`: it marks a
  self-reported number whose convention is whatever the reporter says it is
  (an LLM's declared season/episode, a subtitle uploader's claimed slot).
  The type system keeps it out of `normalize()` — it can be recorded as
  evidence, but there is nothing sound to resolve or compare it against.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

# Sources normalize.py can map to Sonarr episode ids.
ResolvableSource = Literal["tvdb", "tmdb", "absolute", "scene"]

# All sources a number can be tagged with. "declared" = self-reported by an
# untrusted party in a convention only they know; record-only.
NumberingSource = Literal["tvdb", "tmdb", "absolute", "scene", "declared"]


class EpisodeNumbering(BaseModel):
    """One episode number under one named source. Frozen: a number never
    changes source — re-expressing an episode under another source means
    resolving to episode ids and back, not mutating this."""

    model_config = ConfigDict(frozen=True)

    season: int
    episode: int
    source: NumberingSource

    def label(self) -> str:
        """Display form. Carries the source so a rendered number is still
        not mistakable for a bare fact."""
        return f"S{self.season:02d}E{self.episode:02d} ({self.source})"
