"""Input formats for the evaluate harness: expectation tuples and the
batch answers file. Pure -- no I/O beyond `load_answers` reading its YAML.

An expectation is a typed episode-numbering claim, `source:SxxEyy` (or the
multi-episode `source:SxxEyy-Ezz`), honoring the numbering invariant
(`impostarr.numbering`): season/episode never travels without the source
that numbered it, because different databases genuinely disagree about
what "S05E16" means for a given show. `parse_expectation` therefore
refuses a bare `SxxEyy` outright, and only accepts a `source` this app
knows how to resolve -- `impostarr.numbering.ResolvableSource`'s members
today (`declared` is explicitly excluded there: it marks a self-reported
number with no sound conversion).

`resolve_expectation` maps an `Expectation` to the Sonarr episode-id set
it names by reusing `normalize.normalize` -- the one sanctioned
cross-source conversion point -- rather than re-deriving per-source
matcher rules here. It builds the same `CandidateIdent`/`SeriesContext`
shapes a real expert candidate would produce and lets `normalize.py` do
the mapping, so a future numbering source or matcher fix lands here for
free. Multi-episode resolution is all-or-nothing, exactly as production
candidate resolution is: one unresolved number fails the whole
expectation rather than silently dropping it.

`load_answers` reads the batch answers file (spec's "Answers file"
section): a `files:` list of `{path, expect}` pairs. It carries truth
only -- no Sonarr endpoints or credentials, which live in `--config`
alone.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import yaml
from pydantic import BaseModel, ConfigDict

from ..normalize import InSeriesCandidate, normalize
from ..numbering import ResolvableSource
from ..plugins.base import Candidate, CandidateIdent, ClaimedIdent, SeriesContext

_RESOLVABLE_SOURCES = set(get_args(ResolvableSource))

# The tuple part after "source:" -- "S05E18" or "S05E01-E02".
_TUPLE_PATTERN = re.compile(r"^S(?P<season>\d+)E(?P<ep1>\d+)(?:-E(?P<ep2>\d+))?$")


class Expectation(BaseModel):
    """A parsed expectation tuple: numbers under one named source, not yet
    resolved to Sonarr episode ids (`resolve_expectation` does that)."""

    model_config = ConfigDict(frozen=True)

    source: ResolvableSource
    season: int
    episodes: list[int]


class AnswerEntry(BaseModel):
    """One row of a batch answers file: a local file path and the
    expectation it's labeled with."""

    model_config = ConfigDict(frozen=True)

    path: Path
    expect: Expectation


def parse_expectation(text: str) -> Expectation:
    """Parse `source:SxxEyy` or `source:SxxEyy-Ezz` into an `Expectation`.

    Raises `ValueError` naming the rule that was violated:
    - no `:` at all -> bare `SxxEyy`, which is a claim with no source
      (`impostarr.numbering`'s invariant), not a resolvable key;
    - `source == "declared"` -> never resolvable (self-reported, no sound
      conversion);
    - any other `source` not in `ResolvableSource` -> unresolvable source
      (e.g. `tvmaze:`, until a future numbering atlas adds it).
    """
    if ":" not in text:
        raise ValueError(
            f"{text!r} has no source: a bare SxxEyy is a claim, not a key "
            "(impostarr.numbering) -- use 'source:SxxEyy', e.g. 'tvdb:S05E18'"
        )

    source, _, tuple_part = text.partition(":")
    match = _TUPLE_PATTERN.match(tuple_part)
    if match is None:
        raise ValueError(
            f"{text!r} is not a valid expectation tuple -- expected "
            "'source:SxxEyy' or 'source:SxxEyy-Ezz'"
        )

    if source == "declared":
        raise ValueError(
            "source 'declared' is never resolvable -- it marks a "
            "self-reported number with no sound conversion (impostarr.numbering)"
        )
    if source not in _RESOLVABLE_SOURCES:
        raise ValueError(f"unresolvable source {source!r}")

    season = int(match.group("season"))
    ep1 = int(match.group("ep1"))
    ep2 = match.group("ep2")
    episodes = [ep1] if ep2 is None else list(range(ep1, int(ep2) + 1))

    return Expectation(source=source, season=season, episodes=episodes)


def resolve_expectation(exp: Expectation, episodes: list[dict]) -> frozenset[int]:
    """Resolve `exp` to the Sonarr episode-id set it names, given the
    series' episode rows (`impostarr.sonarr.types.Episode.model_dump()`
    shape -- see `normalize.py`'s docstring). Raises `ValueError` if any
    number in `exp.episodes` doesn't resolve (all-or-nothing)."""
    ident = CandidateIdent(
        series="claimed", season=exp.season, episodes=exp.episodes, source=exp.source
    )
    candidate = Candidate(confidence=1.0, ident=ident, evidence={})
    ctx = SeriesContext(series={}, episodes=episodes, refsubs=None)
    # `claimed` is unused by normalize() (kept for interface symmetry there);
    # any well-formed ClaimedIdent satisfies the call.
    claimed = ClaimedIdent(
        season=exp.season, episodes=exp.episodes, episode_ids=[-1], source=exp.source
    )

    result = normalize(candidate, ctx, claimed)
    # ident.series == "claimed" and ident is never None here, so
    # InSeriesCandidate is the only other outcome normalize() can produce
    # (the alternative is Unnormalizable, whose .reason explains the miss).
    if isinstance(result, InSeriesCandidate):
        return result.episode_ids
    raise ValueError(f"expectation {exp} does not resolve: {result.reason}")


def load_answers(path: Path) -> list[AnswerEntry]:
    """Load a batch answers YAML file (`files: [{path, expect}, ...]`,
    spec's "Answers file" section)."""
    data = yaml.safe_load(Path(path).read_text())
    if isinstance(data, dict) and isinstance(data.get("files"), list):
        return [
            AnswerEntry(path=Path(entry["path"]), expect=parse_expectation(entry["expect"]))
            for entry in data["files"]
        ]
    raise ValueError(f"{path}: expected a YAML mapping with a top-level 'files:' list")
