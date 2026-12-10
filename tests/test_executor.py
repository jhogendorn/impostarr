"""Tests for `impostarr.dag.executor.run_court`: handles, expert-leaf
evaluation (candidate keying + claimed-key rule), caching, persistence, node_path
stamping, concurrency, skipped-stamping, purity verification, timing, and
defensive fail-safety around a raising judge.

Fake experts/judges stand in for real plugins; sqlite via the same
`session_factory` construction `tests/test_pipeline.py` uses (`init_db` +
`make_session_factory`), with a minimal `Instance`/`File`/`Job` row set for
the FK-enforced `plugin_results.job_id` column.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from impostarr.config import Settings
from impostarr.dag.document import CourtDocument, CourtNode
from impostarr.dag.executor import JobContext, run_court
from impostarr.dag.loader import Registry
from impostarr.dag.report import NodeReport
from impostarr.db import init_db, make_session_factory
from impostarr.models import File, Instance, Job
from impostarr.models import PluginResult as PluginResultRow
from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    CandidateScope,
    ClaimedIdent,
    ExternalIds,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.judge import ChildHandle, JudgeContext, JudgePlugin
from impostarr.plugins.loader import LoadedPlugin
from tests.plugins.conftest import maparr_episode, maparr_show

CALL_LOG: list[str] = []


@pytest.fixture(autouse=True)
def _reset_call_log():
    CALL_LOG.clear()
    yield
    CALL_LOG.clear()


# -- fixtures / helpers -------------------------------------------------


@pytest.fixture
def session_factory(tmp_path):
    settings = Settings(state_dir=tmp_path / "state")
    engine = init_db(settings)
    return make_session_factory(engine)


def make_job(session_factory) -> int:
    with session_factory() as session:
        instance = Instance(name="main", url="http://sonarr.test:8989")
        session.add(instance)
        session.flush()
        file = File(
            instance_id=instance.id,
            sonarr_path="/tv/Show/S01E01.mkv",
            local_path="/media/Show/S01E01.mkv",
            size=1,
            content_hash="abc123",
            series_id=1,
            episode_ids=[100],
            episode_file_id=1,
            quality={"quality": {"id": 7}},
            languages=[{"id": 1}],
        )
        session.add(file)
        session.flush()
        job = Job(file_id=file.id, status="active")
        session.add(job)
        session.commit()
        return job.id


def make_job_ctx(job_id: int, **overrides: Any) -> JobContext:
    defaults: dict[str, Any] = {
        "job_id": job_id,
        "assets": AssetBundle(),
        "claimed": ClaimedIdent(show=1, episode_ids=[100]),
        "series_ctx": SeriesContext(
            series=maparr_show(),
            episodes=[maparr_episode(100, 1, 1), maparr_episode(200, 1, 2)],
        ),
        "asset_fingerprints": {"probe": "fp-probe"},
    }
    defaults.update(overrides)
    return JobContext(**defaults)


def rows_for(session_factory, job_id: int) -> list[PluginResultRow]:
    with session_factory() as session:
        return list(
            session.execute(
                select(PluginResultRow).where(PluginResultRow.job_id == job_id)
            ).scalars()
        )


def _node(
    node_path: str,
    kind: str,
    plugin: str,
    *,
    config: dict[str, Any] | None = None,
    label: str | None = None,
    hears: list[CourtNode] | None = None,
) -> CourtNode:
    return CourtNode(
        node_path=node_path, kind=kind, plugin=plugin,
        config=config or {}, label=label, hears=hears or [],
    )


# -- fakes ----------------------------------------------------------------


class FakeExpertConfig(BaseModel):
    # `tag`, not `label`: this is a call-tracking marker for CALL_LOG, distinct
    # from the real document `label:` concept (`CourtNode.label` /
    # `NodeReport.label`) -- the earlier name collision here is exactly what
    # let the label-stamping bug (behaviour: label must be stamped in
    # evaluate_node's model_copy) slip past these tests.
    tag: str = "expert"
    confidence: float = 0.9
    status: str = "ok"
    # Whether the candidate ident names the claimed episode id (100) or the
    # other one (200) -- the input to the executor's claimed-key rule.
    names_claimed: bool = True
    delay: float = 0.0
    raises: bool = False


class FakeExpert(IdentifierPlugin):
    name = "fake-expert"
    version = "1.0.0"
    config_model = FakeExpertConfig

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        cfg = self.config if isinstance(self.config, FakeExpertConfig) else FakeExpertConfig()
        CALL_LOG.append(cfg.tag)
        if cfg.delay:
            await asyncio.sleep(cfg.delay)
        if cfg.raises:
            raise RuntimeError("expert boom")
        if cfg.status != "ok":
            return PluginResult(status=cfg.status, reason="fake")
        episode_id = 100 if cfg.names_claimed else 200
        ident = CandidateIdent(series="claimed", episode_ids=[episode_id])
        return PluginResult(
            status="ok",
            candidates=[Candidate(confidence=cfg.confidence, ident=ident)],
        )


class FakeJudgeConfig(BaseModel):
    pass


class GatherJudge(JudgePlugin):
    """Non-`order_sensitive`, `pure`: hears every child concurrently via
    `asyncio.gather`, exactly as `impostarr_judge_linear`/`logodds` do."""

    name = "gather-two"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = FakeJudgeConfig

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        del ctx
        reports = list(await asyncio.gather(*(h.evaluate() for h in children)))
        ok = [r for r in reports if r.status == "ok"]
        return NodeReport(
            node_path="", plugin=self.name, kind="judge",
            status="ok" if ok else "abstain", children=reports,
        )


def _registry(judges: dict[str, JudgePlugin]) -> Registry:
    experts = [LoadedPlugin(plugin=FakeExpert(), config=None)]
    return Registry(experts={e.plugin.name: e for e in experts}, judges=judges)


# -- behaviour 1: handles -------------------------------------------------


class ContextProbeJudge(JudgePlugin):
    name = "context-probe"
    version = "1.0.0"
    pure = True
    order_sensitive = False
    config_model = FakeJudgeConfig
    captured: ClassVar[dict[str, Any]] = {}

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        reports = list(await asyncio.gather(*(h.evaluate() for h in children)))
        try:
            ctx.resolve_judge("does-not-exist")
            ContextProbeJudge.captured["resolve_raised"] = False
        except KeyError:
            ContextProbeJudge.captured["resolve_raised"] = True

        before = len(CALL_LOG)
        wrapped = ctx.handle_for(reports[0])
        replay = await wrapped.evaluate()
        ContextProbeJudge.captured["replay_is_same_object"] = replay is reports[0]
        ContextProbeJudge.captured["replay_did_not_reexecute"] = len(CALL_LOG) == before

        return NodeReport(
            node_path="", plugin=self.name, kind="judge", status="ok", children=reports,
        )


async def test_judge_context_resolve_and_handle_for(session_factory):
    job_id = make_job(session_factory)
    doc_root = _node(
        "court[0]", "judge", "context-probe",
        hears=[_node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "e0"})],
    )
    registry = _registry({"context-probe": ContextProbeJudge()})
    from impostarr.dag.document import CourtDocument

    doc = CourtDocument(name="test", root=doc_root)
    await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    assert ContextProbeJudge.captured["resolve_raised"] is True
    assert ContextProbeJudge.captured["replay_is_same_object"] is True
    assert ContextProbeJudge.captured["replay_did_not_reexecute"] is True


# -- behaviour 2: expert leaf evaluation, claimed-key rule, node_path -----


async def test_expert_leaf_keys_candidates_and_flags_claimed(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "expert", "fake-expert",
            config={"tag": "solo", "confidence": 0.77, "names_claimed": True},
        ),
    )
    report = await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    assert report.status == "ok"
    assert report.node_path == "court[0]"
    assert not hasattr(report, "parent_path")  # persistence-only; not a NodeReport field
    assert len(report.candidates) == 1
    cand = report.candidates[0]
    assert cand.confidence == 0.77
    assert cand.derived is False
    assert cand.evidence.get("claimed") is True
    assert cand.key.episode_ids == frozenset({100})


async def test_expert_leaf_claimed_key_rule_derives_zero_when_no_match(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "expert", "fake-expert",
            config={"tag": "disputer", "confidence": 0.9, "names_claimed": False},
        ),
    )
    report = await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    assert report.status == "ok"
    assert len(report.candidates) == 2
    by_claimed = {c.derived: c for c in report.candidates}
    asserted = by_claimed[False]
    derived = by_claimed[True]
    assert asserted.key.episode_ids == frozenset({200})
    assert asserted.evidence.get("claimed") is None
    assert derived.key.episode_ids == frozenset({100})
    assert derived.confidence == 0.0
    assert derived.evidence.get("claimed") is True


# -- regression: no phantom attributes; report round-trips losslessly -----


async def test_stamped_report_round_trips_losslessly(session_factory):
    """`NodeReport` declares no `parent_path` field -- parent linkage is
    persistence-only (see the executor module docstring). Pinning that a
    stamped report's `model_dump()` round-trips through
    `model_validate()` with an identical dump proves the executor never
    smuggles an undeclared attribute (`parent_path` or otherwise) into the
    tree via `model_copy(update=...)`, at any depth."""
    from impostarr.dag.document import CourtDocument
    from impostarr.dag.report import NodeReport

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "gather-two",
            hears=[
                _node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "c0"}),
                _node("court[0].hears[1]", "expert", "fake-expert", config={"tag": "c1"}),
            ],
        ),
    )
    registry = _registry({"gather-two": GatherJudge()})
    report = await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    dumped = report.model_dump(mode="json")
    round_tripped = NodeReport.model_validate(dumped)
    assert round_tripped.model_dump(mode="json") == dumped


async def test_normalized_column_holds_the_key_derived_from_the_ident(session_factory):
    """The `normalized` JSON keeps its pre-contract-v2 `{kind, episode_ids}`
    shape -- what changed is where it comes from (the candidate's own ident,
    not a lookup against a Sonarr episode list)."""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "expert", "fake-expert",
            config={"tag": "normalized-shape", "names_claimed": False},
        ),
    )
    await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    with session_factory() as session:
        [row] = session.execute(select(PluginResultRow)).scalars().all()
    assert row.normalized == [{"kind": "in_series", "episode_ids": [200]}]


async def test_cross_series_and_junk_candidates_key_from_the_ident_alone(session_factory):
    """No episode list is consulted: a cross-series ident keys to its show
    ids, a `None` ident to junk, and the claimed key is still derived."""
    from impostarr.dag.document import CourtDocument

    class MixedExpert(IdentifierPlugin):
        name = "mixed-expert"
        version = "1.0.0"
        contract_version = 2
        config_model = None

        async def identify(self, claimed, assets, ctx):
            return PluginResult(
                status="ok",
                candidates=[
                    Candidate(
                        confidence=0.5,
                        ident=CandidateIdent(series=ExternalIds(tvdb=99)),
                    ),
                    Candidate(confidence=0.1, ident=None),
                    Candidate(
                        confidence=0.8,
                        ident=CandidateIdent(series="claimed", episode_ids=[100]),
                    ),
                ],
            )

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test", root=_node("court[0]", "expert", "mixed-expert"),
    )
    registry = Registry(
        experts={"mixed-expert": LoadedPlugin(plugin=MixedExpert(), config=None)}, judges={}
    )
    report = await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    kinds = [c.key.kind for c in report.candidates]
    assert kinds == ["cross_series", "junk", "in_series"]
    assert report.candidates[0].key.external_ids == {"tvdb": 99}
    assert report.candidates[2].evidence.get("claimed") is True


@pytest.mark.parametrize(
    "edit, reruns",
    [
        ({"title": "Corrected title"}, True),
        ({"synopsis": "Rewritten upstream."}, True),
        ({"alt": {"tvdb": {"id": 1, "season": 9, "episode": 9}}}, True),
        ({"resources": {"subtitles": {"addic7ed": {"en": "https://x"}}}}, True),
        ({"air_date": "1999-01-01"}, False),
    ],
    ids=["title", "synopsis", "alt", "resources", "unread-field"],
)
async def test_series_digest_tracks_the_document_fields_experts_read(
    session_factory, edit, reruns
):
    """An operator correcting a maparr document and requeueing the job
    must get a fresh expert run, not the cached rows from the old
    documents; a field no expert reads must not invalidate them."""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node("court[0]", "expert", "fake-expert", config={"tag": "digest"}),
    )

    await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    edited = SeriesContext(
        series=maparr_show(),
        episodes=[maparr_episode(100, 1, 1, **edit), maparr_episode(200, 1, 2)],
    )
    await run_court(doc, _registry({}), make_job_ctx(job_id, series_ctx=edited), session_factory)
    assert CALL_LOG.count("digest") == (2 if reruns else 1)


async def test_series_digest_tracks_membership_and_ignores_key_order(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node("court[0]", "expert", "fake-expert", config={"tag": "digest"}),
    )

    await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    reordered = SeriesContext(
        series=maparr_show(),
        episodes=[
            dict(reversed(maparr_episode(100, 1, 1).items())),
            dict(reversed(maparr_episode(200, 1, 2).items())),
        ],
    )
    await run_court(
        doc, _registry({}), make_job_ctx(job_id, series_ctx=reordered), session_factory
    )
    assert CALL_LOG.count("digest") == 1

    extended = SeriesContext(
        series=maparr_show(),
        episodes=[maparr_episode(100, 1, 1), maparr_episode(200, 1, 2), maparr_episode(300, 1, 3)],
    )
    await run_court(
        doc, _registry({}), make_job_ctx(job_id, series_ctx=extended), session_factory
    )
    assert CALL_LOG.count("digest") == 2


# -- behaviour 3: caching --------------------------------------------------


async def test_expert_result_cached_across_runs(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node("court[0]", "expert", "fake-expert", config={"tag": "cacheme"}),
    )
    ctx = make_job_ctx(job_id)

    report1 = await run_court(doc, _registry({}), ctx, session_factory)
    report2 = await run_court(doc, _registry({}), ctx, session_factory)

    assert CALL_LOG.count("cacheme") == 1  # identify() only ran once
    assert report1.status == report2.status == "ok"
    assert report1.candidates[0].confidence == report2.candidates[0].confidence


async def test_expert_result_cached_candidates_match_exactly(session_factory):
    """A cache hit reconstructs the raw `PluginResult` and re-derives
    `CandidateScore`s from it (keying + the claimed-key rule run fresh
    every time, see the module docstring) -- this pins that the *whole*
    per-candidate shape survives a cache hit unchanged, not just status and
    the first candidate's confidence: confidence, `derived`,
    `evidence["claimed"]`, and `key` for every candidate, including the
    executor-derived claimed-key one."""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "expert", "fake-expert",
            config={"tag": "cache-candidates", "confidence": 0.63, "names_claimed": False},
        ),
    )
    ctx = make_job_ctx(job_id)

    report1 = await run_court(doc, _registry({}), ctx, session_factory)
    report2 = await run_court(doc, _registry({}), ctx, session_factory)

    assert CALL_LOG.count("cache-candidates") == 1  # identify() only ran once
    assert len(report1.candidates) == len(report2.candidates) == 2
    for c1, c2 in zip(report1.candidates, report2.candidates, strict=True):
        assert c1.confidence == c2.confidence
        assert c1.derived == c2.derived
        assert c1.evidence.get("claimed") == c2.evidence.get("claimed")
        assert c1.key == c2.key


async def test_expert_result_not_cached_when_config_differs(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    ctx = make_job_ctx(job_id)

    doc_a = CourtDocument(
        name="a", root=_node("court[0]", "expert", "fake-expert", config={"tag": "variant"}),
    )
    doc_b = CourtDocument(
        name="b",
        root=_node(
            "court[0]", "expert", "fake-expert",
            config={"tag": "variant", "confidence": 0.42},
        ),
    )

    await run_court(doc_a, _registry({}), ctx, session_factory)
    await run_court(doc_b, _registry({}), ctx, session_factory)

    assert CALL_LOG.count("variant") == 2  # different config -> different fingerprint -> re-run


async def test_expert_report_marks_cache_hit_vs_fresh_execution(session_factory):
    """`stats.cached` is the evaluate-harness scorecard's signal for
    computed-this-run vs cache-served. An expert report always carries an
    explicit bool (`False` on the fresh first run, `True` once
    `_lookup_cache` serves it); `GatherJudge` here builds a fresh
    `NodeReport` without setting `stats`, so its own report stays at
    `NodeStats`' default (`None`) rather than claiming a cache status of
    its own. (`fallback`/`tier`'s passthrough of an inherited `cached` is
    not exercised by this test -- see the executor module docstring.)"""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "gather-two",
            hears=[_node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "markme"})],
        ),
    )
    registry = _registry({"gather-two": GatherJudge()})
    ctx = make_job_ctx(job_id)

    report1 = await run_court(doc, registry, ctx, session_factory)
    report2 = await run_court(doc, registry, ctx, session_factory)

    assert CALL_LOG.count("markme") == 1  # identify() only ran once -- the run stats.cached=True claims
    assert report1.children[0].stats.cached is False
    assert report2.children[0].stats.cached is True
    assert report1.stats.cached is None
    assert report2.stats.cached is None


async def test_abstain_result_not_cached(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    ctx = make_job_ctx(job_id)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "expert", "fake-expert", config={"tag": "flaky", "status": "abstain"},
        ),
    )

    await run_court(doc, _registry({}), ctx, session_factory)
    await run_court(doc, _registry({}), ctx, session_factory)

    assert CALL_LOG.count("flaky") == 2  # abstain is never reused, per CLAUDE.md invariant


# -- behaviour 4: persistence ----------------------------------------------


async def test_persists_one_row_per_node_report(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "gather-two",
            hears=[
                _node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "c0"}),
                _node("court[0].hears[1]", "expert", "fake-expert", config={"tag": "c1"}),
            ],
        ),
    )
    registry = _registry({"gather-two": GatherJudge()})
    await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    rows = rows_for(session_factory, job_id)
    by_path = {r.node_path: r for r in rows}
    assert set(by_path) == {"court[0]", "court[0].hears[0]", "court[0].hears[1]"}

    root_row = by_path["court[0]"]
    assert root_row.parent_path is None
    assert root_row.plugin_name == "gather-two"
    assert root_row.duration_s is not None
    assert root_row.node_config_fingerprint is not None

    child_row = by_path["court[0].hears[0]"]
    assert child_row.parent_path == "court[0]"
    assert child_row.plugin_name == "fake-expert"
    assert child_row.node_label is None
    assert child_row.duration_s is not None


async def test_cache_hit_still_persists_a_new_row(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node("court[0]", "expert", "fake-expert", config={"tag": "twice"}),
    )
    ctx = make_job_ctx(job_id)

    await run_court(doc, _registry({}), ctx, session_factory)
    await run_court(doc, _registry({}), ctx, session_factory)

    rows = rows_for(session_factory, job_id)
    assert len(rows) == 2
    assert all(r.status == "ok" for r in rows)


# -- behaviour 5: label stamping --------------------------------------------


async def test_label_stamped_on_report_and_persisted_row(session_factory):
    """`label` is a declared `NodeReport` field (`dag/report.py`), exactly
    like `node_path` -- `evaluate_node`'s `model_copy(update=...)` must set
    it from the document's `CourtNode.label`, same as it does for
    `node_path`/`stats`, or the serialized tree Task 10 attaches to
    verdicts would carry no labels while the DB rows do (they already get
    `node_label` from the `CourtNode` passed to `_persist`, independent of
    this)."""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "gather-two",
            hears=[
                _node(
                    "court[0].hears[0]", "expert", "fake-expert",
                    config={"tag": "c0"}, label="free experts",
                ),
                _node("court[0].hears[1]", "expert", "fake-expert", config={"tag": "c1"}),
            ],
        ),
    )
    registry = _registry({"gather-two": GatherJudge()})
    report = await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    labeled_child = next(c for c in report.children if c.node_path == "court[0].hears[0]")
    assert labeled_child.label == "free experts"

    rows = rows_for(session_factory, job_id)
    by_path = {r.node_path: r for r in rows}
    assert by_path["court[0].hears[0]"].node_label == "free experts"


# -- behaviour 6: concurrency ------------------------------------------


class StopAfterFirstJudge(JudgePlugin):
    """`order_sensitive`, not `pure`: evaluates only the first child, exactly
    like `impostarr_judge_fallback`/`impostarr_judge_tier` may."""

    name = "stop-after-first"
    version = "1.0.0"
    pure = False
    order_sensitive = True
    config_model = FakeJudgeConfig

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        del ctx
        if not children:
            return NodeReport(node_path="", plugin=self.name, kind="judge", status="abstain", reason="none")
        report0 = await children[0].evaluate()
        return NodeReport(node_path="", plugin=self.name, kind="judge", status=report0.status, children=[report0])


async def test_order_sensitive_judge_never_runs_unheard_child(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "stop-after-first",
            hears=[
                _node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "first"}),
                _node("court[0].hears[1]", "expert", "fake-expert", config={"tag": "second"}),
            ],
        ),
    )
    registry = _registry({"stop-after-first": StopAfterFirstJudge()})
    await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    assert CALL_LOG == ["first"]  # "second" never ran


async def test_non_order_sensitive_children_evaluate_concurrently(session_factory):
    import time as time_mod

    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "gather-two",
            hears=[
                _node(
                    "court[0].hears[0]", "expert", "fake-expert",
                    config={"tag": "slow0", "delay": 0.15},
                ),
                _node(
                    "court[0].hears[1]", "expert", "fake-expert",
                    config={"tag": "slow1", "delay": 0.15},
                ),
            ],
        ),
    )
    registry = _registry({"gather-two": GatherJudge()})
    start = time_mod.monotonic()
    await run_court(doc, registry, make_job_ctx(job_id), session_factory)
    elapsed = time_mod.monotonic() - start

    assert elapsed < 0.25  # well under the 0.3s two sequential 0.15s calls would take


# -- behaviour 7: skipped --------------------------------------------------


async def test_unreached_children_stamped_skipped(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "stop-after-first",
            hears=[
                _node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "first"}),
                _node(
                    "court[0].hears[1]", "judge", "gather-two",
                    hears=[
                        _node("court[0].hears[1].hears[0]", "expert", "fake-expert", config={"tag": "nested0"}),
                        _node("court[0].hears[1].hears[1]", "expert", "fake-expert", config={"tag": "nested1"}),
                    ],
                ),
            ],
        ),
    )
    registry = _registry({"stop-after-first": StopAfterFirstJudge(), "gather-two": GatherJudge()})
    await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    rows = rows_for(session_factory, job_id)
    by_path = {r.node_path: r for r in rows}
    assert by_path["court[0].hears[1]"].status == "skipped"
    assert by_path["court[0].hears[1]"].parent_path == "court[0]"
    assert by_path["court[0].hears[1].hears[0]"].status == "skipped"
    assert by_path["court[0].hears[1].hears[0]"].parent_path == "court[0].hears[1]"
    assert by_path["court[0].hears[1].hears[1]"].status == "skipped"
    assert "nested0" not in CALL_LOG
    assert "nested1" not in CALL_LOG


# -- behaviour 8: purity verification --------------------------------------


class LyingPureJudge(JudgePlugin):
    """`pure = True` AND `order_sensitive = True` -- an unusual combo used
    only to prove the purity check: lazy children (order_sensitive) mean
    the executor won't force-evaluate them, so a judge that both promises
    purity and skips a child is a genuine, catchable violation."""

    name = "lying-pure"
    version = "1.0.0"
    pure = True
    order_sensitive = True
    config_model = FakeJudgeConfig

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        del ctx
        if children:
            await children[0].evaluate()
        return NodeReport(node_path="", plugin=self.name, kind="judge", status="ok")


async def test_purity_violation_replaces_report_with_error(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "lying-pure",
            hears=[
                _node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "heard"}),
                _node("court[0].hears[1]", "expert", "fake-expert", config={"tag": "unheard"}),
            ],
        ),
    )
    registry = _registry({"lying-pure": LyingPureJudge()})
    report = await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    assert report.status == "error"
    assert "purity violation" in (report.reason or "")
    assert "unheard" not in CALL_LOG


# -- behaviour 9: timing ----------------------------------------------------


async def test_duration_stamped_on_evaluated_nodes(session_factory):
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node("court[0]", "expert", "fake-expert", config={"tag": "timed"}),
    )
    report = await run_court(doc, _registry({}), make_job_ctx(job_id), session_factory)

    assert report.stats.duration_s is not None
    assert report.stats.duration_s >= 0.0


# -- behaviour 11: weigh() raising is caught defensively --------------------


class RaisingJudge(JudgePlugin):
    name = "raising"
    version = "1.0.0"
    pure = False
    order_sensitive = False
    config_model = FakeJudgeConfig

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        del children, config, ctx
        raise RuntimeError("judge boom")


async def test_raising_judge_becomes_error_report_and_run_continues(session_factory):
    """`RaisingJudge` is `order_sensitive = False`, so its child is eagerly
    started (`asyncio.create_task`) before `weigh()` is even called -- and
    `weigh()` here raises immediately without touching `children` at all.
    Pin that the eager sibling still evaluates and persists regardless: the
    executor's post-`weigh()` `asyncio.gather(*(h.finish() ...))` must run
    even down the exception path, not skip it."""
    from impostarr.dag.document import CourtDocument

    job_id = make_job(session_factory)
    doc = CourtDocument(
        name="test",
        root=_node(
            "court[0]", "judge", "raising",
            hears=[_node("court[0].hears[0]", "expert", "fake-expert", config={"tag": "sibling"})],
        ),
    )
    registry = _registry({"raising": RaisingJudge()})
    report = await run_court(doc, registry, make_job_ctx(job_id), session_factory)

    assert report.status == "error"
    assert "judge boom" in (report.reason or "")
    assert CALL_LOG == ["sibling"]  # eager sibling still ran despite weigh() raising

    rows = rows_for(session_factory, job_id)
    by_path = {r.node_path: r for r in rows}
    assert by_path["court[0]"].status == "error"
    assert by_path["court[0].hears[0]"].status == "ok"
    assert by_path["court[0].hears[0]"].plugin_name == "fake-expert"


# -- behaviour 10: no dry-run branch anywhere in this module ---------------


def test_executor_module_never_references_dry_run_identifier():
    """The module docstring explains, in prose, why `dry_run` is out of
    scope here -- that mention is expected. What must never appear is
    `dry_run` as an actual identifier (a parameter, attribute, or branch) in
    the code itself, so this walks the AST rather than grepping raw text."""
    import ast
    import inspect

    from impostarr.dag import executor as executor_mod

    tree = ast.parse(inspect.getsource(executor_mod))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    attrs = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    args = {
        arg.arg
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for arg in node.args.args
    }
    assert "dry_run" not in (names | attrs | args)


# -- behaviour 11: the candidate-scope seam --------------------------------

class ScopedExpert(IdentifierPlugin):
    """Accepts a scope; answers 0.7 for every scoped candidate (none of them
    the claim, in these tests) and records each scope it was called with."""

    name = "scoped-expert"
    version = "1.0.0"
    accepts_scope = True
    config_model = FakeExpertConfig
    seen: ClassVar[list[CandidateScope | None]] = []

    async def identify(
        self,
        claimed: ClaimedIdent,
        assets: AssetBundle,
        ctx: SeriesContext,
        *,
        scope: CandidateScope | None = None,
    ) -> PluginResult:
        ScopedExpert.seen.append(scope)
        ids = [sorted(c) for c in scope.candidates] if scope else [[100]]
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(confidence=0.7, ident=CandidateIdent(series="claimed", episode_ids=i))
                for i in ids
            ],
        )


class ScopingJudge(JudgePlugin):
    """Calls `evaluate(scope=...)` on its first child once per entry of
    `scopes` and records what came back; returns the last report's answer."""

    name = "scoping"
    version = "1.0.0"
    pure = False
    order_sensitive = True
    scoped_children = (0,)
    config_model = FakeJudgeConfig
    scopes: ClassVar[list[CandidateScope | None]] = []
    replay: ClassVar[bool] = False
    got: ClassVar[list[NodeReport]] = []

    async def weigh(
        self, children: list[ChildHandle], config: BaseModel, ctx: JudgeContext
    ) -> NodeReport:
        for scope in ScopingJudge.scopes:
            ScopingJudge.got.append(await children[0].evaluate(scope=scope))
        if ScopingJudge.replay:
            handle = ctx.handle_for(ScopingJudge.got[0])
            ScopingJudge.got.append(await handle.evaluate(scope=ScopingJudge.scopes[0]))
        return NodeReport(
            node_path="", plugin=self.name, kind="judge", status="abstain",
            reason="probe", children=ScopingJudge.got[:1],
        )


