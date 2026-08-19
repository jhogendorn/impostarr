"""Judge plugin contract: interior court nodes over child handles.

Mirrors the spec's "Taxonomy" section (`docs/specs/2026-08-19-court-design.md`).
A judge receives its children as `ChildHandle`s and returns one `NodeReport`
that fuses/filters/routes their reports; `weigh()` must never raise, exactly
as `identify()` on `IdentifierPlugin` (`plugins/base.py`) must never raise.

This lives in its own module rather than alongside `IdentifierPlugin` in
`base.py` because it needs `NodeReport`, and importing that here would close
an import cycle: `base.py` is imported by `normalize.py` (for `Candidate`,
`ClaimedIdent`, `SeriesContext`), and `impostarr.dag.report` used to import
`NormalizedCandidate` from `normalize.py` too. `judge.py` is a sibling of
`base.py` that imports `impostarr.dag` directly and is re-exported from
`plugins/__init__.py` like any other plugin-contract symbol; that import is
legal only because `dag/report.py` now gets `NormalizedCandidate` from the
dependency-free leaf module `impostarr.candidates` instead of from
`normalize.py` — see that module's docstring. Without that split, `dag`
would still transitively import `plugins.base`, and this module's `..dag`
import would cycle right back through `plugins/__init__.py`.

`ChildHandle` is a `Protocol`, not an ABC: judges never construct or import
the executor's concrete handle type, only see this structural shape. The
executor (a later task) owns evaluation, caching, and persistence behind
`evaluate()` — a judge cannot bypass that boundary.

One algorithm per judge: config tunes behaviour, it never switches it (e.g.
`reject_outliers: true` tunes a judge; `method: logodds|linear` would switch
and is forbidden — those must be two separate judges). Config MAY reference
another plugin by name (e.g. a `tier` judge's `fuse_with: logodds`) — that is
composition, not an embedded alternative algorithm.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import ClassVar, Protocol, runtime_checkable

from pydantic import BaseModel

from ..dag import NodeReport


@runtime_checkable
class ChildHandle(Protocol):
    """Executor-owned handle to one child node, as seen by a judge."""

    label: str | None
    plugin: str
    kind: str

    async def evaluate(self) -> NodeReport: ...


class JudgePlugin(ABC):
    """Base class for judge plugins, discovered via the `impostarr.judges`
    entry-point group.

    `pure` and `order_sensitive` are class attributes, not instance state:
    they describe the algorithm itself, not a configured instance (spec:
    "Plugin metadata is class attributes"). `pure` judges hear every child
    they're given (executor-verified); `order_sensitive` judges depend on
    the order children are heard in (e.g. `tier`, `fallback`) and may leave
    later children unevaluated.
    """

    name: str
    version: str
    pure: ClassVar[bool]
    order_sensitive: ClassVar[bool]
    config_model: ClassVar[type[BaseModel]]

    @abstractmethod
    async def weigh(self, children: Sequence[ChildHandle], config: BaseModel) -> NodeReport: ...
