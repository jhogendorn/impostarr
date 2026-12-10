from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import BaseModel
from sqlalchemy import select

from impostarr.assets import extract
from impostarr.assets.transcribe import (
    NullTranscriber,
    TranscribeError,
    Transcriber,
    TranscriptResult,
    TranscriptSegment,
)
from impostarr.config import Settings, SonarrInstance, Thresholds, ThrottleConfig, TrashConfig
from impostarr.dag.document import CourtDocument, CourtNode
from impostarr.dag.loader import Registry
from impostarr.dag.report import NodeReport
from impostarr.db import init_db, make_session_factory
from impostarr.jobs import LeaseLost, claim_next, reap_stale, release
from impostarr.maparr import MaparrError, MaparrUnavailable
from impostarr.models import (
    Asset,
    File,
    FrameHash,
    Instance,
    Job,
    PhashCorpusEntry,
    TrashItem,
    Verdict,
)
from impostarr.models import PluginResult as PluginResultRow
from impostarr.pipeline import PipelineDeps, _stage_transcript, process_job
from impostarr.plugins.base import (
    AssetBundle,
    Candidate,
    CandidateIdent,
    ClaimedIdent,
    IdentifierPlugin,
    PluginResult,
    SeriesContext,
)
from impostarr.plugins.loader import LoadedPlugin
from impostarr.sonarr import SonarrClient
from impostarr.worker import WorkerPool, _mint_worker_id
from impostarr_judge_logodds import LogoddsJudge
from tests.plugins.conftest import StubMaparr, maparr_episode, maparr_show

BASE_URL = "http://sonarr.test:8989"
API_URL = f"{BASE_URL}/api/v3"
API_KEY = "test-api-key"
WORKER_ID = "worker-1"
# What `make_maparr` adds to a Sonarr episode id to get maparr's own id for
# the same episode: the two spaces are distinct, and these fixtures keep
# them visibly so.
MAPARR_ID_OFFSET = 9000


# -- fixtures / helpers -----------------------------------------------------


@pytest.fixture
def session_factory(tmp_path):
    settings = Settings(state_dir=tmp_path / "state")
    engine = init_db(settings)
    return make_session_factory(engine)


def make_instance_cfg(tmp_path, **overrides) -> SonarrInstance:
    defaults: dict = {
        "name": "main",
        "url": BASE_URL,
        "api_key": API_KEY,
        "staging_dir": str(tmp_path / "staging"),
    }
    defaults.update(overrides)
    return SonarrInstance(**defaults)


def make_deps(
    session_factory,
    tmp_path,
    plugins: list[FakePlugin],
    *,
    instance_cfg: SonarrInstance | None = None,
    thresholds: Thresholds | None = None,
    transcriber: Transcriber | None = None,
    approval_required: bool = False,
    throttle: ThrottleConfig | None = None,
    maparr: StubMaparr | None = None,
) -> PipelineDeps:
    cfg = instance_cfg or make_instance_cfg(tmp_path)
    settings = Settings(
        state_dir=tmp_path / "state",
        assets_dir=tmp_path / "assets",
        thresholds=thresholds or Thresholds(),
        approval_required=approval_required,
        # Settings.trash defaults to /trash (real, unwritable in tests) —
        # every pipeline test that reaches Remediator.replace needs a
        # trash dir it can actually write to, same as state_dir/assets_dir
        # above.
        trash=TrashConfig(dir=tmp_path / "trash"),
        throttle=throttle or ThrottleConfig(),
    )
    client = SonarrClient(BASE_URL, API_KEY, backoff=(0, 0, 0))
    return PipelineDeps(
        session_factory=session_factory,
        sonarr_client=client,
        settings=settings,
        instance_cfg=cfg,
        court_doc=make_court(plugins),
        registry=Registry(
            experts={"fake-expert": LoadedPlugin(plugin=FakeExpert(), config=None)},
            judges={"logodds": LogoddsJudge()},
        ),
        transcriber=transcriber if transcriber is not None else NullTranscriber(),
        refsubs=None,
        worker_id=WORKER_ID,
        maparr=maparr if maparr is not None else make_maparr(),
    )


def make_maparr(series_id: int = 42, episodes=((555, 1, 2), (556, 1, 3))) -> StubMaparr:
    """StubMaparr for the pipeline tests' fake show. `episodes` names each
    one by its *Sonarr* id; the document's own maparr id is that plus
    `MAPARR_ID_OFFSET`, so the two id spaces never coincide by accident —
    an assertion naming 9555 has watched the translation happen, and one
    naming 555 is about `files.episode_ids` or a Sonarr call."""
    show = maparr_show(
        id=series_id,
        alt={"tvdb": {"id": 1000}, "sonarr": {"main": {"id": series_id}}},
    )
    docs = [
        maparr_episode(
            MAPARR_ID_OFFSET + sonarr_id, season, episode, sonarr_id=sonarr_id, show=series_id
        )
        for sonarr_id, season, episode in episodes
    ]
    return StubMaparr(show, docs)


def make_pending_job(
    session_factory,
    tmp_path,
    *,
    episode_ids: list[int] = (555,),
    series_id: int = 42,
    episode_file_id: int = 9001,
    history_id: int | None = None,
) -> tuple[int, Path]:
    content = b"fake media content"
    local_path = tmp_path / "media" / "Show" / "S01E02.mkv"
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(content)

    with session_factory() as session:
        instance = Instance(name="main", url=BASE_URL)
        session.add(instance)
        session.flush()
        file = File(
            instance_id=instance.id,
            sonarr_path="/tv/Show/S01E02.mkv",
            local_path=str(local_path),
            size=len(content),
            content_hash="abc123",
            series_id=series_id,
            episode_ids=list(episode_ids),
            episode_file_id=episode_file_id,
            quality={"quality": {"id": 7}},
            languages=[{"id": 1}],
            history_id=history_id,
        )
        session.add(file)
        session.flush()
        job = Job(file_id=file.id, status="pending")
        session.add(job)
        session.commit()
        job_id = job.id

    with session_factory() as session:
        claim_next(session, WORKER_ID)

    return job_id, local_path


