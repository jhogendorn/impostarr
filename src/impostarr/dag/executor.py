"""The court executor: runs a `CourtDocument` tree, node by node, into one
root `NodeReport`.

Mirrors the spec's "Executor" section (`docs/specs/2026-08-19-court-design.md`)
exactly. This is core code, not pluggable -- it owns everything a plugin must
not be trusted with: child handles, caching, persistence, timing, and purity
enforcement.

**Handles boundary.** A judge never touches its children, the registry, or
the executor directly -- it receives `ChildHandle`s (`evaluate()` only) and a
`JudgeContext` (`resolve_judge`/`handle_for`, both defined in
`plugins/judge.py`). `_NodeHandle` is the concrete handle for a real
document node (evaluating it runs caching + execution + persistence through
the executor); `_ReportHandle` is the concrete handle `JudgeContext.
handle_for()` returns, wrapping an already-obtained report so a judge (e.g.
`tier`, convening `fuse_with` over what it has heard so far) can hand another
judge reports without re-executing anything or creating a second
`plugin_results` row for the same work.

**Claimed-key rule and claimed-flag contract.** An expert's raw candidates
are keyed once, here, at the leaf boundary
(`candidates.candidate_key_from_ident()`). Under contract v2 that is a pure
read of the candidate's own ident -- experts name episodes by maparr id, so
there is no numbering left to resolve and no candidate to drop (see
`plugins/base.py` on why the numbers went away). Every candidate
whose key equals the job's claimed episode-id set gets
`evidence["claimed"] = True` stamped on it -- this is the flag
`impostarr_judge_tier` (and any future tiering judge) reads off a fused
report to decide whether "the claimed key" has been measured yet. If NONE
of an `ok` expert's candidates land on the claimed key, a derived
`CandidateScore(confidence=0.0, derived=True, evidence={"claimed": True})`
is appended -- ported from `aggregate()`'s old
`per_plugin.setdefault(claimed_key, 0.0)`, now a visible node in the
evidence tree instead of a silent injection. No expert-level dedupe happens
here: two of an expert's own raw candidates that key to the same set both
survive as separate `CandidateScore`s -- deduping one child's own repeated
key is `dag/pooling.py`'s job (pooling judges call `dedupe_candidates()`),
not the executor's.

**Per-node expert construction.** A node's `config:` is a call-site value,
not the shared `Settings`-driven config a `LoadedPlugin` was built with, so
every expert node gets a *fresh* instance: `type(registry.experts[name].
plugin)`, config validated against that class's `config_model` and passed
exactly as `plugins/loader.py`'s `load_plugins` would (`plugin_cls(config=
validated)` when `config_model` is set, `plugin_cls()` when it's `None`).
Two nodes naming the same expert with different `config:` (e.g. `subs-llm`
at `provider: ollama` and `provider: openai`) are two independent instances
and two independent cache identities.

**Caching.** Before running an expert, `plugin_results` is queried by
`(job_id, plugin_name, input_fingerprint, status="ok")` -- exactly
`pipeline._run_plugin_stage`'s lookup, reusing only `ok` rows for the same
reason documented there (abstain/error are environmental/transient, not a
verdict about the input). `input_fingerprint` extends that function's
payload with `node_config_fingerprint` (a hash of the node's own `config:`
dict) in place of the shared `loaded.config` dump, since the config that
can invalidate the cache is now call-site config, not settings config. A
cache hit reconstructs the raw `PluginResult` from the stored row (so
`identify()` is skipped) but *still* re-runs the keying and the claimed-key
rule against it, unconditionally -- exactly mirroring `_run_plugin_stage`'s
shape, and necessary because those derivations are node-report concerns,
not something worth caching separately. `series_digest` is a hash of the
series title and, per maparr episode document in roster order, the fields
experts read (`_EXPERT_DOC_FIELDS`: the LLM roster's id/title/synopsis/
season/episode, `alt` numbering, refsubs' `resources`) rather than of the
whole `SeriesContext` dump: an operator correcting any of those in maparr
and requeueing the job must get a fresh expert run, while a field no
expert reads (air date, runtime) must not throw the cached rows away.

`stats.cached` on the returned report is the evaluate harness's scorecard
signal for "computed this run" vs "cache-served", and is deliberately
additive (`NodeStats.cached` defaults to `None`, nothing else in this
module reads it back, so existing report consumers -- adapter,
`api/routes`, the UI -- are unaffected). This module only ever stamps it
on expert-kind reports, from `_run_expert`: a `bool` means an expert
evaluation was attempted this run (`True` on a `_lookup_cache` hit,
`False` for a fresh `identify()` call or either early-return error path --
unknown expert, invalid config -- since neither of those reaches the
cache lookup either); `None` means there is no cache status to report at
all -- every judge-kind report (this module never stamps `cached` on one)
and every `skipped` report from the sweep below. A judge's own report can
still end up carrying a `True`/`False` it inherited rather than one this
module assigned: `impostarr_judge_fallback` and `_tier` copy a winning
child's (or, for tier, the fused report's) whole `stats` through verbatim
as their own, matching the "Timing" section's rule below that a judge's
self-set stats survive except `duration_s` -- that inherited value is
never misleading, since it faithfully reports what actually produced the
judge's answer.

**Persistence.** Unlike `_run_plugin_stage` (which skips the INSERT on a
cache hit), this module writes one append-only `plugin_results` row for
EVERY node evaluation, cache hit or not: `node_path`/`parent_path`/
`node_label`/`node_config_fingerprint` make the evidence tree queryable and
complete ("this exact position in the tree, this run, resolved to this"),
which a skipped INSERT on cache hit would leave silently absent for that
position. Every row write opens its own short-lived session (open, add,
commit, close) and no session is ever held while a plugin executes or while
concurrent children evaluate -- the repo-wide "every function commits its
own session" convention (see `jobs.py`), applied here so concurrent child
evaluation is safe without sharing a session across `asyncio` tasks.
`report.stats.cached` (see above) is deliberately not one of the columns
`_persist()` writes: it's a property of *this run* (did this call reuse a
row or write one), not of the row itself -- the row's own existence at a
given `input_fingerprint` already *is* the cache, so a `cached` column on
it would just restate "was there an earlier row with this fingerprint,"
redundantly and per-row rather than per-run.
Row-shape design call: expert rows keep the pre-court shape exactly
(`candidates` = raw `Candidate` dumps, `normalized` = the parallel
`NormalizedCandidate` dumps) because that raw shape is what a cache hit
reconstructs into a `PluginResult`. Judge rows have no raw/normalized split
-- there is nothing upstream of a `CandidateScore` to store -- so their
`candidates` column holds `NodeReport.candidates` dumped directly and
`normalized` is left `[]`; judges are never cached (every `weigh()` call is
a fresh evaluation, there being nothing analogous to "the same I/O
happened again" for an interior node). `input_fingerprint` for a judge or a
skipped row has no cache-key meaning (skipped: nothing ran; judge: not
cached), so both reuse `node_config_fingerprint` there -- a defensible
filler, not a second cache dimension.

**node_path/label stamping.** Every report a judge returns declares
`node_path=""` (`dag/report.py`'s documented placeholder) and doesn't know
its own `label` at all -- `weigh()` has no reason to set either, since both
are document-tree facts about the node being evaluated, not something the
judge algorithm computes. This module stamps both, from the `CourtNode`
being evaluated (`node.node_path`, already computed by `dag/document.py` at
parse time -- purely structural, independent of `label`; and `node.label`
itself) onto whatever report it obtains -- for a leaf, the report this
module built itself; for a judge, whatever `weigh()` returned (replaced with
an error report first, if a purity violation was caught) -- immediately
before persisting/returning it. Reports already embedded in a parent's
`children` list were stamped by this same step when THEY were evaluated, so
nesting a report doesn't touch it again.

**`parent_path` is persistence-only, deliberately not a `NodeReport` field.**
`NodeReport` has no `parent_path` attribute (`dag/report.py`'s contract is
`node_path`/`label`/`plugin`/`kind`/`status`/`candidates`/`reason`/
`children`/`stats`/`evidence`, nothing more) -- the in-memory tree already encodes
parentage structurally via `children` nesting, so a per-node parent pointer
on the object would be redundant, undeclared data that pydantic would
silently drop from `model_dump()`/round-trips while risking disagreement
with the tree it's supposedly describing. The `parent_path` this module
computes at each level is threaded straight into `_persist()`'s local
parameter and lands only in the `plugin_results.parent_path` DB column;
Task 10's report-tree serialization must derive parent linkage from DB rows
(via `parent_path`) or from tree nesting (via `children`), never by reading
it off a `NodeReport` in memory.

**Concurrency.** Whether a judge's own children evaluate concurrently or
strictly in order is a property of the PARENT judge node (`order_sensitive`,
a `JudgePlugin` class attribute), decided when that judge's own handle is
evaluated -- not decided once for the whole document. A non-`order_sensitive`
judge's children are all `asyncio.create_task`-started the moment its own
evaluation begins, before `weigh()` is even called, so genuine concurrency
holds regardless of how `weigh()` itself awaits them (sequential `await`s in
a naive judge body still overlap in wall time, since the underlying work is
already running). An `order_sensitive` judge's children stay inert
(`ChildHandle.evaluate()` unstarted) until `weigh()` itself calls
`evaluate()` on them, one at a time, in the order it chooses -- so a judge
that stops early (tier's tiering, fallback's first-`ok`-wins) genuinely never
runs the children it never asked for. After `weigh()` returns (or raises),
the executor awaits any child tasks it eagerly started but `weigh()` never
awaited itself, so persistence for eagerly-started children is never left
racing past the point their parent judge's own row is written.

**Purity verification.** A judge declaring `pure = True` promises to hear
every child it was given. After `weigh()` returns, the executor checks
whether each direct child handle was actually asked to `evaluate()`
(tracked on the handle itself, `started`); any that weren't is a contract
violation, and the judge's report is REPLACED with a `status="error"` report
(`reason="purity violation: ..."`), logged. This is a defensive check, not
an optimization target: a well-behaved non-`order_sensitive` judge always
passes it trivially, since eager scheduling already ran every child before
`weigh()` was even called; it exists to catch the case a `pure` judge is
also (unusually) `order_sensitive` and lies about hearing everyone.

**Skipped semantics.** After the root handle resolves, this module walks the
document's full static node tree (independent of what actually got
evaluated -- an unreached judge's un-evaluated children are still real
document nodes) and, for every node_path with no recorded report, persists
and returns a `status="skipped"` report with that node's own `node_path`
set (`parent_path` -- persistence-only, see above -- lands on the DB row) --
"the paid tier never ran" is itself evidence-tree information, per the
spec. Judges cannot self-report `skipped` (`NodeReport`'s validator already
forbids it); only this sweep constructs one.

**Timing.** `stats.duration_s` is stamped by this module on every node it
evaluates (expert or judge), measuring exactly the wall time that node's own
evaluation took -- for a judge, that includes whatever time its children
spent, concurrent or sequential, since `weigh()` doesn't return until they
have. Any `stats` a judge set on its own returned report (e.g. `tier`
re-labelling the running fusion's stats as its own) survives except for
`duration_s`, which this module always overwrites with its own measurement.

**Candidate scope.** A judge may call `evaluate(scope=...)` on an expert
child (`docs/specs/2026-09-03-court-vocabulary-design.md`, "The
candidate-scope seam"). A handle still memoises one task per node: the first
call fixes the scope, a later call with a different scope (`None` included)
gets an unpersisted error report instead of a replay, so each node keeps one
evaluation, one row and one report per run. A scope on a judge node, a scope
on an expert whose plugin does not `accepts_scope`, and a scope on a
replayed report are error reports too. `identify()` gets `scope=` only when
the plugin accepts it. A scoped expert's fingerprint folds in
`CandidateScope.canonical()` (an unscoped one's payload is unchanged, so
existing cache rows stay valid), and its report carries
`evidence["scope"]`, the same canonical form.

**No dry-run.** Courts always execute fully -- experts run, reports persist,
downstream assets/phash writes happen exactly as they would outside a
dry-run job. `dry_run` stays a routing/remediation-time concern
(`CLAUDE.md`'s load-bearing invariant); this module has no branch on it and
never will.

**Defensive fail-safety.** `identify()` and `weigh()` are BOTH documented as
"must never raise" contracts. This module trusts neither: an unexpected
exception from either is caught, logged, and turned into a `status="error"`
report for that one node, and the run continues -- the same "a plugin bug
must not kill the job" posture `pipeline.py` already takes for `identify()`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import xxhash
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..candidates import InSeriesCandidate, candidate_key, candidate_key_from_ident
from ..models import PluginResult as PluginResultRow
from ..plugins.base import (
    AssetBundle,
    Candidate,
    CandidateScope,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from ..plugins.judge import ChildHandle, JudgePlugin
from .document import CourtDocument, CourtNode
from .loader import Registry
from .report import CandidateScore, NodeReport, NodeStats

logger = logging.getLogger(__name__)


@dataclass
class JobContext:
    """Everything an expert's `identify()` call needs, plus the raw
    fingerprint inputs the cache key folds in. Mirrors exactly what
    `pipeline._run_plugin_stage` threads through today (job id, `AssetBundle`,
    `ClaimedIdent`, `SeriesContext`) plus `asset_fingerprints` -- the
    per-stage fingerprint dict (`probe`/`audio`/`subs`/`transcript`/`frames`)
    `process_job` computes alongside `bundle`, needed here because it isn't
    otherwise derivable from `AssetBundle`'s actual payload/paths.
    """

    job_id: int
    assets: AssetBundle
    claimed: ClaimedIdent
    series_ctx: SeriesContext
    asset_fingerprints: dict[str, Any]


async def run_court(
    doc: CourtDocument,
    registry: Registry,
    job_ctx: JobContext,
    session_factory: sessionmaker[Session],
) -> NodeReport:
    """Evaluate `doc`'s root node and everything it needs, returning the
    root's final, persisted `NodeReport`. Every node in `doc` gets exactly
    one `plugin_results` row per this call -- evaluated, errored, or
    skipped."""
    executor = _Executor(registry, job_ctx, session_factory)
    root_handle = executor.build_handle(doc.root, None)
    report = await root_handle.evaluate()
    executor.stamp_skipped(doc.root, None)
    return report


# Episode-document fields an expert's answer can depend on; see the module
# docstring's `series_digest` note.
_EXPERT_DOC_FIELDS = ("id", "title", "synopsis", "season", "episode", "alt", "resources")


def _hash_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True)
    return xxhash.xxh64(encoded.encode()).hexdigest()


class _NodeHandle:
    """`ChildHandle` for a real document node. `evaluate()` memoizes onto a
    single `asyncio.Task` regardless of how many times (or by whom) it's
    called -- `start()` (eager scheduling) and `evaluate()` (judge-driven,
    lazy-or-already-started) both create the task if it doesn't exist yet
    and then await it, so the underlying work runs exactly once."""

    def __init__(self, node: CourtNode, parent_path: str | None, executor: _Executor) -> None:
        self.node = node
        self.parent_path = parent_path
        self.executor = executor
        self.label = node.label
        self.plugin = node.plugin
        self.kind = node.kind
        self.started = False
        self._task: asyncio.Task[NodeReport] | None = None
        self._scope: CandidateScope | None = None

    def start(self, scope: CandidateScope | None = None) -> None:
        """Eagerly schedule this node's evaluation without waiting for
        anyone to call `evaluate()` -- used (unscoped) for
        non-`order_sensitive` judges' children."""
        self.started = True
        if self._task is None:
            self._scope = scope
            self._task = asyncio.create_task(
                self.executor.evaluate_node(self.node, self.parent_path, scope)
            )

    async def evaluate(self, *, scope: CandidateScope | None = None) -> NodeReport:
        if scope is not None and self.node.kind != "expert":
            return self._error("a scope may be passed only to an expert node")
        if self._task is not None and scope != self._scope:
            return self._error("node already evaluated under a different scope")
        self.start(scope)
        assert self._task is not None
        return await self._task

    def _error(self, reason: str) -> NodeReport:
        return NodeReport(
            node_path=self.node.node_path, label=self.label, plugin=self.plugin,
            kind=self.kind, status="error", reason=reason,
        )

    async def finish(self) -> None:
        """Await this handle's task if one was ever started, else no-op --
        used by the executor after `weigh()` returns to make sure eagerly
        started children are never left racing past their parent judge's
        own persistence."""
        if self._task is not None:
            await self._task


