"""Normalized-candidate leaf types, shared by `normalize.py` and the
`NodeReport` contract (`dag/report.py`).

Canonical explanation of the import-graph shape (referenced from
`normalize.py`, `dag/report.py`, `plugins/base.py`, and `plugins/judge.py` —
keep it here, not duplicated in each): these models depend on nothing inside
`impostarr` (pydantic/stdlib only), so they can sit underneath both
consumers without coupling them together. `dag/report.py` needs
`NormalizedCandidate` for `CandidateScore.key`. Before this module existed,
`dag/report.py` imported it from `normalize.py`, which imports
`plugins/base.py` (for `Candidate`, `ClaimedIdent`, `SeriesContext`) — so
`impostarr.dag` transitively depended on `impostarr.plugins.base`. That
dependency is what made `plugins/judge.py` (which needs `NodeReport` from
`impostarr.dag`, and is re-exported from `plugins/__init__.py`) circular:
importing `impostarr.dag` or `impostarr.normalize` before `impostarr.plugins`
anywhere in the process would force `plugins/__init__.py` to run, which
imports `judge.py`, which imports `impostarr.dag` while it's still
mid-import — `ImportError: cannot import name 'NodeReport' from partially
initialized module`. Moving `NormalizedCandidate` (and its sibling types)
into this dependency-free leaf module removes `dag`'s only transitive edge
into `plugins.base`, breaking the cycle. `tests/test_import_order.py` pins
this in fresh subprocesses across every order that used to fail; any future
import edge from `dag/report.py` back into `normalize.py` or `plugins.base`
reopens the cycle and breaks those tests first.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

EpisodeDict = dict[str, Any]


class InSeriesCandidate(BaseModel):
    kind: Literal["in_series"] = "in_series"
    episode_ids: frozenset[int]


class CrossSeriesCandidate(BaseModel):
    kind: Literal["cross_series"] = "cross_series"
    external_ids: dict[str, Any]


class JunkCandidate(BaseModel):
    kind: Literal["junk"] = "junk"


NormalizedCandidate = InSeriesCandidate | CrossSeriesCandidate | JunkCandidate


class Unnormalizable(BaseModel):
    reason: str


def candidate_key(candidate: NormalizedCandidate) -> Any:
    """Canonical hashable grouping key for a `NormalizedCandidate`: a
    `frozenset[int]` of episode ids for `in_series`, `("cross", sorted
    external-id items)` for `cross_series`, `("junk",)` for `junk`.

    Lives here (rather than duplicated per judge package) because both
    `scoring.py`'s routing helpers and the pooling judges
    (`impostarr_judge_linear`/`logodds`/`consensus`/`tier`) need the same
    grouping key and this module is the dependency-free leaf both sides
    already sit on -- see the module docstring above for why `candidates.py`
    exists as that leaf. Ported from (and kept in sync with) the private
    `_key_for` in `scoring.py`, which Task 10 will delete in favor of this
    public version once the court executor replaces `aggregate()`.
    """
    if isinstance(candidate, InSeriesCandidate):
        return candidate.episode_ids
    if isinstance(candidate, CrossSeriesCandidate):
        return ("cross", tuple(sorted(candidate.external_ids.items())))
    if isinstance(candidate, JunkCandidate):
        return ("junk",)
    raise TypeError(f"not a NormalizedCandidate: {candidate!r}")