def reclaim_active(session_factory, job_id: int) -> None:
    """Flip a terminal job back to active + WORKER_ID, bypassing jobs.py, so
    `process_job` can be run a second time in the same test (pipeline
    caching tests only, not exercising the queue state machine itself)."""
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "active"
        job.claimed_by = WORKER_ID
        job.claimed_at = datetime.now(UTC)
        job.heartbeat_at = datetime.now(UTC)
        session.commit()


def get_job(session_factory, job_id: int) -> Job:
    with session_factory() as session:
        return session.get(Job, job_id)


def get_verdicts(session_factory, job_id: int) -> list[Verdict]:
    with session_factory() as session:
        return list(session.execute(select(Verdict).where(Verdict.job_id == job_id)).scalars())


def series_json(series_id=42, tvdb_id=1000):
    return {
        "id": series_id,
        "title": "Show",
        "tvdbId": tvdb_id,
        "tmdbId": None,
        "imdbId": None,
        "titleSlug": "show",
    }


def episode_json(id_, *, season_number=1, episode_number=1):
    return {
        "id": id_,
        "seasonNumber": season_number,
        "episodeNumber": episode_number,
        "episodeFileId": 0,
        "hasFile": True,
    }


def mock_series_and_episodes(series_id, episodes: list[dict]):
    respx.get(f"{API_URL}/series/{series_id}").mock(
        return_value=httpx.Response(200, json=series_json(series_id=series_id))
    )
    respx.get(f"{API_URL}/episode", params={"seriesId": str(series_id)}).mock(
        return_value=httpx.Response(200, json=episodes)
    )


# -- canned extractors (no real ffmpeg) --------------------------------


class ExtractorCounters:
    def __init__(self) -> None:
        self.probe = 0
        self.audio = 0
        self.subs = 0
        self.frames = 0


DURATION_S = 1800.0


def install_fake_extractors(monkeypatch) -> ExtractorCounters:
    counters = ExtractorCounters()

    async def fake_probe(path):
        counters.probe += 1
        return extract.ExtractedAsset(
            type="probe",
            payload={"format": {"duration": str(DURATION_S)}, "streams": []},
            input_fingerprint=extract.fingerprint(path, "probe", ""),
            tool_meta={"ffprobe_version": "test"},
        )

    async def fake_extract_audio(path, out_dir, offset_s=60.0, duration_s=900.0, probe_result=None):
        counters.audio += 1
        params = f"offset={offset_s}:duration={duration_s}"
        fp = extract.fingerprint(path, "extract_audio", params)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "audio.wav"
        out_path.write_bytes(b"wav")
        # Mirrors extract.extract_audio's real start-computation: 0.0 if the
        # (fake) file is shorter than the requested offset, else offset_s.
        start = 0.0 if DURATION_S <= offset_s else offset_s
        return extract.ExtractedAsset(
            type="audio",
            path=str(out_path),
            input_fingerprint=fp,
            tool_meta={"start_s": start, "offset_s": start},
        )

    async def fake_extract_embedded_subs(path, out_dir, probe_result=None):
        counters.subs += 1
        return []

    async def fake_sample_frames(path, out_dir, n=16, probe_result=None):
        counters.frames += 1
        timestamps = [(i + 0.5) / n * DURATION_S for i in range(n)]
        assets = []
        for i, ts in enumerate(timestamps):
            params = f"n={n}:index={i}:ts={ts:.6f}"
            fp = extract.fingerprint(path, "sample_frames", params)
            assets.append(
                extract.ExtractedAsset(
                    type="frames", path=f"{out_dir}/frame{i}.jpg", input_fingerprint=fp,
                    tool_meta={},
                )
            )
        seq = extract.FrameHashSeq(
            timestamps=timestamps, hashes=[f"{i:016x}" for i in range(n)]
        )
        return seq, assets

    monkeypatch.setattr(extract, "probe", fake_probe)
    monkeypatch.setattr(extract, "extract_audio", fake_extract_audio)
    monkeypatch.setattr(extract, "extract_embedded_subs", fake_extract_embedded_subs)
    monkeypatch.setattr(extract, "sample_frames", fake_sample_frames)
    return counters


@pytest.fixture(autouse=True)
def fake_extractors(monkeypatch):
    return install_fake_extractors(monkeypatch)


# -- configurable fake expert --------------------------------------------
#
# The court executor constructs a FRESH expert instance per node evaluation
# (`plugin_cls(config=validated_config)` -- see dag/executor.py's
# `_run_expert`), rather than reusing one long-lived instance the way the
# pre-court `_run_plugin_stage` reused `deps.plugins` entries. So instead of
# one `IdentifierPlugin` subclass per test scenario carrying its own
# `result_fn`/`call_count` state on `self`, there is a single `FakeExpert`
# class (registered once, as "fake-expert", in every test's `Registry`)
# whose behaviour and call count are looked up by a `tag` in its court-node
# `config:` -- `register()` mints a unique tag, stashes the scenario's
# result function under it, and returns a `FakePlugin` handle whose
# `.call_count` reads the shared counter. `make_court()` turns a list of
# `FakePlugin` handles into a `CourtDocument`: a single handle becomes the
# root expert node directly (no judge needed); multiple become children of
# a `logodds` root (matching the interim default court's shape in
# `main.py`), so every existing test's outcome-level expectations (built
# under the old linear/logodds `aggregate()`) still hold.

_BEHAVIORS: dict[str, Callable[..., PluginResult]] = {}
_CALL_COUNTS: dict[str, int] = {}
_tag_counter = itertools.count()


class FakeExpertConfig(BaseModel):
    tag: str


