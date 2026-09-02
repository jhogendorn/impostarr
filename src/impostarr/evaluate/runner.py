"""Job lifecycle glue for the evaluate harness: turns a resolved Sonarr
claim into `files`/`jobs` rows and drives them through the real queue
state machine and pipeline -- exactly the mechanics `worker.py` runs for
one job at a time, minus the async loop/lease-reaper/discovery scaffolding
around it, since the harness claims and processes one job synchronously
per `run_file` call.

`run_file` is the harness's only entry point into the DB. It:

- Upserts the `Instance` row for `deps.instance_cfg.name` (get-or-create,
  same as `discovery.Discoverer._get_or_create_instance` -- no `url`
  update on repeat runs) and the `File` row keyed on
  `(instance_id, episode_file_id)` (create-or-update, so a rerun against
  a file whose Sonarr-side metadata changed reflects the new state).
  `content_hash` reuses `discovery.hash_file` -- the exact algorithm
  discovery uses, so evaluator-captured files hash identically to
  production-discovered ones.
- Keeps exactly one `Job` row per file across repeated evaluator runs:
  the court executor's plugin-result cache is scoped by `job_id` (see
  `dag/executor.py`), so minting a fresh job every run would defeat the
  caching the harness's repeat-run workflow depends on. `jobs.create_job`
  the first time a file is seen, `jobs.requeue` on every later run.
  `requeue` only has a legal `-> pending` transition from
  matched/quarantine/inconclusive/error (`jobs.VALID_TRANSITIONS`) -- a
  job that a prior run walked all the way to `remediated` has no
  `jobs.py` transition back to `pending`, so `requeue` raises
  `InvalidTransition` for it. The harness does not work around this: a
  file whose previous evaluator run remediated it cannot be re-run
  in-place, and that surfaces as a plain, undisguised error rather than
  a silent skip or a new job row that would break the cache-scoping
  invariant above.
- Claims the job (`jobs.claim_next`) and asserts the claimed id is the
  job just created/requeued. This harness is the only writer to its
  scratch DB and runs one file at a time to completion before starting
  the next, so exactly one job is ever pending at claim time; a mismatch
  means the harness's own invariants broke and is raised as a hard
  `RuntimeError`, not retried.
- Awaits `process_job` (which trusts the lease `run_file` just took --
  see its own docstring), then reads back the job's terminal status and
  the verdict row created after this call's start (`run_start`) -- a
  rerun's court evaluation appends a new verdict rather than replacing
  the old one, so "this run's verdict" means "the newest one, and it
  must postdate when this call began". `verdict`/`ruling` are `None`
  when `process_job` released the job to `error` with no verdict written
  (a claim-build or extraction failure) -- a legitimate, scoreable
  outcome per `process_job`'s own docstring, not a harness crash.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import jobs
from ..config import SonarrInstance
from ..discovery import hash_file
from ..models import File, Instance, Job, Verdict
from ..pipeline import PipelineDeps, process_job
from .claims import ResolvedFile


@dataclass(frozen=True)
class RunOutcome:
    """One `run_file` call's result: the job it ran, the job's terminal
    status, and this run's verdict. `verdict`/`ruling` are `None` for an
    error release with no verdict written -- see the module docstring."""

    job_id: int
    status: str
    verdict: Verdict | None
    ruling: dict | None


def _upsert_instance(session: Session, instance_cfg: SonarrInstance) -> Instance:
    instance = session.execute(
        select(Instance).where(Instance.name == instance_cfg.name)
    ).scalar_one_or_none()
    if instance is None:
        instance = Instance(name=instance_cfg.name, url=instance_cfg.url, history_watermark=0)
        session.add(instance)
        session.flush()  # assign instance.id for the File FK below
    return instance


def _upsert_file(
    session: Session, instance: Instance, resolved: ResolvedFile, local_path: Path
) -> File:
    ep_file = resolved.episode_file
    content_hash = hash_file(local_path)
    episode_ids = sorted(resolved.episode_ids)
    file_row = session.execute(
        select(File).where(
            File.instance_id == instance.id, File.episode_file_id == ep_file.id
        )
    ).scalar_one_or_none()
    if file_row is None:
        file_row = File(
            instance_id=instance.id,
            sonarr_path=ep_file.path,
            local_path=str(local_path),
            size=ep_file.size,
            content_hash=content_hash,
            series_id=resolved.series_id,
            episode_ids=episode_ids,
            episode_file_id=ep_file.id,
            quality=ep_file.quality,
            languages=ep_file.languages,
        )
        session.add(file_row)
    else:
        file_row.sonarr_path = ep_file.path
        file_row.local_path = str(local_path)
        file_row.size = ep_file.size
        file_row.content_hash = content_hash
        file_row.series_id = resolved.series_id
        file_row.episode_ids = episode_ids
        file_row.quality = ep_file.quality
        file_row.languages = ep_file.languages
    session.flush()  # assign file_row.id for the Job FK below
    return file_row


async def run_file(deps: PipelineDeps, resolved: ResolvedFile, local_path: Path) -> RunOutcome:
    """Run one file through the real job lifecycle and pipeline. See the
    module docstring for the upsert/requeue/claim contract."""
    run_start = datetime.now(UTC)

    with deps.session_factory() as session:
        instance = _upsert_instance(session, deps.instance_cfg)
        file_row = _upsert_file(session, instance, resolved, local_path)
        session.commit()
        file_id = file_row.id

    with deps.session_factory() as session:
        job = session.execute(select(Job).where(Job.file_id == file_id)).scalar_one_or_none()
        job = jobs.create_job(session, file_id) if job is None else jobs.requeue(session, job)
        job_id = job.id

        claimed = jobs.claim_next(session, deps.worker_id)
        claimed_id = claimed.id if claimed is not None else None
        if claimed_id != job_id:
            raise RuntimeError(
                f"evaluator expected to claim job {job_id} but claimed {claimed_id!r} -- "
                "the evaluate harness must be the only writer to its scratch DB"
            )

    await process_job(job_id, deps)

    with deps.session_factory() as session:
        status = session.get(Job, job_id).status
        verdict = session.execute(
            select(Verdict)
            .where(Verdict.job_id == job_id, Verdict.created_at >= run_start)
            .order_by(Verdict.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        ruling = verdict.ruling if verdict is not None else None

    return RunOutcome(job_id=job_id, status=status, verdict=verdict, ruling=ruling)