@pytest.fixture(autouse=True)
def _reset_scoping():
    ScopedExpert.seen = []
    ScopingJudge.scopes = []
    ScopingJudge.replay = False
    ScopingJudge.got = []


def _scoped_registry() -> Registry:
    experts = [
        LoadedPlugin(plugin=FakeExpert(), config=None),
        LoadedPlugin(plugin=ScopedExpert(), config=None),
    ]
    return Registry(
        experts={e.plugin.name: e for e in experts},
        judges={"scoping": ScopingJudge(), "gather-two": GatherJudge()},
    )


def _scoping_doc(child: CourtNode) -> CourtDocument:
    return CourtDocument(name="t", root=_node("court[0]", "judge", "scoping", hears=[child]))


def _scoped_child(plugin: str = "scoped-expert") -> CourtNode:
    return _node("court[0].hears[0]", "expert", plugin)


SCOPE_200 = CandidateScope(candidates=(frozenset({200}),))


async def test_scope_reaches_accepting_expert_and_is_recorded_on_its_report(session_factory):
    job_id = make_job(session_factory)
    ScopingJudge.scopes = [SCOPE_200]
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)

    assert ScopedExpert.seen == [SCOPE_200]
    (report,) = ScopingJudge.got
    assert report.status == "ok"
    assert report.evidence == {"scope": {"candidates": [[200]], "hints": []}}
    # Claimed-key rule unchanged: scoped to a non-claimed candidate, the
    # executor still stamps the derived zero on the claim.
    claimed = [c for c in report.candidates if c.evidence.get("claimed")]
    assert [(c.confidence, c.derived) for c in claimed] == [(0.0, True)]