class FakeExpert(IdentifierPlugin):
    name = "fake-expert"
    version = "1.0.0"
    config_model = FakeExpertConfig

    async def identify(
        self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext
    ) -> PluginResult:
        assert isinstance(self.config, FakeExpertConfig)
        tag = self.config.tag
        _CALL_COUNTS[tag] = _CALL_COUNTS.get(tag, 0) + 1
        return _BEHAVIORS[tag](claimed, assets, ctx)


@dataclass
class FakePlugin:
    tag: str

    @property
    def call_count(self) -> int:
        return _CALL_COUNTS.get(self.tag, 0)

    def node(self, node_path: str) -> CourtNode:
        return CourtNode(
            node_path=node_path, kind="expert", plugin="fake-expert", config={"tag": self.tag}
        )


def register(result_fn: Callable[..., PluginResult]) -> FakePlugin:
    tag = f"tag-{next(_tag_counter)}"
    _BEHAVIORS[tag] = result_fn
    return FakePlugin(tag)


def make_court(plugins: list[FakePlugin]) -> CourtDocument:
    if not plugins:
        # No job is ever run against this deps in practice (e.g. the trash-
        # sweep-only worker pool test) -- a single, never-evaluated expert
        # node keeps the document well-formed (exactly one root).
        plugins = [FakePlugin(tag="unused")]
    if len(plugins) == 1:
        root = plugins[0].node("court[0]")
    else:
        root = CourtNode(
            node_path="court[0]",
            kind="judge",
            plugin="logodds",
            config={"reject_outliers": True},
            hears=[p.node(f"court[0].hears[{i}]") for i, p in enumerate(plugins)],
        )
    return CourtDocument(name="test", root=root)


def claimed_only(confidence: float) -> Callable[..., PluginResult]:
    def _fn(claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult:
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=confidence,
                    ident=CandidateIdent(
                        series="claimed", episode_ids=list(claimed.episode_ids)
                    ),
                    evidence={},
                )
            ],
        )

    return _fn


def claimed_and_alt(
    claimed_confidence: float, alt_episode_ids: list[int], alt_confidence: float
) -> Callable[..., PluginResult]:
    def _fn(claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult:
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=claimed_confidence,
                    ident=CandidateIdent(
                        series="claimed", episode_ids=list(claimed.episode_ids)
                    ),
                    evidence={},
                ),
                Candidate(
                    confidence=alt_confidence,
                    ident=CandidateIdent(series="claimed", episode_ids=alt_episode_ids),
                    evidence={},
                ),
            ],
        )

    return _fn


def abstain() -> Callable[..., PluginResult]:
    def _fn(claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult:
        return PluginResult(status="abstain", reason="no evidence")

    return _fn


def abstain_then_ok(confidence: float) -> Callable[..., PluginResult]:
    """Abstains on the first call, matches on every call after -- simulates
    an environmental fix (e.g. refsubs reachability) landing between runs."""
    state = {"calls": 0}

    def _fn(claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult:
        state["calls"] += 1
        if state["calls"] == 1:
            return PluginResult(status="abstain", reason="no evidence")
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=confidence,
                    ident=CandidateIdent(
                        series="claimed", episode_ids=list(claimed.episode_ids)
                    ),
                    evidence={},
                )
            ],
        )

    return _fn


def raise_then_ok(confidence: float) -> Callable[..., PluginResult]:
    """Raises on the first call (the pipeline turns that into a status="error"
    row), matches on every call after."""
    state = {"calls": 0}

    def _fn(claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult:
        state["calls"] += 1
        if state["calls"] == 1:
            raise RuntimeError("transient plugin failure")
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=confidence,
                    ident=CandidateIdent(
                        series="claimed", episode_ids=list(claimed.episode_ids)
                    ),
                    evidence={},
                )
            ],
        )

    return _fn


# -- the Sonarr/maparr id-space boundary ---------------------------------


@respx.mock
async def test_claim_resolves_sonarr_ids_into_maparr_ids(tmp_path, session_factory):
    """`files.episode_ids` stay Sonarr's; everything the court sees is
    maparr's. This pins the translation happening at all, by giving the two
    spaces different numbers for once."""
    maparr = make_maparr(series_id=7, episodes=())
    maparr.show_doc = maparr_show(
        id=7, alt={"tvdb": {"id": 1000}, "sonarr": {"main": {"id": 42}}}
    )
    maparr.episode_docs = [maparr_episode(9001, 1, 2, sonarr_id=555, show=7)]

    job_id, _ = make_pending_job(session_factory, tmp_path)
    seen = {}

    def _capture(claimed, assets, ctx):
        seen["claimed"] = claimed
        seen["series_id"] = ctx.series["id"]
        return PluginResult(
            status="ok",
            candidates=[
                Candidate(
                    confidence=0.9,
                    ident=CandidateIdent(series="claimed", episode_ids=list(claimed.episode_ids)),
                    evidence={},
                )
            ],
        )

    plugin = register(_capture)
    deps = make_deps(session_factory, tmp_path, [plugin], maparr=maparr)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert seen["claimed"].episode_ids == [9001]
    assert seen["claimed"].show == 7
    assert seen["series_id"] == 7
    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.claimed_episode_ids == [9001]
    with session_factory() as session:
        file = session.get(File, session.get(Job, job_id).file_id)
    assert file.episode_ids == [555]


@respx.mock
async def test_verdict_records_the_claimed_maparr_episode_ids(tmp_path, session_factory):
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    # maparr's id for Sonarr episode 555, not the Sonarr id itself.
    assert get_verdicts(session_factory, job_id)[0].claimed_episode_ids == [9555]


