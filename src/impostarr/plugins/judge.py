"""Judge plugin contract: interior court nodes over child handles.

Mirrors the spec's "Taxonomy" section (`docs/specs/2026-08-19-court-design.md`).
A judge receives its children as `ChildHandle`s and returns one `NodeReport`
that fuses/filters/routes their reports; `weigh()` must never raise, exactly
as `identify()` on `IdentifierPlugin` (`plugins/base.py`) must never raise.

This lives in its own module rather than alongside `IdentifierPlugin` in
`base.py` because it needs `NodeReport`, and this module imports
`impostarr.dag` directly — see `impostarr.candidates` for why that import,
and its re-export from `plugins/__init__.py`, is legal without cycling.

`ChildHandle` is a `Protocol`, not an ABC: judges never construct or import
the executor's concrete handle type, only see this structural shape. The
executor (a later task) owns evaluation, caching, and persistence behind
`evaluate()` — a judge cannot bypass that boundary.

One algorithm per judge: config tunes behaviour, it never switches it (e.g.
`reject_outliers: true` tunes a judge; `method: logodds|linear` would switch
and is forbidden — those must be two separate judges). Config MAY reference
another plugin by name (e.g. a `tier` judge's `fuse_with: logodds`) — that is
composition, not an embedded alternative algorithm.

`weigh()` takes `config` as a call argument rather than storing it on
`self` the way `IdentifierPlugin.__init__` does: a single judge instance
serves multiple court-document nodes with different configs (e.g. two
`logodds` nodes, one with `reject_outliers: true` and one without), so
config can't be bound once at construction time.

`weigh()` also takes a `JudgeContext`, the executor-constructed handle to
config-level composition (spec: "one thing per plugin" — a judge MAY
reference another judge by name, e.g. `tier`'s `fuse_with: logodds`, but
that is composition, never an embedded alternative algorithm).
`ctx.resolve_judge(name)` looks the named judge up in the registry (never
the judge's own job — judges never touch the registry directly);
`ctx.handle_for(report)` wraps an already-evaluated `NodeReport` as a
`ChildHandle` so one judge can convene another over reports it has already
heard (`evaluate()` on that handle returns the wrapped report without
re-executing anything).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import ClassVar, Protocol, runtime_checkable

from pydantic import BaseModel

from ..dag import NodeReport
from .base import CandidateScope


@runtime_checkable
class ChildHandle(Protocol):
    """Executor-owned handle to one child node, as seen by a judge.

    `evaluate(scope=...)` asks an expert child about those candidates only;
    the first call fixes the node's scope for the run, and a later call with
    a different one gets an error report rather than a replay."""

    label: str | None
    plugin: str
    kind: str

    async def evaluate(self, *, scope: CandidateScope | None = None) -> NodeReport: ...


@runtime_checkable
class JudgeContext(Protocol):
    """Executor-constructed context passed to `weigh()`, resolving
    config-level composition (`fuse_with: logodds` and the like) without a
    judge ever touching the plugin registry directly.

    `resolve_judge(name)` returns the registered `JudgePlugin` instance for
    `name` (raises `KeyError` for an unregistered name). `handle_for(report)`
    wraps an already-evaluated `NodeReport` as a `ChildHandle` whose
    `evaluate()` returns that report verbatim, without re-executing
    anything -- this is how e.g. `tier` convenes another judge over the
    reports it has heard so far.
    """

    def resolve_judge(self, name: str) -> JudgePlugin: ...

    def handle_for(self, report: NodeReport) -> ChildHandle: ...


class JudgePlugin(ABC):
    """Base class for judge plugins, discovered via the `impostarr.judges`
    entry-point group.

    `pure` and `order_sensitive` are class attributes, not instance state:
    they describe the algorithm itself, not a configured instance (spec:
    "Plugin metadata is class attributes"). `pure` judges hear every child
    they're given (executor-verified); `order_sensitive` judges depend on
    the order children are heard in (e.g. `tier`, `fallback`) and may leave
    later children unevaluated.

    `scoped_children` names the positions in `hears` this judge may call
    `evaluate(scope=...)` on; the court loader requires each to be an expert
    whose plugin `accepts_scope`, and the judge to be `order_sensitive`.
    """

    name: str
    version: str
    pure: ClassVar[bool]
    order_sensitive: ClassVar[bool]
    scoped_children: ClassVar[tuple[int, ...]] = ()
    config_model: ClassVar[type[BaseModel]]

    @abstractmethod
    async def weigh(
        self, children: Sequence[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport: ...
