"""Remediation choreography: `replace` (delete + re-search) and `remap`
(manual-import into the correct episode slot) per the spec's "Remediation
mechanics" section.

`remap`'s `target_episode_ids` are maparr ids (per the "episode is a maparr
id" invariant elsewhere in this repo); Sonarr's manual-import API and
episode rows only know Sonarr ids. `remap` translates every target through
`maparr.episode()` -> `sonarr_episode_id()` (keyed by
`self.instance_cfg.name`) before making any Sonarr call. A target that
maparr doesn't know or that has no Sonarr entry for this instance produces
a non-mutating `remap_refused_no_sonarr_id` log step naming the offending
id(s); two targets that collapse onto the same Sonarr episode id produce a
distinct `remap_refused_ambiguous_sonarr_id` step naming both; a
`MaparrError` during any lookup produces a distinct
`remap_refused_maparr_error` step instead — the missing-mapping case needs
a human to add it in maparr, the outage case needs a retry, and operators
triage by step name. All three quarantine with zero Sonarr calls, the same
refusal shape as `episode_resolution`/`occupied_check` below.
The staged filename's numbering comes from each target's maparr document,
not the Sonarr episode row; a document missing tvdb season or episode
falls back to that target's Sonarr row numbers instead, logged as a
non-mutating `filename_numbering_fallback` step (`self._log`, not a bare
log line, so the fact lands on `verdict.remediation_log` next to
`hardlink`) — and a multi-episode remap sorts by the numbers it actually
prints (falling back per-target as needed), never by the Sonarr row's
numbers, so the two numbering systems can't disagree on episode order.
`replace` takes no episode ids and is unaffected.

Both methods run under a worker's claim on `job` (already `active`) and
require a verdict row to already exist (pipeline guarantees this). Each step
is appended to the verdict's `remediation_log` and committed before the next
step runs, so a crash mid-sequence leaves an accurate partial log. A step
failure (`SonarrError`) stops the sequence and releases the job to
`quarantine` via `jobs.release` (worker-fenced; `LeaseLost` propagates to the
caller). Full success releases the job to `remediated`.

Crash-retry semantics (decided for the PoC): remediation is non-resumable.
`reap_stale` (Task 5) will happily requeue an `active` job whose worker died
mid-remediation back to `pending`, and a future worker could then re-claim it
and call `replace`/`remap` again — but re-running Sonarr side effects
(blocklist, delete, search/import) against a job that already made partial
progress would be silently wrong, not merely redundant. Both methods guard
against this: if `verdict.remediation_log` already contains a *mutating*
step on entry, no steps are (re-)run and no API calls are made — a single
log entry records the interruption and the job is quarantined for operator
review. This converts a reap-and-redrive into a clean quarantine instead of
a misleading double-execution.

Interruption guard, precisely (see `MUTATING_STEPS`/`_is_mutating_entry`):
the guard keys on whether the log contains an entry that actually touched
Sonarr or the filesystem, not on mere non-emptiness. A log can be
non-empty without anything having been mutated — `remap`'s refusal steps
(`remap_refused_no_sonarr_id`, `remap_refused_ambiguous_sonarr_id`,
`remap_refused_maparr_error`, `occupied_check`, `episode_resolution`),
`remap`'s `filename_numbering_fallback` note, `replace`'s "no download
history" note (logged under the `mark_history_failed` step name but making
no API call), a previous guard trip itself (`interruption_guard`), or an
entirely DRY-RUN-prefixed log from a prior dry-run pass — and blocking a
retry in those cases was a bug: an operator resolving the underlying issue
(free up the occupied episode slot, fix a permissions problem, flip
dry_run off) could never get `approve` to actually retry, since the stale
refusal/note entries alone were enough to trip the old non-emptiness check.
A logged step only counts as a genuine interruption when it's in
`MUTATING_STEPS`, succeeded (`ok` True — a failed attempt didn't take
durable effect, or failed atomically enough that retrying doesn't double
anything up), and isn't DRY-RUN-prefixed. The log itself stays append-only
either way (no entries are ever cleared) — the guard just looks past the
non-mutating ones.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from impostarr import jobs
from impostarr.config import SonarrInstance, TrashConfig
from impostarr.maparr import MaparrClient, MaparrError, label_from_document, sonarr_episode_id
from impostarr.models import File, Job, TrashItem, Verdict
from impostarr.sonarr import SonarrClient, SonarrError

logger = logging.getLogger(__name__)

# Step names that represent an action able to actually touch Sonarr state
# or the filesystem — the closed set the interruption guard checks
# against. Refusal/note steps (`remap_refused_no_sonarr_id`,
# `remap_refused_ambiguous_sonarr_id`, `remap_refused_maparr_error`,
# `occupied_check`, `episode_resolution`, `filename_numbering_fallback`,
# `interruption_guard`) are deliberately absent: they never call Sonarr or
# touch a file, so their presence in a log must never block a retry.
# `manual_import` (the single combined step `remap` logs only in dry-run)
# is included for completeness but is inert in practice — dry-run entries
# are excluded by `_is_mutating_entry` regardless of step name.
MUTATING_STEPS = frozenset(
    {
        "trash",
        "hardlink",
        "mark_history_failed",
        "delete_episode_file",
        "manual_import_candidates",
        "execute_manual_import",
        "manual_import",
        "episode_search",
    }
)


def _is_mutating_entry(entry: dict) -> bool:
    """True if one `remediation_log` entry represents a step that actually
    happened against Sonarr or the filesystem.

    False for: any step not in `MUTATING_STEPS`; a step that didn't
    succeed (`ok` False); a DRY-RUN-prefixed detail (nothing was touched,
    by dry-run's own construction); and `mark_history_failed`'s "no
    download history" note specifically — that note shares its step name
    with the real blocklist call but makes no API call at all, so it's
    told apart by its detail text rather than by step name or `ok` alone.
    """
    if not entry["ok"]:
        return False
    if entry["detail"].startswith("DRY-RUN: "):
        return False
    if entry["step"] == "mark_history_failed" and "no download history exists" in entry["detail"]:
        return False
    return entry["step"] in MUTATING_STEPS


def _was_interrupted(remediation_log: list[dict]) -> bool:
    """True if `remediation_log` contains at least one genuinely mutating
    entry — see `_is_mutating_entry`. This is what `replace`/`remap` check
    on entry to decide whether to guard (quarantine without acting) instead
    of the old "log is non-empty" check, which misfired on refusal-only and
    dry-run-only logs (see this module's docstring)."""
    return any(_is_mutating_entry(entry) for entry in remediation_log)


def _log_step(session: Session, verdict: Verdict, step: str, ok: bool, detail: str) -> None:
    """Append a step to `verdict.remediation_log` and commit it.

    `remediation_log` is a `MutableList`-backed JSON column, so the in-place
    `append` is tracked and persisted by the commit.
    """
    verdict.remediation_log.append(
        {"step": step, "ok": ok, "detail": detail, "ts": datetime.now(UTC).isoformat()}
    )
    session.commit()


def _latest_verdict(session: Session, job_id: int) -> Verdict:
    verdict = (
        session.execute(
            select(Verdict).where(Verdict.job_id == job_id).order_by(Verdict.id.desc())
        )
        .scalars()
        .first()
    )
    if verdict is None:
        raise ValueError(f"job {job_id} has no verdict row")
    return verdict


class Remediator:
    """Executes remediation choreography for one Sonarr instance."""

    def __init__(
        self,
        client: SonarrClient,
        instance_cfg: SonarrInstance,
        session_factory: sessionmaker[Session],
        maparr: MaparrClient,
        dry_run: bool = False,
        trash_cfg: TrashConfig | None = None,
    ) -> None:
        self.client = client
        self.instance_cfg = instance_cfg
        self.session_factory = session_factory
        self.maparr = maparr
        self.dry_run = dry_run
        # None (the default) behaves like a disabled TrashConfig: callers
        # that don't pass one (e.g. existing tests) get the pre-trash
        # replace() behavior unchanged.
        self.trash_cfg = trash_cfg

    def _log(self, session: Session, verdict: Verdict, step: str, ok: bool, detail: str) -> None:
        """Wraps `_log_step`, prefixing `detail` with "DRY-RUN: " whenever
        this Remediator is in dry-run mode so the remediation_log audit
        trail is unmistakable even though the job still transitions to
        `remediated` normally."""
        if self.dry_run:
            detail = f"DRY-RUN: {detail}"
        _log_step(session, verdict, step, ok, detail)

    # -- replace ----------------------------------------------------------

    async def replace(self, job: Job, worker_id: str) -> None:
        """Blocklist (if grab history is known) + trash (if enabled) +
        delete + re-search.

        Step 1: `mark_history_failed` when `file.history_id` is set;
        otherwise logs an "unblocklistable" note with no API call. Step 2
        (only when `trash_cfg.enabled`): hardlink (EXDEV -> copy2) the media
        file into `<trash_cfg.dir>/<instance>/` and insert a `TrashItem`
        row, *before* asking Sonarr to delete anything — a trash
        copy/DB failure here quarantines the job without touching Sonarr,
        the same safety ordering `remap` uses for its staging hardlink (fail
        before mutating, never after). Step 3: `delete_episode_file` — its
        logged detail notes the trash retention date when trash is enabled,
        and is unchanged otherwise. Step 4: `EpisodeSearch` command. A
        `SonarrError` (or, for the trash step, an `OSError`) at any step
        stops the sequence and quarantines the job with the partial log
        preserved.
        """
        with self.session_factory() as session:
            db_job = session.get(Job, job.id)
            file = session.get(File, db_job.file_id)
            verdict = _latest_verdict(session, db_job.id)

            if _was_interrupted(verdict.remediation_log):
                self._log(
                    session,
                    verdict,
                    "interruption_guard",
                    False,
                    "remediation previously interrupted; operator review required",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            if file.history_id is not None:
                try:
                    await self.client.mark_history_failed(file.history_id)
                except SonarrError as exc:
                    self._log(session, verdict, "mark_history_failed", False, str(exc))
                    jobs.release(session, db_job, "quarantine", worker_id)
                    return
                self._log(
                    session,
                    verdict,
                    "mark_history_failed",
                    True,
                    f"history_id={file.history_id}",
                )
            else:
                self._log(
                    session,
                    verdict,
                    "mark_history_failed",
                    True,
                    "no download history exists for this file, so the release cannot be "
                    "blocklisted — deleting and re-searching only",
                )

            delete_detail_suffix = ""
            if self.trash_cfg is not None and self.trash_cfg.enabled:
                local_path = Path(file.local_path)
                trash_dir = Path(self.trash_cfg.dir) / self.instance_cfg.name
                trash_path = trash_dir / f"{local_path.name}-{db_job.id}"
                expires_at = datetime.now(UTC) + timedelta(days=self.trash_cfg.retention_days)

                if self.dry_run:
                    # No trash dir created, no hardlink/copy, no TrashItem
                    # row: nothing on disk or in the DB records a copy that
                    # was never actually made.
                    self._log(
                        session,
                        verdict,
                        "trash",
                        True,
                        f"would copy file to trash: {trash_path} (expires {expires_at.isoformat()})",
                    )
                else:
                    try:
                        trash_dir.mkdir(parents=True, exist_ok=True)
                        try:
                            os.link(local_path, trash_path)
                        except OSError as exc:
                            if exc.errno == errno.EXDEV:
                                shutil.copy2(local_path, trash_path)
                            else:
                                raise
                    except OSError as exc:
                        self._log(
                            session, verdict, "trash", False, f"{exc}; trash_path={trash_path}"
                        )
                        jobs.release(session, db_job, "quarantine", worker_id)
                        return
                    session.add(
                        TrashItem(
                            file_id=file.id,
                            job_id=db_job.id,
                            instance=self.instance_cfg.name,
                            original_path=str(local_path),
                            trash_path=str(trash_path),
                            size=file.size,
                            series_id=file.series_id,
                            episode_ids=list(file.episode_ids),
                            expires_at=expires_at,
                        )
                    )
                    self._log(
                        session,
                        verdict,
                        "trash",
                        True,
                        f"copied file to trash: {trash_path} (expires {expires_at.isoformat()})",
                    )
                delete_detail_suffix = f"; copy retained in trash until {expires_at.isoformat()}"

            try:
                await self.client.delete_episode_file(file.episode_file_id)
            except SonarrError as exc:
                self._log(session, verdict, "delete_episode_file", False, str(exc))
                jobs.release(session, db_job, "quarantine", worker_id)
                return
            self._log(
                session,
                verdict,
                "delete_episode_file",
                True,
                f"removed file via Sonarr (episode_file_id={file.episode_file_id}"
                f"{delete_detail_suffix})",
            )

            try:
                await self.client.command("EpisodeSearch", episodeIds=file.episode_ids)
            except SonarrError as exc:
                self._log(session, verdict, "episode_search", False, str(exc))
                jobs.release(session, db_job, "quarantine", worker_id)
                return
            self._log(
                session, verdict, "episode_search", True, f"episode_ids={file.episode_ids}"
            )

            jobs.release(session, db_job, "remediated", worker_id)

    # -- remap --------------------------------------------------------------

    async def remap(
        self, job: Job, target_episode_ids: frozenset[int], worker_id: str
    ) -> None:
        """Translate every `target_episode_ids` maparr id to a Sonarr
        episode id, hardlink into staging under the corrected name, delete
        the original episodeFile, then manual-import the staged copy into
        the translated Sonarr ids.

        Translation runs first: each target's maparr document supplies the
        Sonarr episode id (`sonarr_episode_id()`, keyed by
        `self.instance_cfg.name`) via a non-mutating
        `remap_refused_no_sonarr_id` refusal step if any target's document
        is unknown to maparr or lacks a Sonarr entry for this instance; two
        targets that collapse onto the same Sonarr episode id instead
        produce a distinct `remap_refused_ambiguous_sonarr_id` step; a
        `MaparrError` during any lookup produces a distinct
        `remap_refused_maparr_error` step. All three refuse with quarantine
        and zero Sonarr calls, the same shape as the other refusals below.
        The staged filename reuses each target's maparr document numbering
        (`label_from_document`) rather than the Sonarr episode row's, and
        sorts multi-episode targets by that same printed numbering; a
        document missing tvdb season or episode falls back to that
        target's Sonarr row numbers instead, logged as a non-mutating
        `filename_numbering_fallback` step.

        Defense-in-depth: refuses (quarantine, no mutating calls) if any
        target episode already has a file — routing should have prevented
        this from being called in that case. Any failure after the hardlink
        leaves the staged file in place and quarantines with the staging
        path recorded in the log.
        """
        with self.session_factory() as session:
            db_job = session.get(Job, job.id)
            file = session.get(File, db_job.file_id)
            verdict = _latest_verdict(session, db_job.id)

            if _was_interrupted(verdict.remediation_log):
                self._log(
                    session,
                    verdict,
                    "interruption_guard",
                    False,
                    "remediation previously interrupted; operator review required",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            docs_by_sonarr_id: dict[int, dict] = {}
            missing_target_ids: list[int] = []
            for target_id in sorted(target_episode_ids):
                try:
                    doc = await self.maparr.episode(target_id)
                except MaparrError as exc:
                    self._log(
                        session,
                        verdict,
                        "remap_refused_maparr_error",
                        False,
                        f"refusing remap: maparr lookup failed for target {target_id}: {exc}",
                    )
                    jobs.release(session, db_job, "quarantine", worker_id)
                    return
                sonarr_id = sonarr_episode_id(doc, self.instance_cfg.name) if doc else None
                if sonarr_id is None:
                    missing_target_ids.append(target_id)
                else:
                    docs_by_sonarr_id[sonarr_id] = doc

            if missing_target_ids:
                self._log(
                    session,
                    verdict,
                    "remap_refused_no_sonarr_id",
                    False,
                    f"refusing remap: no Sonarr episode id for target maparr episode(s) "
                    f"{missing_target_ids} on instance {self.instance_cfg.name!r}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            if len(docs_by_sonarr_id) != len(target_episode_ids):
                self._log(
                    session,
                    verdict,
                    "remap_refused_ambiguous_sonarr_id",
                    False,
                    f"refusing remap: target maparr episode(s) {sorted(target_episode_ids)} "
                    f"collapse onto {len(docs_by_sonarr_id)} distinct Sonarr episode id(s) "
                    f"{sorted(docs_by_sonarr_id)}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            sonarr_target_ids = frozenset(docs_by_sonarr_id)

            episodes = await self.client.episodes(file.series_id)
            matched_episodes = [ep for ep in episodes if ep.id in sonarr_target_ids]
            resolved_ids = {ep.id for ep in matched_episodes}
            missing_ids = sonarr_target_ids - resolved_ids
            if missing_ids:
                self._log(
                    session,
                    verdict,
                    "episode_resolution",
                    False,
                    f"refusing remap: target Sonarr episode ids not found in series "
                    f"{file.series_id}: {sorted(missing_ids)}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            occupied = [ep for ep in matched_episodes if ep.has_file]
            if occupied:
                occupied_labels = ", ".join(
                    f"S{ep.season_number:02d}E{ep.episode_number:02d}" for ep in occupied
                )
                self._log(
                    session,
                    verdict,
                    "occupied_check",
                    False,
                    f"refusing remap: target Sonarr episode(s) already have a file: "
                    f"{occupied_labels} (ids={[ep.id for ep in occupied]})",
                )
                # Routing already decided this remap was worth attempting
                # (that's why remap() was called at all) — recording the
                # target here, even though it's being refused, lets the
                # quarantined job's proposed_action still surface "what
                # would have happened" to the operator/UI, same as the
                # non-auto quarantine path already does via
                # `pipeline.process_job`.
                verdict.proposed_action = {
                    "kind": "remap",
                    "target_episode_ids": sorted(target_episode_ids),
                }
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            local_path = Path(file.local_path)
            # Numbered by the maparr document, not the Sonarr row -- a
            # target whose document has no tvdb season/episode falls back
            # to its own Sonarr row's numbers (logged below), but the sort
            # key for every target is always the number the filename will
            # print, so a multi-episode remap can't end up ordered by one
            # numbering while printing another.
            numbered_episodes = []
            for ep in matched_episodes:
                label = label_from_document(docs_by_sonarr_id[ep.id])
                ep_season = label.season if label.season is not None else ep.season_number
                ep_episode = label.episode if label.episode is not None else ep.episode_number
                if label.season is None or label.episode is None:
                    missing_parts = [
                        part
                        for part, value in (("season", label.season), ("episode", label.episode))
                        if value is None
                    ]
                    self._log(
                        session,
                        verdict,
                        "filename_numbering_fallback",
                        True,
                        f"maparr document {label.id} has no tvdb {' or '.join(missing_parts)}; "
                        f"falling back to Sonarr numbering S{ep.season_number:02d}"
                        f"E{ep.episode_number:02d} for staging",
                    )
                numbered_episodes.append((ep_season, ep_episode, ep))
            numbered_episodes.sort(key=lambda t: (t[0], t[1]))
            season = numbered_episodes[0][0]
            ep_numbers = [t[1] for t in numbered_episodes]
            ep_part = "-".join(f"E{n:02d}" for n in ep_numbers)
            sxxeyy = f"S{season:02d}{ep_part}"
            staged_name = f"{sxxeyy}{local_path.suffix}"
            staging_dir = Path(self.instance_cfg.staging_dir)
            staged_path = staging_dir / staged_name

            if self.dry_run:
                # No staging dir created, no hardlink/copy: nothing under
                # the media library is touched. The log records the path
                # that would have been staged.
                self._log(
                    session, verdict, "hardlink", True, f"preserved file data in staging: {staged_path}"
                )
            else:
                try:
                    staging_dir.mkdir(parents=True, exist_ok=True)
                    os.link(local_path, staged_path)
                except OSError as exc:
                    if exc.errno == errno.EXDEV:
                        try:
                            shutil.copy2(local_path, staged_path)
                        except OSError as copy_exc:
                            self._log(
                                session,
                                verdict,
                                "hardlink",
                                False,
                                f"{copy_exc}; staging_path={staged_path}",
                            )
                            jobs.release(session, db_job, "quarantine", worker_id)
                            return
                    else:
                        self._log(
                            session,
                            verdict,
                            "hardlink",
                            False,
                            f"{exc}; staging_path={staged_path}",
                        )
                        jobs.release(session, db_job, "quarantine", worker_id)
                        return
                self._log(
                    session, verdict, "hardlink", True, f"preserved file data in staging: {staged_path}"
                )

            try:
                await self.client.delete_episode_file(file.episode_file_id)
            except SonarrError as exc:
                self._log(
                    session,
                    verdict,
                    "delete_episode_file",
                    False,
                    f"{exc}; staging_path={staged_path}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return
            self._log(
                session,
                verdict,
                "delete_episode_file",
                True,
                f"released the mislabelled file record from Sonarr "
                f"(episode_file_id={file.episode_file_id}; file data preserved in staging)",
            )

            if self.dry_run:
                # The staged file was never created above, so the
                # candidates GET would list nothing real for it — skip both
                # the candidates fetch and the import call, and log the
                # single would-be action instead.
                self._log(
                    session,
                    verdict,
                    "manual_import",
                    True,
                    f"imported staged file as {sxxeyy} (episode ids {sorted(resolved_ids)})",
                )
                jobs.release(session, db_job, "remediated", worker_id)
                return

            try:
                candidates = await self.client.manual_import_candidates(
                    folder=str(staging_dir)
                )
            except SonarrError as exc:
                self._log(
                    session,
                    verdict,
                    "manual_import_candidates",
                    False,
                    f"{exc}; staging_path={staged_path}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return

            match = next(
                (c for c in candidates if Path(c.path).name == staged_path.name), None
            )
            if match is None:
                self._log(
                    session,
                    verdict,
                    "manual_import_candidates",
                    False,
                    f"no candidate matched staged file {staged_path.name}; "
                    f"staging_path={staged_path}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return
            self._log(
                session,
                verdict,
                "manual_import_candidates",
                True,
                f"matched candidate path={match.path}",
            )

            files_payload = [
                {
                    "path": match.path,
                    "seriesId": file.series_id,
                    "episodeIds": sorted(resolved_ids),
                    "quality": match.quality,
                    "languages": match.languages,
                }
            ]
            try:
                await self.client.execute_manual_import(files_payload, import_mode="move")
            except SonarrError as exc:
                self._log(
                    session,
                    verdict,
                    "execute_manual_import",
                    False,
                    f"{exc}; staging_path={staged_path}",
                )
                jobs.release(session, db_job, "quarantine", worker_id)
                return
            self._log(
                session,
                verdict,
                "execute_manual_import",
                True,
                f"imported staged file as {sxxeyy} (episode ids {sorted(resolved_ids)})",
            )

            jobs.release(session, db_job, "remediated", worker_id)