async def test_series_cache_expires_after_maparr_cache_ttl(tmp_path, session_factory, monkeypatch):
    """A document an operator corrects in maparr must reach the next job
    once the TTL has passed, not only after a process restart."""
    from impostarr import pipeline

    now = [1000.0]
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: now[0])
    maparr = make_maparr()
    calls = []
    original = maparr.show_by_sonarr

    async def counting(instance, sonarr_series_id):
        calls.append(sonarr_series_id)
        return await original(instance, sonarr_series_id)

    maparr.show_by_sonarr = counting
    deps = make_deps(session_factory, tmp_path, [], maparr=maparr)
    ttl = deps.settings.maparr.cache_ttl_s

    await pipeline._get_series_context(deps, 42)
    now[0] += ttl - 1
    await pipeline._get_series_context(deps, 42)
    assert len(calls) == 1
    now[0] += 2
    await pipeline._get_series_context(deps, 42)
    assert len(calls) == 2
    await deps.sonarr_client.close()


@respx.mock
async def test_unknown_series_fails_the_job_to_error(tmp_path, session_factory, caplog):
    """A Sonarr series maparr doesn't know is not something to guess at:
    the job errors, and the ERROR log names the instance and the Sonarr id
    so an operator can go add the mapping. That log line is the only place
    the detail lands -- `Job` has no error column (see
    `pipeline.ClaimUnresolvable`) -- so it is asserted, not assumed."""
    maparr = make_maparr()
    maparr.show_doc = maparr_show(id=42, alt={"sonarr": {"main": {"id": 999}}})
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], maparr=maparr)

    with caplog.at_level(logging.ERROR, logger="impostarr.pipeline"):
        await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "error"
    assert get_verdicts(session_factory, job_id) == []
    assert plugin.call_count == 0
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "Sonarr series 42" in record.getMessage()
    assert "'main'" in record.getMessage()


@respx.mock
async def test_unknown_episode_error_log_names_the_sonarr_episode_id(
    tmp_path, session_factory, caplog
):
    maparr = make_maparr(episodes=((556, 1, 3),))  # 555 is missing
    job_id, _ = make_pending_job(session_factory, tmp_path)
    deps = make_deps(session_factory, tmp_path, [register(claimed_only(0.9))], maparr=maparr)

    with caplog.at_level(logging.ERROR, logger="impostarr.pipeline"):
        await process_job(job_id, deps)
    await deps.sonarr_client.close()

    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "[555]" in record.getMessage()
    assert "'main'" in record.getMessage()


@respx.mock
async def test_unknown_episode_fails_the_job_to_error(tmp_path, session_factory):
    maparr = make_maparr(episodes=((556, 1, 3),))  # 555 is missing
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], maparr=maparr)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "error"
    assert plugin.call_count == 0


@respx.mock
async def test_maparr_unavailable_returns_the_job_to_pending(tmp_path, session_factory):
    """An outage (transport error, timeout, 5xx) is not the job's fault: it
    goes back to `pending` rather than draining the queue into `error`,
    and process_job tells the worker to back off."""
    maparr = make_maparr()

    async def boom(instance, sonarr_series_id):
        raise MaparrUnavailable("maparr request failed")

    maparr.show_by_sonarr = boom
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], maparr=maparr)

    deferred = await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert deferred is True
    job = get_job(session_factory, job_id)
    assert job.status == "pending"
    assert job.claimed_by is None
    assert job.attempts == 0
    assert plugin.call_count == 0


@respx.mock
async def test_maparr_error_fails_the_job_to_error(tmp_path, session_factory):
    """A 4xx or a malformed body is a MaparrError but not an outage: the
    job fails rather than letting a court run against a claim nobody could
    state, and rather than falling through to process_job's catch-all as
    an "unexpected pipeline error"."""
    maparr = make_maparr()

    async def boom(instance, sonarr_series_id):
        raise MaparrError("maparr response malformed")

    maparr.show_by_sonarr = boom
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], maparr=maparr)

    deferred = await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert deferred is False
    assert get_job(session_factory, job_id).status == "error"
    assert plugin.call_count == 0


# -- end-to-end terminal outcomes ----------------------------------------


@respx.mock
async def test_matched_outcome(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "matched"
    verdicts = get_verdicts(session_factory, job_id)
    assert len(verdicts) == 1
    assert verdicts[0].outcome == "matched"
    assert verdicts[0].s_claimed == pytest.approx(0.9)


@respx.mock
async def test_verdict_ruling_populated_with_court_ruling_tree(tmp_path, session_factory):
    """Direct coverage of the `ruling` column actually being POPULATED by
    process_job (not just present on the model) -- it's the canonical tree
    for the API/inspect panel, since plugin_results rows are append-only
    across reruns with no run-id and can't be reconstructed unambiguously
    from rows alone."""
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.ruling is not None

    ruling = NodeReport.model_validate(verdict.ruling)
    assert ruling.model_dump(mode="json") == verdict.ruling  # lossless round-trip
    assert ruling.plugin == "fake-expert"
    assert ruling.kind == "expert"
    assert ruling.status == "ok"
    assert ruling.candidates[0].confidence == pytest.approx(0.9)


@respx.mock
async def test_quarantine_outcome(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.5))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "quarantine"
    assert get_verdicts(session_factory, job_id)[0].outcome == "quarantine"