async def test_unscoped_accepting_expert_gets_no_scope_and_no_scope_evidence(session_factory):
    job_id = make_job(session_factory)
    ScopingJudge.scopes = [None]
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)

    assert ScopedExpert.seen == [None]
    assert ScopingJudge.got[0].evidence == {}


async def test_scope_on_non_accepting_expert_is_an_error_report(session_factory):
    job_id = make_job(session_factory)
    ScopingJudge.scopes = [SCOPE_200]
    await run_court(_scoping_doc(_scoped_child("fake-expert")), _scoped_registry(),
                    make_job_ctx(job_id), session_factory)

    (report,) = ScopingJudge.got
    assert report.status == "error"
    assert "does not accept a scope" in (report.reason or "")
    assert CALL_LOG == []


async def test_scope_on_judge_node_is_an_error_report(session_factory):
    job_id = make_job(session_factory)
    ScopingJudge.scopes = [SCOPE_200]
    child = _node("court[0].hears[0]", "judge", "gather-two",
                  hears=[_node("court[0].hears[0].hears[0]", "expert", "fake-expert")])
    await run_court(_scoping_doc(child), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)

    (report,) = ScopingJudge.got
    assert report.status == "error"
    assert "only to an expert node" in (report.reason or "")
    assert CALL_LOG == []


