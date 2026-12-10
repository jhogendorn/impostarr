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
def settings(tmp_path) -> Settings:
    return Settings(state_dir=tmp_path / "state", assets_dir=tmp_path / "assets")


@pytest.fixture
def session_factory(settings):
    engine = init_db(settings)
    return make_session_factory(engine)


def make_deps(tmp_path, settings, session_factory) -> PipelineDeps:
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


def make_resolved(
    *, episode_file_id=1, series_id=10, episode_ids=(100,), path="/tv/Show/S01E01.mkv", size=12345,
    quality=None, languages=None,
) -> ResolvedFile:
    ep_file = EpisodeFile.model_validate(
        {
            "id": episode_file_id,
            "seriesId": series_id,
            "path": path,
            "size": size,
            "quality": quality if quality is not None else {"quality": {"name": "WEBDL-1080p"}},
            "languages": languages if languages is not None else [{"name": "English"}],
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


def make_stub(
    *, outcome: str, write_verdict: bool, ruling: dict | None = None,
    claimed_episode_ids: list[int] | None = None,
):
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
                    claimed_episode_ids=claimed_episode_ids,
                )
                session.add(verdict)
                session.commit()
            jobs.release(session, job, outcome, deps.worker_id)

    return stub


# -- tests ----------------------------------------------------------------


async def test_first_run_creates_file_and_job_and_returns_verdict(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, settings, session_factory)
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


async def test_claimed_ids_are_the_verdicts_maparr_ids_not_sonarrs(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, settings, session_factory)
    resolved = make_resolved(episode_ids=(100,))  # Sonarr's id
    monkeypatch.setattr(
        runner_mod, "process_job",
        make_stub(outcome="matched", write_verdict=True, claimed_episode_ids=[7001]),
    )

    outcome = await run_file(deps, resolved, media_file)

    assert outcome.claimed_ids == frozenset({7001})


async def test_second_run_reuses_job_and_returns_this_runs_verdict(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, settings, session_factory)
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
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, settings, session_factory)
    resolved = make_resolved()
    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="error", write_verdict=False)
    )

    outcome = await run_file(deps, resolved, media_file)

    assert outcome.status == "error"
    assert outcome.verdict is None
    assert outcome.ruling is None
    assert outcome.claimed_ids == frozenset()


async def test_stale_verdict_not_returned_after_error_rerun(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    """A naive "newest verdict for this job_id" query (no `run_start`
    filter) would still return run 1's verdict here, since run 2 writes
    none -- this is the case that actually exercises the `created_at`
    filter (the reuse/rerun tests above always write a fresh, newer
    verdict, so they'd pass even without it)."""
    deps = make_deps(tmp_path, settings, session_factory)
    resolved = make_resolved()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )
    first = await run_file(deps, resolved, media_file)
    assert first.verdict is not None

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="error", write_verdict=False)
    )
    second = await run_file(deps, resolved, media_file)

    assert second.status == "error"
    assert second.verdict is None
    assert second.ruling is None

    # Run 1's verdict is still sitting in the table (append-only) --
    # it just must not be mistaken for run 2's.
    with session_factory() as session:
        stale = session.get(Verdict, first.verdict.id)
        assert stale is not None
        assert stale.outcome == "matched"


async def test_second_run_with_changed_metadata_updates_file_row(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    deps = make_deps(tmp_path, settings, session_factory)
    resolved1 = make_resolved(episode_file_id=1, series_id=10, episode_ids=(100,))
    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )
    await run_file(deps, resolved1, media_file)

    # Same episode_file_id (the File row's unique key) but every other
    # field changed -- this must update the existing row, not create a
    # second one.
    resolved2 = make_resolved(
        episode_file_id=1,
        series_id=20,
        episode_ids=(200, 201),
        path="/tv/Show/S02E02.mkv",
        size=99999,
        quality={"quality": {"name": "Bluray-1080p"}},
        languages=[{"name": "French"}],
    )
    await run_file(deps, resolved2, media_file)

    with session_factory() as session:
        files = session.execute(select(File)).scalars().all()
        assert len(files) == 1
        file_row = files[0]
        assert file_row.sonarr_path == "/tv/Show/S02E02.mkv"
        assert file_row.size == 99999
        assert file_row.series_id == 20
        assert file_row.episode_ids == [200, 201]
        assert file_row.quality == {"quality": {"name": "Bluray-1080p"}}
        assert file_row.languages == [{"name": "French"}]


async def test_rerun_after_remediated_is_a_hard_error(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    """`jobs.VALID_TRANSITIONS` has no `remediated -> pending` entry, so
    `requeue` on a job a prior run remediated raises `InvalidTransition`
    -- see the module docstring's note on `jobs.requeue` (this path is
    unreachable through the evaluate CLI, which forces
    `approval_required=True`; it only bites a direct caller like this
    test)."""
    deps = make_deps(tmp_path, settings, session_factory)
    resolved = make_resolved()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="remediated", write_verdict=True)
    )
    first = await run_file(deps, resolved, media_file)
    assert first.status == "remediated"

    with pytest.raises(InvalidTransition):
        await run_file(deps, resolved, media_file)


async def test_pending_job_is_claimed_without_requeue(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    """A job row already sitting in `pending` (a prior run killed between
    `create_job`/`requeue` and the claim) must be claimed as-is, not
    passed through `jobs.requeue` -- `pending -> pending` isn't a legal
    `jobs.VALID_TRANSITIONS` entry and `requeue` would raise
    `InvalidTransition` for it. Pins the pending-skip guard: without it,
    this rerun would blow up instead of completing normally."""
    deps = make_deps(tmp_path, settings, session_factory)
    resolved = make_resolved()

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )
    first = await run_file(deps, resolved, media_file)

    # Force the job back to pending, simulating a prior run that was
    # killed between create_job/requeue and the claim.
    with session_factory() as session:
        job = session.get(Job, first.job_id)
        job.status = "pending"
        session.commit()

    second = await run_file(deps, resolved, media_file)

    assert second.job_id == first.job_id
    assert second.status == "matched"


async def test_stray_pending_job_for_unrelated_file_is_left_alone(
    tmp_path, settings, session_factory, media_file, monkeypatch
):
    """A stray, older pending `Job` for an unrelated file (a leftover
    from an interrupted run, or a bug) must not be claimed instead of
    the real file's job -- `claim_for_api` targets the specific row by
    id, unlike `claim_next`'s "claim the oldest pending job in the
    table". Pins `claim_for_api` targeting: under the old `claim_next`
    behavior this stray row, being older, would have been claimed
    first."""
    deps = make_deps(tmp_path, settings, session_factory)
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
        stray_job = Job(file_id=other_file.id, status="pending")
        session.add(stray_job)
        session.commit()
        stray_job_id = stray_job.id

    monkeypatch.setattr(
        runner_mod, "process_job", make_stub(outcome="matched", write_verdict=True)
    )

    outcome = await run_file(deps, resolved, media_file)

    assert outcome.status == "matched"
    assert outcome.job_id != stray_job_id

    with session_factory() as session:
        stray = session.get(Job, stray_job_id)
        assert stray.status == "pending"