@respx.mock
async def test_inconclusive_outcome_when_all_plugins_abstain(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(abstain())
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "inconclusive"
    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.outcome == "inconclusive"
    assert verdict.s_claimed is None


@respx.mock
async def test_unexpected_exception_in_a_stage_helper_fast_fails_to_error(
    tmp_path, session_factory, monkeypatch
):
    """Regression: a deterministic bug in a stage helper must not leave the
    job silently active until the reaper's lease timeout — process_job's
    catch-all should release it to `error` immediately."""
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    async def boom(*args, **kwargs):
        raise RuntimeError("stage helper exploded")

    monkeypatch.setattr("impostarr.pipeline._stage_probe", boom)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "error"
    assert plugin.call_count == 0


class _FailingTranscriber:
    """Always raises `TranscribeError` — for testing that a transcriber
    backend failure doesn't fail the whole job (matches `ExtractError`
    discipline in the asset-extraction stages)."""

    async def transcribe(self, wav_path) -> TranscriptResult:
        raise TranscribeError("backend unavailable")


@respx.mock
async def test_transcript_stage_tolerates_transcribe_error(tmp_path, session_factory):
    """A transcriber backend failure logs a warning and leaves the
    transcript absent — it must not fail the job, mirroring how
    `_stage_frames`/`_stage_audio`/etc. tolerate `ExtractError`."""
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(
        session_factory, tmp_path, [plugin], transcriber=_FailingTranscriber()
    )

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "matched"
    with session_factory() as session:
        transcript_assets = session.execute(
            select(Asset).where(Asset.type == "transcript")
        ).scalars().all()
    assert transcript_assets == []


class _FakeTranscriber:
    """Returns a fixed, slice-relative (0-based) `TranscriptResult` --
    stands in for a real backend, which always reports timestamps relative
    to the audio slice it was handed, never the whole file."""

    def __init__(self, segments: list[TranscriptSegment]) -> None:
        self._segments = segments

    async def transcribe(self, wav_path) -> TranscriptResult:
        return TranscriptResult(segments=list(self._segments), language="en")


def _get_file(session_factory, job_id: int) -> File:
    with session_factory() as session:
        job = session.get(Job, job_id)
        return session.get(File, job.file_id)


async def test_stage_transcript_shifts_segments_by_audio_offset(tmp_path, session_factory):
    """Defect 1 regression: whisper's segment timestamps are relative to the
    audio slice `extract_audio` sliced out, not the whole file. `offset_s`
    on the audio asset's tool_meta (here 60.0, matching AUDIO_OFFSET_S) must
    be added into every segment's start/end before the transcript is
    persisted, so stored/UI timestamps are absolute file time."""
    job_id, _ = make_pending_job(session_factory, tmp_path)
    file = _get_file(session_factory, job_id)
    audio_asset = extract.ExtractedAsset(
        type="audio",
        path=str(tmp_path / "audio.wav"),
        input_fingerprint="fp-audio-nonzero",
        tool_meta={"offset_s": 60.0, "start_s": 60.0},
    )
    transcriber = _FakeTranscriber(
        [
            TranscriptSegment(start=0.0, end=2.0, text="hello"),
            TranscriptSegment(start=2.0, end=4.5, text="world"),
        ]
    )

    with session_factory() as session:
        payload = await _stage_transcript(session, file, audio_asset, transcriber)

    assert payload["segments"] == [
        {"start": 60.0, "end": 62.0, "text": "hello"},
        {"start": 62.0, "end": 64.5, "text": "world"},
    ]
    with session_factory() as session:
        row = session.execute(
            select(Asset).where(Asset.type == "transcript")
        ).scalars().one()
    assert row.tool_meta["offset_s"] == 60.0


async def test_stage_transcript_zero_offset_unchanged(tmp_path, session_factory):
    """Zero-offset case (file shorter than the audio-slice offset, or a
    pre-slice source): segments must be stored exactly as the transcriber
    returned them -- no accidental shift."""
    job_id, _ = make_pending_job(session_factory, tmp_path)
    file = _get_file(session_factory, job_id)
    audio_asset = extract.ExtractedAsset(
        type="audio",
        path=str(tmp_path / "audio.wav"),
        input_fingerprint="fp-audio-zero",
        tool_meta={"offset_s": 0.0, "start_s": 0.0},
    )
    transcriber = _FakeTranscriber([TranscriptSegment(start=1.0, end=3.0, text="hi")])

    with session_factory() as session:
        payload = await _stage_transcript(session, file, audio_asset, transcriber)

    assert payload["segments"] == [{"start": 1.0, "end": 3.0, "text": "hi"}]
    with session_factory() as session:
        row = session.execute(
            select(Asset).where(Asset.type == "transcript")
        ).scalars().one()
    assert row.tool_meta["offset_s"] == 0.0


@respx.mock
async def test_auto_replace_invokes_remediator(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path, history_id=None)

    delete_route = respx.delete(f"{API_URL}/episodefile/9001").mock(
        return_value=httpx.Response(200, json={})
    )
    command_route = respx.post(f"{API_URL}/command").mock(
        return_value=httpx.Response(200, json={"id": 1, "name": "EpisodeSearch"})
    )

    plugins = [
        register(claimed_only(0.05)),
        register(claimed_only(0.05)),
    ]
    cfg = make_instance_cfg(tmp_path, auto_replace=True, auto_remap=False)
    deps = make_deps(session_factory, tmp_path, plugins, instance_cfg=cfg)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert delete_route.called
    assert command_route.called
    job = get_job(session_factory, job_id)
    assert job.status == "remediated"
    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.outcome == "remediate"


@respx.mock
async def test_approval_required_demotes_otherwise_auto_replace_to_quarantine(tmp_path, session_factory):
    # Same fixture as test_auto_replace_invokes_remediator (auto_replace=True,
    # two low-confidence plugins clearing auto_min_evidence), minus
    # approval_required. With approval_required=True the pipeline must never
    # invoke the remediator: outcome demotes to quarantine with the proposed
    # replace action queued for human approval instead.
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path, history_id=None)

    delete_route = respx.delete(f"{API_URL}/episodefile/9001")
    command_route = respx.post(f"{API_URL}/command")

    plugins = [
        register(claimed_only(0.05)),
        register(claimed_only(0.05)),
    ]
    cfg = make_instance_cfg(tmp_path, auto_replace=True, auto_remap=False)
    deps = make_deps(session_factory, tmp_path, plugins, instance_cfg=cfg, approval_required=True)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert not delete_route.called
    assert not command_route.called
    job = get_job(session_factory, job_id)
    assert job.status == "quarantine"
    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.outcome == "quarantine"
    assert verdict.proposed_action is not None
    assert verdict.proposed_action["kind"] == "replace"