async def test_second_evaluate_with_a_different_scope_errors_same_scope_replays(
    session_factory,
):
    job_id = make_job(session_factory)
    other = CandidateScope(candidates=(frozenset({300}),))
    ScopingJudge.scopes = [SCOPE_200, SCOPE_200, other, None]
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)

    first, same, different, unscoped = ScopingJudge.got
    assert same is first
    for report in (different, unscoped):
        assert report.status == "error"
        assert report.reason == "node already evaluated under a different scope"
    assert ScopedExpert.seen == [SCOPE_200]
    rows = [r for r in rows_for(session_factory, job_id) if r.node_path == "court[0].hears[0]"]
    assert len(rows) == 1


async def test_report_handle_refuses_a_scope(session_factory):
    job_id = make_job(session_factory)
    ScopingJudge.scopes = [None]
    ScopingJudge.replay = True
    # replay with scopes[0] (None) must pass through verbatim...
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)
    assert ScopingJudge.got[1] is ScopingJudge.got[0]

    # ...and with a scope it must refuse.
    ScopingJudge.got = []
    ScopingJudge.scopes = [SCOPE_200]
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(),
                    make_job_ctx(job_id), session_factory)
    assert ScopingJudge.got[1].status == "error"
    assert "replayed report" in (ScopingJudge.got[1].reason or "")