class _ReportHandle:
    """`ChildHandle` wrapping an already-evaluated report, per
    `JudgeContext.handle_for()`: `evaluate()` returns it verbatim, no
    re-execution, no second `plugin_results` row."""

    def __init__(self, report: NodeReport) -> None:
        self.label = report.label
        self.plugin = report.plugin
        self.kind = report.kind
        self._report = report

    async def evaluate(self, *, scope: CandidateScope | None = None) -> NodeReport:
        if scope is not None:
            return NodeReport(
                node_path=self._report.node_path, label=self.label, plugin=self.plugin,
                kind=self.kind, status="error", reason="a replayed report cannot take a scope",
            )
        return self._report


class _JudgeContext:
    """The executor-constructed `JudgeContext`: resolves config-level
    composition (`fuse_with: logodds` and the like) without a judge ever
    touching the registry directly."""

    def __init__(self, executor: _Executor) -> None:
        self._executor = executor

    def resolve_judge(self, name: str) -> JudgePlugin:
        return self._executor.registry.judges[name]

    def handle_for(self, report: NodeReport) -> ChildHandle:
        return _ReportHandle(report)


class _Executor:
    def __init__(
        self, registry: Registry, job_ctx: JobContext, session_factory: sessionmaker[Session]
    ) -> None:
        self.registry = registry
        self.job_ctx = job_ctx
        self.session_factory = session_factory
        self.judge_context = _JudgeContext(self)
        # node_path -> the final, already-persisted report obtained for it
        # this run. Doubles as the "was this node evaluated" record the
        # end-of-run skipped sweep diffs the document's static tree against.
        self.evaluated: dict[str, NodeReport] = {}

    def build_handle(self, node: CourtNode, parent_path: str | None) -> _NodeHandle:
        return _NodeHandle(node, parent_path, self)

    def plugin_version(self, node: CourtNode) -> str:
        if node.kind == "expert":
            loaded = self.registry.experts.get(node.plugin)
            return loaded.plugin.version if loaded is not None else "unknown"
        judge = self.registry.judges.get(node.plugin)
        return judge.version if judge is not None else "unknown"

    # -- top-level per-node dispatch -------------------------------------

    async def evaluate_node(
        self, node: CourtNode, parent_path: str | None, scope: CandidateScope | None = None
    ) -> NodeReport:
        start = time.monotonic()
        if node.kind == "expert":
            report, meta = await self._run_expert(node, scope)
        else:
            report, meta = await self._run_judge(node, parent_path)
        duration = time.monotonic() - start

        stamped = report.model_copy(
            update={
                "node_path": node.node_path,
                "label": node.label,
                "stats": report.stats.model_copy(update={"duration_s": duration}),
            }
        )
        self._persist(stamped, node, parent_path, **meta)
        self.evaluated[node.node_path] = stamped
        return stamped

    # -- expert leaves -----------------------------------------------------

    def _expert_fingerprint(
        self,
        plugin_name: str,
        plugin_version: str,
        node_config_fp: str,
        scope: CandidateScope | None = None,
    ) -> str:
        series_ctx = self.job_ctx.series_ctx
        series_digest = _hash_json(
            {
                "title": series_ctx.series.get("title"),
                "episodes": [
                    {field: doc.get(field) for field in _EXPERT_DOC_FIELDS}
                    for doc in series_ctx.episodes
                ],
            }
        )
        payload = {
            "plugin_name": plugin_name,
            "plugin_version": plugin_version,
            "node_config_fingerprint": node_config_fp,
            "asset_fingerprints": self.job_ctx.asset_fingerprints,
            "claimed": self.job_ctx.claimed.model_dump(mode="json"),
            "series_digest": series_digest,
        }
        if scope is not None:
            payload["scope"] = scope.canonical()
        return _hash_json(payload)

    def _lookup_cache(self, plugin_name: str, fp: str) -> PluginResult | None:
        with self.session_factory() as session:
            row = session.execute(
                select(PluginResultRow)
                .where(
                    PluginResultRow.job_id == self.job_ctx.job_id,
                    PluginResultRow.plugin_name == plugin_name,
                    PluginResultRow.input_fingerprint == fp,
                    PluginResultRow.status == "ok",
                )
                .order_by(PluginResultRow.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
        if row is None:
            return None
        return PluginResult(
            status=row.status,
            reason=row.reason,
            candidates=[Candidate.model_validate(c) for c in row.candidates],
        )

    def _score_candidates(self, result: PluginResult) -> list[CandidateScore]:
        """Key each candidate at the leaf boundary and apply the claimed-key
        rule: every candidate keying to the claimed key is flagged
        `evidence["claimed"] = True`; if none do, a derived 0.0 claimed-key
        candidate is appended (ported from `aggregate()`'s
        `per_plugin.setdefault(claimed_key, 0.0)`)."""
        claimed_ns = InSeriesCandidate(episode_ids=frozenset(self.job_ctx.claimed.episode_ids))
        claimed_ck = candidate_key(claimed_ns)
        scores: list[CandidateScore] = []
        saw_claimed = False
        for cand in result.candidates:
            norm = candidate_key_from_ident(cand.ident)
            evidence = dict(cand.evidence)
            if candidate_key(norm) == claimed_ck:
                evidence["claimed"] = True
                saw_claimed = True
            scores.append(CandidateScore(key=norm, confidence=cand.confidence, evidence=evidence))
        if not saw_claimed:
            scores.append(
                CandidateScore(key=claimed_ns, confidence=0.0, derived=True, evidence={"claimed": True})
            )
        return scores

    async def _run_expert(
        self, node: CourtNode, scope: CandidateScope | None = None
    ) -> tuple[NodeReport, dict[str, Any]]:
        node_config_fp = _hash_json(node.config)
        loaded = self.registry.experts.get(node.plugin)
        if loaded is None:
            report = NodeReport(
                node_path="", plugin=node.plugin, kind="expert", status="error",
                reason=f"unknown expert {node.plugin!r}", stats=NodeStats(cached=False),
            )
            return report, {
                "plugin_version": "unknown", "input_fingerprint": node_config_fp,
                "node_config_fingerprint": node_config_fp, "raw_candidates": None,
            }

        plugin_cls = type(loaded.plugin)
        try:
            config_model = plugin_cls.config_model
            config = config_model(**node.config) if config_model is not None else None
            plugin: IdentifierPlugin = plugin_cls(config=config) if config_model is not None else plugin_cls()
        except Exception as exc:
            logger.exception("invalid config for expert %r at %s", node.plugin, node.node_path)
            report = NodeReport(
                node_path="", plugin=node.plugin, kind="expert", status="error",
                reason=f"invalid config for expert {node.plugin!r}: {exc}",
                stats=NodeStats(cached=False),
            )
            return report, {
                "plugin_version": loaded.plugin.version, "input_fingerprint": node_config_fp,
                "node_config_fingerprint": node_config_fp, "raw_candidates": None,
            }

        if scope is not None and not plugin_cls.accepts_scope:
            report = NodeReport(
                node_path="", plugin=node.plugin, kind="expert", status="error",
                reason=f"expert {node.plugin!r} does not accept a scope",
                stats=NodeStats(cached=False),
            )
            return report, {
                "plugin_version": plugin.version, "input_fingerprint": node_config_fp,
                "node_config_fingerprint": node_config_fp, "raw_candidates": None,
            }

        fp = self._expert_fingerprint(plugin.name, plugin.version, node_config_fp, scope)
        cached_result = self._lookup_cache(plugin.name, fp)
        served_from_cache = cached_result is not None
        if cached_result is not None:
            result = cached_result
        else:
            try:
                args = (self.job_ctx.claimed, self.job_ctx.assets, self.job_ctx.series_ctx)
                if plugin_cls.accepts_scope:
                    result = await plugin.identify(*args, scope=scope)  # type: ignore[call-arg]
                else:
                    result = await plugin.identify(*args)
            except Exception as exc:  # identify() must never raise, but don't trust it
                logger.exception("expert %s raised during identify", plugin.name)
                result = PluginResult(status="error", reason=f"plugin raised: {exc!r}")

        candidates = self._score_candidates(result) if result.status == "ok" else []
        report = NodeReport(
            node_path="", plugin=plugin.name, kind="expert", status=result.status,
            candidates=candidates, reason=result.reason,
            stats=NodeStats(cached=served_from_cache),
            evidence={"scope": scope.canonical()} if scope is not None else {},
        )
        return report, {
            "plugin_version": plugin.version, "input_fingerprint": fp,
            "node_config_fingerprint": node_config_fp, "raw_candidates": result.candidates,
        }

    # -- judges --------------------------------------------------------------

    async def _run_judge(
        self, node: CourtNode, parent_path: str | None
    ) -> tuple[NodeReport, dict[str, Any]]:
        node_config_fp = _hash_json(node.config)
        judge = self.registry.judges.get(node.plugin)
        if judge is None:
            report = NodeReport(
                node_path="", plugin=node.plugin, kind="judge", status="error",
                reason=f"unknown judge {node.plugin!r}",
            )
            return report, {
                "plugin_version": "unknown", "input_fingerprint": node_config_fp,
                "node_config_fingerprint": node_config_fp, "raw_candidates": None,
            }

        try:
            config = type(judge).config_model(**node.config)
        except Exception as exc:
            logger.exception("invalid config for judge %r at %s", node.plugin, node.node_path)
            report = NodeReport(
                node_path="", plugin=judge.name, kind="judge", status="error",
                reason=f"invalid config for judge {node.plugin!r}: {exc}",
            )
            return report, {
                "plugin_version": judge.version, "input_fingerprint": node_config_fp,
                "node_config_fingerprint": node_config_fp, "raw_candidates": None,
            }

        handles = [self.build_handle(child, node.node_path) for child in node.hears]
        if not judge.order_sensitive:
            for handle in handles:
                handle.start()

        try:
            report = await judge.weigh(handles, config, self.judge_context)
        except Exception as exc:  # weigh() must never raise, but don't trust it
            logger.exception("judge %s raised during weigh", judge.name)
            report = NodeReport(
                node_path="", plugin=judge.name, kind="judge", status="error",
                reason=f"judge raised: {exc!r}",
            )

        # Whatever weigh() did or didn't await, make sure every eagerly
        # started child has actually finished (and thus persisted) before
        # this judge's own row is written.
        await asyncio.gather(*(handle.finish() for handle in handles), return_exceptions=True)

        if judge.pure:
            unevaluated = [handle.node.node_path for handle in handles if not handle.started]
            if unevaluated:
                detail = f"{judge.name} at {node.node_path} did not evaluate {unevaluated}"
                logger.error("purity violation: %s", detail)
                report = NodeReport(
                    node_path="", plugin=judge.name, kind="judge", status="error",
                    reason=f"purity violation: {detail}",
                )

        return report, {
            "plugin_version": judge.version, "input_fingerprint": node_config_fp,
            "node_config_fingerprint": node_config_fp, "raw_candidates": None,
        }

    # -- skipped sweep ---------------------------------------------------

    def stamp_skipped(self, node: CourtNode, parent_path: str | None) -> None:
        """Walk the document's full static tree; any node_path this run
        never evaluated gets a `skipped` report, persisted and recorded.
        Recurses regardless of whether `node` itself was evaluated, since a
        node that DID run may still have order-sensitive children it never
        reached."""
        if node.node_path not in self.evaluated:
            report = NodeReport(
                node_path=node.node_path, plugin=node.plugin, kind=node.kind, status="skipped",
            )
            node_config_fp = _hash_json(node.config)
            self._persist(
                report, node, parent_path,
                plugin_version=self.plugin_version(node),
                input_fingerprint=node_config_fp,
                node_config_fingerprint=node_config_fp,
                raw_candidates=None,
            )
            self.evaluated[node.node_path] = report
        for child in node.hears:
            self.stamp_skipped(child, node.node_path)

    # -- persistence -------------------------------------------------------

    def _persist(
        self,
        report: NodeReport,
        node: CourtNode,
        parent_path: str | None,
        *,
        plugin_version: str,
        input_fingerprint: str,
        node_config_fingerprint: str,
        raw_candidates: list[Candidate] | None,
    ) -> None:
        if raw_candidates is not None:
            candidates_json = [c.model_dump(mode="json") for c in raw_candidates]
            # Pre-existing duplication, acknowledged not fixed here: this
            # re-derives what _score_candidates() already computed for
            # report.candidates -- change both together if the keying
            # semantics ever change.
            normalized_json = [
                candidate_key_from_ident(c.ident).model_dump(mode="json")
                for c in raw_candidates
            ]
        else:
            candidates_json = [c.model_dump(mode="json") for c in report.candidates]
            normalized_json = []

        with self.session_factory() as session:
            row = PluginResultRow(
                job_id=self.job_ctx.job_id,
                plugin_name=report.plugin,
                plugin_version=plugin_version,
                status=report.status,
                reason=report.reason,
                candidates=candidates_json,
                normalized=normalized_json,
                input_fingerprint=input_fingerprint,
                node_path=report.node_path,
                node_config_fingerprint=node_config_fingerprint,
                node_label=node.label,
                parent_path=parent_path,
                duration_s=report.stats.duration_s,
                tokens_in=report.stats.tokens_in,
                tokens_out=report.stats.tokens_out,
                cost=report.stats.cost,
                provider=report.stats.provider,
                model=report.stats.model,
            )
            session.add(row)
            session.commit()