@respx.mock
async def test_proposed_remap_when_auto_remap_disabled(tmp_path, session_factory):
    mock_series_and_episodes(
        42,
        [
            episode_json(555, season_number=1, episode_number=2),
            episode_json(556, season_number=1, episode_number=3),
        ],
    )
    job_id, _ = make_pending_job(session_factory, tmp_path)

    # maparr's id for Sonarr episode 556 -- an expert names episodes in
    # maparr's space, never Sonarr's.
    plugin = register(claimed_and_alt(0.05, [9556], 0.9))
    cfg = make_instance_cfg(tmp_path, auto_remap=False, auto_replace=False)
    deps = make_deps(session_factory, tmp_path, [plugin], instance_cfg=cfg)

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    job = get_job(session_factory, job_id)
    assert job.status == "quarantine"
    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.outcome == "quarantine"
    assert verdict.proposed_action is not None
    assert verdict.proposed_action["kind"] == "remap"
    assert set(verdict.proposed_action["target_episode_ids"]) == {9556}


# -- caching --------------------------------------------------------------


@respx.mock
async def test_plugin_results_cached_across_runs(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    assert plugin.call_count == 1

    reclaim_active(session_factory, job_id)
    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert plugin.call_count == 1

    with session_factory() as session:
        rows = session.execute(
            select(PluginResultRow).where(PluginResultRow.job_id == job_id)
        ).scalars().all()
        # Shape change (court-core Task 8): unlike the deleted
        # `_run_plugin_stage` (which skipped the INSERT on a cache hit), the
        # court executor persists one append-only `plugin_results` row per
        # NODE EVALUATION, cache hit or not (see dag/executor.py's module
        # docstring and tests/test_executor.py::
        # test_cache_hit_still_persists_a_new_row) -- the evidence tree for
        # "this exact position in the tree, this run" would otherwise be
        # silently absent on a cache hit. `identify()` itself still only
        # ran once (plugin.call_count == 1 above); the second row reuses
        # the cached PluginResult.
        assert len(rows) == 2
        assert [r.status for r in rows] == ["ok", "ok"]


@respx.mock
async def test_cached_abstain_is_not_reused_plugin_reexecutes(tmp_path, session_factory):
    # Abstain/error are environmental/transient verdicts, not legitimately
    # cacheable -- re-running an inconclusive job after e.g. a refsubs
    # outage is fixed must actually re-consult the plugin, not replay the
    # stale abstain.
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(abstain_then_ok(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    assert plugin.call_count == 1
    assert get_job(session_factory, job_id).status == "inconclusive"

    reclaim_active(session_factory, job_id)
    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert plugin.call_count == 2
    assert get_job(session_factory, job_id).status == "matched"

    with session_factory() as session:
        rows = session.execute(
            select(PluginResultRow).where(PluginResultRow.job_id == job_id).order_by(PluginResultRow.id)
        ).scalars().all()
        assert [r.status for r in rows] == ["abstain", "ok"]


@respx.mock
async def test_cached_error_is_not_reused_plugin_reexecutes(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(raise_then_ok(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    assert plugin.call_count == 1

    reclaim_active(session_factory, job_id)
    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert plugin.call_count == 2
    assert get_job(session_factory, job_id).status == "matched"

    with session_factory() as session:
        rows = session.execute(
            select(PluginResultRow).where(PluginResultRow.job_id == job_id).order_by(PluginResultRow.id)
        ).scalars().all()
        assert [r.status for r in rows] == ["error", "ok"]


# NOTE (court-core Task 10): `PluginConfig.daily_budget` enforcement lived in
# the now-deleted `_run_plugin_stage` (`deps.plugins[i].daily_budget`,
# checked against `_plugin_executions_today`). The court executor
# (`dag/executor.py`) has no equivalent per-node execution-budget concept,
# and `PipelineDeps` no longer carries a `plugins: list[LoadedPlugin]` for a
# budget check to run against -- experts are resolved through `registry`/
# `court_doc` instead. The two tests that lived here
# (`test_plugin_daily_budget_synthesizes_abstain_after_reached`,
# `test_plugin_daily_budget_resets_after_utc_day_rollover`) are deleted
# rather than adapted: `Settings.plugins.identifiers[name].daily_budget`
# itself is slated for removal in Task 11 (config.py's `plugins:`/`scoring:`
# -> `court:`/`extensions:` swap), so daily-execution-budget enforcement
# needs a new home in the court architecture (a judge? executor-level
# config?) rather than a stopgap reimplementation here. Flagged in the
# Task 10 completion report as a functional gap needing an explicit design
# decision, not silently dropped.


@respx.mock
async def test_asset_extraction_cached_across_runs(tmp_path, session_factory, fake_extractors):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    counts_after_first = (
        fake_extractors.probe, fake_extractors.audio, fake_extractors.subs, fake_extractors.frames
    )
    assert counts_after_first[0] == 1
    assert counts_after_first[1] == 1
    assert counts_after_first[3] == 1

    reclaim_active(session_factory, job_id)
    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert (
        fake_extractors.probe, fake_extractors.audio, fake_extractors.subs, fake_extractors.frames
    ) == counts_after_first


# -- phash corpus ----------------------------------------------------------


@respx.mock
async def test_phash_corpus_written_on_matched_above_threshold(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], thresholds=Thresholds(phash_store=0.9))

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "matched"
    with session_factory() as session:
        entries = session.execute(select(PhashCorpusEntry)).scalars().all()
    assert len(entries) == 1
    assert entries[0].confidence == pytest.approx(0.9)
    assert entries[0].episode_ids == [9555]
    assert entries[0].external_ids == {"tvdb": 509555}


@respx.mock
async def test_phash_corpus_not_written_below_threshold(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(
        session_factory, tmp_path, [plugin], thresholds=Thresholds(phash_store=0.95)
    )

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "matched"
    with session_factory() as session:
        entries = session.execute(select(PhashCorpusEntry)).scalars().all()
    assert entries == []


# -- dupe check -------------------------------------------------------------


@respx.mock
async def test_dupe_info_persisted_on_verdict_when_similar_frame_hash_exists(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)

    # The fake frame extractor (install_fake_extractors) always produces the
    # same deterministic hashes ("0000000000000000".."000000000000000f"), so
    # any other file's stored FrameHash with the same hash sequence hits the
    # dupe threshold (hamming_similarity == 1.0) deterministically.
    with session_factory() as session:
        job = session.get(Job, job_id)
        this_file = session.get(File, job.file_id)
        other_file = File(
            instance_id=this_file.instance_id,
            sonarr_path="/tv/Other/S01E09.mkv",
            local_path="/media/tv/Other/S01E09.mkv",
            size=1,
            content_hash="other-hash",
            series_id=42,
            episode_ids=[999],
            episode_file_id=8888,
            quality={},
            languages=[],
        )
        session.add(other_file)
        session.flush()
        session.add(
            FrameHash(
                file_id=other_file.id,
                algo="phash",
                version=1,
                timestamps=[(i + 0.5) / 16 * DURATION_S for i in range(16)],
                hashes=[f"{i:016x}" for i in range(16)],
            )
        )
        session.commit()
        other_file_id = other_file.id

    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.dupe_info is not None
    assert verdict.dupe_info["duplicate_of_file_id"] == other_file_id
    assert verdict.dupe_info["similarity"] == pytest.approx(1.0)
    assert verdict.dupe_info["sonarr_path"] == "/tv/Other/S01E09.mkv"


@respx.mock
async def test_dupe_info_absent_when_no_similar_frame_hash(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    await process_job(job_id, deps)
    await deps.sonarr_client.close()

    verdict = get_verdicts(session_factory, job_id)[0]
    assert verdict.dupe_info is None


# -- worker pool ------------------------------------------------------------


@respx.mock
async def test_worker_pool_processes_seeded_job_end_to_end(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    # Undo the claim from make_pending_job: the pool must do its own claim.
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "pending"
        job.claimed_by = None
        job.claimed_at = None
        job.heartbeat_at = None
        session.commit()

    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])

    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)
    await pool.start()
    try:
        for _ in range(100):
            if get_job(session_factory, job_id).status != "active" and plugin.call_count > 0:
                break
            await asyncio.sleep(0.05)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "matched"


async def test_worker_backs_off_after_a_maparr_outage(tmp_path, session_factory):
    """A job handed back to `pending` for a maparr outage is the oldest
    pending job, so a worker that claimed again at once would spin on it."""
    maparr = make_maparr()
    calls = []

    async def boom(instance, sonarr_series_id):
        calls.append(sonarr_series_id)
        raise MaparrUnavailable("maparr request failed")

    maparr.show_by_sonarr = boom
    job_id, _ = make_pending_job(session_factory, tmp_path)
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "pending"
        job.claimed_by = None
        session.commit()
    deps = make_deps(session_factory, tmp_path, [register(claimed_only(0.9))], maparr=maparr)
    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)
    await pool.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    assert len(calls) == 1
    assert get_job(session_factory, job_id).status == "pending"


@respx.mock
async def test_paused_pool_does_not_claim_jobs(tmp_path, session_factory):
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "pending"
        job.claimed_by = None
        job.claimed_at = None
        job.heartbeat_at = None
        session.commit()

    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin], throttle=ThrottleConfig(paused=True))
    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)
    await pool.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "pending"
    assert plugin.call_count == 0


@respx.mock
async def test_active_hours_window_blocks_claims_outside_window(tmp_path, session_factory, monkeypatch):
    from impostarr import worker as worker_module

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2024, 1, 1, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(worker_module, "datetime", _FixedDatetime)

    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "pending"
        job.claimed_by = None
        job.claimed_at = None
        job.heartbeat_at = None
        session.commit()

    # "12" (noon UTC, per the fixed clock above) is outside "00-01".
    plugin = register(claimed_only(0.9))
    deps = make_deps(
        session_factory, tmp_path, [plugin], throttle=ThrottleConfig(active_hours="00-01")
    )
    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)
    await pool.start()
    try:
        await asyncio.sleep(0.3)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    assert get_job(session_factory, job_id).status == "pending"
    assert plugin.call_count == 0