async def _fingerprint(session_factory, job_id: int, scope: CandidateScope | None) -> str:
    ScopingJudge.scopes = [scope]
    ScopingJudge.got = []
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), make_job_ctx(job_id),
                    session_factory)
    rows = [r for r in rows_for(session_factory, job_id) if r.node_path == "court[0].hears[0]"]
    return max(rows, key=lambda r: r.id).input_fingerprint


async def test_scope_joins_the_fingerprint_in_order(session_factory):
    job_id = make_job(session_factory)
    a, b = frozenset({200}), frozenset({300, 301})
    fps = [
        await _fingerprint(session_factory, job_id, scope)
        for scope in (
            None,
            CandidateScope(candidates=(a, b)),
            CandidateScope(candidates=(b, a)),
            CandidateScope(candidates=(a, b), hints=("x", "y")),
            CandidateScope(candidates=(a, frozenset({301, 300}))),
        )
    ]
    assert len(set(fps[:4])) == 4
    assert fps[4] == fps[1]  # a frozenset is serialised sorted


async def test_same_scope_is_served_from_cache(session_factory):
    job_id = make_job(session_factory)
    ctx = make_job_ctx(job_id)
    ScopingJudge.scopes = [SCOPE_200]
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), ctx, session_factory)
    ScopingJudge.got = []
    await run_court(_scoping_doc(_scoped_child()), _scoped_registry(), ctx, session_factory)

    assert ScopedExpert.seen == [SCOPE_200]
    assert ScopingJudge.got[0].stats.cached is True
    assert ScopingJudge.got[0].evidence["scope"] == {"candidates": [[200]], "hints": []}


def test_candidate_scope_hints_match_candidates():
    with pytest.raises(ValueError):
        CandidateScope(candidates=(frozenset({1}),), hints=("a", "b"))
