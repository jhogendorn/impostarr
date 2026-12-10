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
  production-discovered ones. `hash_file` can raise `OSError` for an
  unreadable `local_path`; `run_file` does not catch it itself -- the
  CLI's per-file error handler (evaluate harness Task 8) is what's
  expected to catch and record it, matching discovery's own per-file
  tolerance.
- Keeps exactly one `Job` row per file across repeated evaluator runs:
  the court executor's plugin-result cache is scoped by `job_id` (see
  `dag/executor.py`), so minting a fresh job every run would defeat the
  caching the harness's repeat-run workflow depends on. `jobs.create_job`
  the first time a file is seen; on a later run, `jobs.requeue` it from
  its terminal status -- unless the existing row is already `pending`
  (a prior run was killed between `create_job` and the claim below), in
  which case requeue is skipped: `pending -> pending` isn't a legal
  `jobs.VALID_TRANSITIONS` entry and `requeue` would raise
  `InvalidTransition` for it, so the existing pending row is just
  claimed as-is instead. `requeue` otherwise only has a legal
  `-> pending` transition from matched/quarantine/inconclusive/error
  (`jobs.VALID_TRANSITIONS`) -- a job that a prior run walked all the
  way to `remediated` has no `jobs.py` transition back to `pending`, so
  `requeue` raises `InvalidTransition` for it. The harness does not work
  around this: a file whose previous run remediated it cannot be re-run
  in-place. In practice this is unreachable through the evaluate CLI
  (Task 8 forces `Settings.approval_required=True`, and
  `scoring.route()` never returns the `remediate` outcome when
  `flags.approval_required` is set, so a CLI-driven job can never reach
  `remediated`) -- it only bites a direct caller of `run_file` (a test,
  or a future non-CLI entry point) that leaves `approval_required` off.
- Claims the job directly -- `jobs.claim_for_api(session, job,
  worker_id, from_statuses=frozenset({"pending"}))` -- rather than
  `jobs.claim_next`'s "claim the oldest pending job in the whole table".
  `claim_for_api` claims the exact row `run_file` just
  created/requeued, by id, under the same fenced, rowcount-checked
  `pending -> active` UPDATE `claim_next` uses, but without either of
  `claim_next`'s costs here: needing the evaluator to be the DB's only
  writer, and (worse, for a batch run) one stray pending job anywhere in
  the table poisoning every later file's claim.
- Awaits `process_job` (which trusts the lease `run_file` just took --
  see its own docstring), then reads back the job's terminal status and
  the verdict row created after this call's start (`run_start`) -- a
  rerun's court evaluation appends a new verdict rather than replacing
  the old one, so "this run's verdict" means "the newest one, and it
  must postdate when this call began" (ties broken by id, in case two
  verdicts land in the same instant). `verdict`/`ruling` are `None` when
  `process_job` released the job to `error` with no verdict written (a
  claim-build or extraction failure) -- a legitimate, scoreable outcome
  per `process_job`'s own docstring, not a harness crash; an older
  verdict from a previous run stays in the table, but `run_start`
  filtering keeps it from being mistaken for this run's.
- Carries the claim through as `claimed_ids`: the maparr episode ids
  `process_job` resolved for the file and stored on this run's verdict
  (`verdicts.claimed_episode_ids`), empty when there is no verdict.
  `resolved.episode_ids` is Sonarr's id space and must not be compared
  against an expectation, which resolves to maparr ids.
  `evaluate.scorecard.score_file` uses it to grade a `matched` outcome. It
  deliberately does NOT come from the ruling tree: a ruling's
  `evidence["claimed"]` flags are plugin-authored (any expert can attach
  arbitrary evidence to any candidate), so trusting them as the source of
  truth for scoring would let a misbehaving or malicious plugin invert a
  PASS/FAIL verdict. The verdict column is written by the pipeline from the
  claim, never by a plugin.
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
    status, this run's verdict, and the maparr ids of the claim
    (`claimed_ids`) it was run against. `verdict`/`ruling` are `None` for
    an error release with no verdict written -- see the module docstring;
    `claimed_ids` is then empty. It is never derived from the ruling --
    see the module docstring's note on why."""

    # verdict is a detached ORM instance read before its session closed:
    # loaded column attributes survive, but touching an unloaded attribute
    # or relationship would raise DetachedInstanceError.
    job_id: int
    status: str
    verdict: Verdict | None
    ruling: dict | None
    claimed_ids: frozenset[int]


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
        if job is None:
            job = jobs.create_job(session, file_id)
        elif job.status != "pending":
            # A row from a prior run. Already-pending means a prior run
            # was killed between create_job and this claim -- leave it
            # alone (pending -> pending isn't a legal jobs.py transition,
            # so requeue would raise InvalidTransition for it). Anything
            # else is one of requeue's legal terminal statuses.
            job = jobs.requeue(session, job)
        job_id = job.id

        jobs.claim_for_api(session, job, deps.worker_id, from_statuses=frozenset({"pending"}))

    await process_job(job_id, deps)

    with deps.session_factory() as session:
        status = session.get(Job, job_id).status
        verdict = session.execute(
            select(Verdict)
            .where(Verdict.job_id == job_id, Verdict.created_at >= run_start)
            .order_by(Verdict.created_at.desc(), Verdict.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        ruling = verdict.ruling if verdict is not None else None
        claimed_ids = frozenset(verdict.claimed_episode_ids or ()) if verdict else frozenset()

    return RunOutcome(
        job_id=job_id, status=status, verdict=verdict, ruling=ruling,
        claimed_ids=claimed_ids,
    )