@respx.mock
async def test_jobs_per_hour_throttle_limits_claims(tmp_path, session_factory):
    mock_series_and_episodes(
        42, [episode_json(555, episode_number=2), episode_json(556, episode_number=3)]
    )
    job1_id, _ = make_pending_job(session_factory, tmp_path, episode_ids=(555,), episode_file_id=9001)
    with session_factory() as session:
        job = session.get(Job, job1_id)
        job.status = "pending"
        job.claimed_by = None
        job.claimed_at = None
        job.heartbeat_at = None
        session.commit()

    # A second file/job under the SAME instance -- Instance.name is
    # unique, so this is inserted by hand rather than via a second
    # make_pending_job call (which would try to insert a second "main"
    # instance and violate that constraint).
    content = b"z"
    local_path2 = tmp_path / "media2.mkv"
    local_path2.write_bytes(content)
    with session_factory() as session:
        instance = session.execute(select(Instance).where(Instance.name == "main")).scalar_one()
        file2 = File(
            instance_id=instance.id,
            sonarr_path="/tv/Show/S01E03.mkv",
            local_path=str(local_path2),
            size=len(content),
            content_hash="def456",
            series_id=42,
            episode_ids=[556],
            episode_file_id=9002,
            quality={"quality": {"id": 7}},
            languages=[{"id": 1}],
        )
        session.add(file2)
        session.flush()
        job2 = Job(file_id=file2.id, status="pending")
        session.add(job2)
        session.commit()
        job2_id = job2.id

    plugin = register(claimed_only(0.9))
    deps = make_deps(
        session_factory, tmp_path, [plugin], throttle=ThrottleConfig(jobs_per_hour=1)
    )
    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)
    await pool.start()
    try:
        for _ in range(100):
            if get_job(session_factory, job1_id).status == "matched":
                break
            await asyncio.sleep(0.05)
        # The rate limiter allows only one claim per hour -- give the pool
        # a further beat to (incorrectly) claim job2 if the limiter isn't
        # actually enforced, then assert it didn't.
        await asyncio.sleep(0.3)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    assert get_job(session_factory, job1_id).status == "matched"
    assert get_job(session_factory, job2_id).status == "pending"


