"""Normalized-candidate leaf types, shared by `normalize.py` and the
`NodeReport` contract (`dag/report.py`).

These models depend on nothing inside `impostarr` (pydantic/stdlib only) so
they can sit underneath both consumers without coupling them together:
`dag/report.py` needs `NormalizedCandidate` for `CandidateScore.key`, and if
it imported that from `normalize.py` instead, it would transitively pull in
`plugins/base.py` (which `normalize.py` imports for `Candidate`,
`ClaimedIdent`, `SeriesContext`) — closing an import cycle back through
`plugins/judge.py`, which needs `NodeReport` from `impostarr.dag`. Keeping
these types in their own dependency-free leaf module breaks that chain.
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
