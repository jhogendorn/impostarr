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