async def test_worker_pool_sweeps_expired_trash_at_startup(tmp_path, session_factory):
    """Regression: the trash sweep must run immediately when the pool
    starts (not only after its first hourly sleep) — otherwise an
    already-expired item sits around for up to an hour on a freshly
    (re)started pool."""
    with session_factory() as session:
        instance = Instance(name="main", url=BASE_URL)
        session.add(instance)
        session.commit()
        item = TrashItem(
            instance="main",
            original_path=str(tmp_path / "orig.mkv"),
            trash_path=str(tmp_path / "trash.mkv"),
            size=1,
            series_id=1,
            episode_ids=[1],
            expires_at=datetime.now(UTC) - timedelta(days=1),
        )
        session.add(item)
        session.commit()
        item_id = item.id

    deps = make_deps(session_factory, tmp_path, [])
    pool = WorkerPool({"main": deps}, {}, pool_size=0, lease_timeout_s=5.0)
    await pool.start()
    try:
        for _ in range(100):
            with session_factory() as session:
                if session.get(TrashItem, item_id).deleted_at is not None:
                    break
            await asyncio.sleep(0.05)
    finally:
        await pool.stop()
        await deps.sonarr_client.close()

    with session_factory() as session:
        swept = session.get(TrashItem, item_id)
    assert swept.deleted_at is not None
    assert swept.outcome == "expired"


@respx.mock
async def test_stop_cancels_in_flight_job_promptly(tmp_path, session_factory, monkeypatch):
    """Regression: stop() must not hang. Cancelling the worker-loop task
    also cancels the process_job task it's awaiting (task cancellation
    propagates to whatever a task is currently suspended on), and that
    CancelledError must NOT be swallowed as if it were a lease-lost
    cancellation, or the worker-loop task never actually finishes and
    stop()'s gather() waits forever."""
    mock_series_and_episodes(42, [episode_json(555, episode_number=2)])
    job_id, _ = make_pending_job(session_factory, tmp_path)
    with session_factory() as session:
        job = session.get(Job, job_id)
        job.status = "pending"
        job.claimed_by = None
        job.claimed_at = None
        job.heartbeat_at = None
        session.commit()

    started = asyncio.Event()

    async def slow_process_job(job_id, deps):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr("impostarr.worker.process_job", slow_process_job)

    plugin = register(claimed_only(0.9))
    deps = make_deps(session_factory, tmp_path, [plugin])
    pool = WorkerPool({"main": deps}, {}, pool_size=1, lease_timeout_s=5.0)

    await pool.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        tasks_snapshot = list(pool._tasks)

        await asyncio.wait_for(pool.stop(), timeout=2.0)
    finally:
        await deps.sonarr_client.close()

    assert all(t.done() for t in tasks_snapshot)


def test_shared_pool_worker_ids_prevent_lease_clobber_across_tasks(tmp_path, session_factory):
    """Regression: two worker-loop tasks in one pool must use distinct
    worker_ids (as minted by WorkerPool.start() via _mint_worker_id), or the
    Task 5 clobber reopens *inside* a single pool: task A claims, stalls
    past the lease timeout, gets reaped, task B reclaims the same job — with
    a shared worker_id, A's later release() would pass the claimed_by fence
    and clobber B. Driven directly against jobs.py with the pool's own
    id-minting scheme, per the escalation note."""
    content = b"x"
    local_path = tmp_path / "media.mkv"
    local_path.write_bytes(content)
    with session_factory() as session:
        instance = Instance(name="main", url=BASE_URL)
        session.add(instance)
        session.flush()
        file = File(
            instance_id=instance.id, sonarr_path="/tv/x.mkv", local_path=str(local_path),
            size=len(content), content_hash="x", series_id=1, episode_ids=[1],
            episode_file_id=1, quality={}, languages=[],
        )
        session.add(file)
        session.flush()
        job = Job(file_id=file.id, status="pending")
        session.add(job)
        session.commit()
        job_id = job.id

    worker_id_a = _mint_worker_id(WORKER_ID, 0)
    worker_id_b = _mint_worker_id(WORKER_ID, 1)
    assert worker_id_a != worker_id_b

    with session_factory() as session:
        job_a = claim_next(session, worker_id_a)
        assert job_a is not None
        job_a.heartbeat_at = datetime.now(UTC) - timedelta(seconds=120)
        session.commit()
        assert reap_stale(session, lease_timeout_s=60) == 1

    with session_factory() as session:
        job_b = claim_next(session, worker_id_b)
        assert job_b.id == job_id
        assert job_b.claimed_by == worker_id_b

    with session_factory() as session:
        stale_handle = session.get(Job, job_id)
        with pytest.raises(LeaseLost):
            release(session, stale_handle, "matched", worker_id_a)

    final = get_job(session_factory, job_id)
    assert final.claimed_by == worker_id_b
    assert final.status == "active"


# -- stale lease reap --------------------------------------------------------


def test_stale_lease_is_reaped(tmp_path, session_factory):
    job_id, _ = make_pending_job(tmp_path=tmp_path, session_factory=session_factory)
    with session_factory() as session:
        job = session.get(Job, job_id)
        assert job.status == "active"
        job.claimed_by = "dead-worker"
        job.heartbeat_at = datetime.now(UTC) - timedelta(seconds=120)
        session.commit()

        reaped = reap_stale(session, lease_timeout_s=60)

    assert reaped == 1
    job = get_job(session_factory, job_id)
    assert job.status == "pending"
    assert job.claimed_by is None
