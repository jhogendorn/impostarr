"""Tests for `impostarr.evaluate.runner`: job lifecycle over the real
queue state machine.

`process_job` is monkeypatched to a stub that mimics its real contract --
write a `Verdict` (or not) then release the already-claimed job to a
terminal status via the real `jobs` API -- since this module only tests
the lifecycle plumbing `run_file` builds around `process_job`, not the
pipeline itself (covered by `tests/test_pipeline.py`).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from impostarr import jobs
from impostarr.config import Settings, SonarrInstance
from impostarr.db import init_db, make_session_factory
from impostarr.discovery import hash_file
from impostarr.evaluate import runner as runner_mod
from impostarr.evaluate.claims import ResolvedFile
from impostarr.evaluate.runner import run_file
from impostarr.jobs import InvalidTransition
from impostarr.models import File, Instance, Job, Verdict
from impostarr.pipeline import PipelineDeps
from impostarr.sonarr.types import EpisodeFile

WORKER_ID = "evaluate"


# -- fixtures / helpers -------------------------------------------------


@pytest.fixture
def session_factory(tmp_path):
    settings = Settings(state_dir=tmp_path / "state")
    engine = init_db(settings)
    return make_session_factory(engine)


def make_deps(tmp_path, session_factory) -> PipelineDeps:
    settings = Settings(state_dir=tmp_path / "state", assets_dir=tmp_path / "assets")
    instance_cfg = SonarrInstance(
        name="main",
        url="http://sonarr.test:8989",
        api_key="test-api-key",
        staging_dir=str(tmp_path / "staging"),
    )
    # process_job is monkeypatched in every test here, so the real
    # sonarr_client/court_doc/registry/transcriber/refsubs are never
    # touched -- placeholders are fine.
    return PipelineDeps(
        session_factory=session_factory,
        sonarr_client=None,
        settings=settings,
        instance_cfg=instance_cfg,
        court_doc=None,
        registry=None,
        transcriber=None,
        refsubs=None,
        worker_id=WORKER_ID,
    )


def make_resolved(*, episode_file_id=1, series_id=10, episode_ids=(100,)) -> ResolvedFile:
    ep_file = EpisodeFile.model_validate(
        {
            "id": episode_file_id,
            "seriesId": series_id,
            "path": "/tv/Show/S01E01.mkv",
            "size": 12345,
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "languages": [{"name": "English"}],
        }
    )
    return ResolvedFile(
        episode_file=ep_file, series_id=series_id, episode_ids=frozenset(episode_ids)
    )


@pytest.fixture
def media_file(tmp_path) -> Path:
    path = tmp_path / "episode.mkv"
    path.write_bytes(b"fake media bytes")
    return path


def make_stub(*, outcome: str, write_verdict: bool, ruling: dict | None = None):
    """A `process_job`-shaped stub: writes a `Verdict` (unless
    `write_verdict` is False) then releases the already-claimed job to
    `outcome` via the real `jobs` API, exactly as real `process_job`
    does at each of its terminal points."""

    async def stub(job_id: int, deps: PipelineDeps) -> None:
        with deps.session_factory() as session:
            job = session.get(Job, job_id)
            if write_verdict:
                verdict = Verdict(
                    job_id=job_id,
                    outcome=outcome,
                    source="auto",
                    ruling=ruling if ruling is not None else {"outcome": outcome},
                )
                session.add(verdict)
                session.commit()
            jobs.release(session, job, outcome, deps.worker_id)

    return stub


# -- tests ----------------------------------------------------------------


async def test_first_run_creates_file_and_job_and_returns_verdict(
    tmp_path, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, session_factory)
    resolved = make_resolved()
    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )

    outcome = await run_file(deps, resolved, media_file)

    assert outcome.status == "matched"
    assert outcome.verdict is not None
    assert outcome.verdict.outcome == "matched"
    assert outcome.ruling == {"outcome": "matched"}

    with session_factory() as session:
        instances = session.execute(select(Instance)).scalars().all()
        assert len(instances) == 1
        assert instances[0].name == "main"

        files = session.execute(select(File)).scalars().all()
        assert len(files) == 1
        file_row = files[0]
        assert file_row.instance_id == instances[0].id
        assert file_row.episode_file_id == resolved.episode_file.id
        assert file_row.sonarr_path == resolved.episode_file.path
        assert file_row.local_path == str(media_file)
        assert file_row.size == resolved.episode_file.size
        assert file_row.series_id == resolved.series_id
        assert file_row.episode_ids == sorted(resolved.episode_ids)
        assert file_row.quality == resolved.episode_file.quality
        assert file_row.languages == resolved.episode_file.languages
        assert file_row.content_hash == hash_file(media_file)

        jobs_rows = session.execute(select(Job)).scalars().all()
        assert len(jobs_rows) == 1
        assert jobs_rows[0].id == outcome.job_id
        assert jobs_rows[0].status == "matched"


async def test_second_run_reuses_job_and_returns_this_runs_verdict(
    tmp_path, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, session_factory)
    resolved = make_resolved()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="quarantine", write_verdict=True)
    )
    first = await run_file(deps, resolved, media_file)

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )
    second = await run_file(deps, resolved, media_file)

    # Same job row reused (requeue path), not a fresh one.
    assert second.job_id == first.job_id
    with session_factory() as session:
        assert len(session.execute(select(Job)).scalars().all()) == 1
        assert len(session.execute(select(File)).scalars().all()) == 1
        assert len(session.execute(select(Instance)).scalars().all()) == 1

        # Both verdicts persist (append-only)...
        verdicts = (
            session.execute(select(Verdict).where(Verdict.job_id == first.job_id))
            .scalars()
            .all()
        )
        assert len(verdicts) == 2

    # ...but the second run's outcome picks THIS run's verdict, ignoring
    # the older one.
    assert second.status == "matched"
    assert second.verdict is not None
    assert second.verdict.outcome == "matched"
    assert second.verdict.id != first.verdict.id


async def test_error_release_with_no_verdict_yields_none(
    tmp_path, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, session_factory)
    resolved = make_resolved()
    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="error", write_verdict=False)
    )

    outcome = await run_file(deps, resolved, media_file)

    assert outcome.status == "error"
    assert outcome.verdict is None
    assert outcome.ruling is None


async def test_rerun_after_remediated_is_a_hard_error(
    tmp_path, session_factory, media_file, monkeypatch
):
    """`jobs.VALID_TRANSITIONS` has no `remediated -> pending` entry, so
    `requeue` on a job a prior run remediated raises `InvalidTransition`
    -- see the module docstring's "legal-transition subtlety"."""
    deps = make_deps(tmp_path, session_factory)
    resolved = make_resolved()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="remediated", write_verdict=True)
    )
    first = await run_file(deps, resolved, media_file)
    assert first.status == "remediated"

    with pytest.raises(InvalidTransition):
        await run_file(deps, resolved, media_file)


async def test_unexpected_claim_is_a_hard_error(tmp_path, session_factory, media_file, monkeypatch):
    """The evaluate harness must be the only writer to its scratch DB --
    a stray pending job (simulating a bug or a foreign writer) makes
    `claim_next` return something other than the job `run_file` just
    created/requeued, which must fail loudly rather than silently
    process the wrong job."""
    deps = make_deps(tmp_path, session_factory)
    resolved = make_resolved()

    with session_factory() as session:
        other_instance = Instance(name="other", url="http://x", history_watermark=0)
        session.add(other_instance)
        session.flush()
        other_file = File(
            instance_id=other_instance.id,
            sonarr_path="/tv/Other/S01E01.mkv",
            local_path="/tmp/other.mkv",
            size=1,
            content_hash="deadbeef",
            series_id=99,
            episode_ids=[999],
            episode_file_id=999,
            quality={},
            languages=[],
        )
        session.add(other_file)
        session.flush()
        session.add(Job(file_id=other_file.id, status="pending"))
        session.commit()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )

    with pytest.raises(RuntimeError, match="evaluator expected to claim job"):
        await run_file(deps, resolved, media_file)
