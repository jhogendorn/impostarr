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
from pydantic import BaseModel, ConfigDict, Field

from ..normalize import InSeriesCandidate, normalize
from ..numbering import ResolvableSource
from ..plugins.base import Candidate, CandidateIdent, ClaimedIdent, SeriesContext

_RESOLVABLE_SOURCES = set(get_args(ResolvableSource))

# The tuple part after "source:" -- "S05E18" or "S05E01-E02". Season/episode
# digits and the S/E letters are case-insensitive (re.IGNORECASE); `source`
# itself is matched separately, before this pattern, and stays case-sensitive
# -- "TVDB:" is an unresolvable source, not a resolvable "tvdb" typo.
_TUPLE_PATTERN = re.compile(
    r"^S(?P<season>\d+)E(?P<ep1>\d+)(?:-E(?P<ep2>\d+))?$", re.IGNORECASE
)


class Expectation(BaseModel):
    """A parsed expectation tuple: numbers under one named source, not yet
    resolved to Sonarr episode ids (`resolve_expectation` does that).
    `episodes` is a tuple (not a list) so a frozen model is actually
    immutable end to end."""

    model_config = ConfigDict(frozen=True)

    source: ResolvableSource
    season: int
    episodes: tuple[int, ...] = Field(min_length=1)


class AnswerEntry(BaseModel):
    """One row of a batch answers file: a local file path and the
    expectation it's labeled with."""

    model_config = ConfigDict(frozen=True)

    path: Path
    expect: Expectation


def parse_expectation(text: str) -> Expectation:
    """Parse `source:SxxEyy` or `source:SxxEyy-Ezz` into an `Expectation`.

    Raises `ValueError` naming the rule that was violated, checked in this
    order:
    - no `:` at all -> bare `SxxEyy`, which is a claim with no source
      (`impostarr.numbering`'s invariant), not a resolvable key;
    - the part after `:` doesn't match `SxxEyy`/`SxxEyy-Ezz` (case-insensitive
      in the S/E letters and digits) -> malformed tuple. This runs *before*
      `source` is inspected at all, so e.g. `tvmaze:garbage` reports the
      malformed tuple, not an unresolvable source;
    - a range with the end episode before the start (`S05E05-E02`) ->
      descending range, never valid;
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

    season = int(match.group("season"))
    ep1 = int(match.group("ep1"))
    ep2 = match.group("ep2")
    if ep2 is not None and int(ep2) < ep1:
        raise ValueError(
            f"{text!r} is a descending range (E{ep2} before E{ep1}) -- "
            "the end episode must not be before the start"
        )

    if source == "declared":
        raise ValueError(
            "source 'declared' is never resolvable -- it marks a "
            "self-reported number with no sound conversion (impostarr.numbering)"
        )
    if source not in _RESOLVABLE_SOURCES:
        raise ValueError(f"unresolvable source {source!r}")

    episodes = (ep1,) if ep2 is None else tuple(range(ep1, int(ep2) + 1))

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
    # any well-formed ClaimedIdent satisfies the call. `source="tvdb"` here
    # is a placeholder, not an assertion about exp.source -- ClaimedIdent's
    # source is documented as "always tvdb in practice" (Sonarr's own
    # numbering), so labeling it with exp.source would misrepresent it.
    # `episode_ids=[-1]` is a deliberately out-of-range sentinel: no real
    # Sonarr episode id is negative, and the field is unread by normalize().
    claimed = ClaimedIdent(
        season=exp.season, episodes=exp.episodes, episode_ids=[-1], source="tvdb"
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
    spec's "Answers file" section). A malformed row (missing `path`/`expect`,
    a non-mapping row, an unparseable `expect`) raises `ValueError` naming
    the answers-file path and the row's index, rather than a bare
    `KeyError`/`TypeError` with no indication of which row or file."""
    data = yaml.safe_load(path.read_text())
    if isinstance(data, dict) and isinstance(data.get("files"), list):
        entries = []
        for i, entry in enumerate(data["files"]):
            try:
                entries.append(
                    AnswerEntry(
                        path=Path(entry["path"]), expect=parse_expectation(entry["expect"])
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"{path}: files[{i}]: {exc}") from exc
        return entries
    raise ValueError(f"{path}: expected a YAML mapping with a top-level 'files:' list")
