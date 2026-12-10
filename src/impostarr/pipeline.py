"""Worker pipeline: `process_job` runs one job through asset extraction, the
court engine, scoring/routing, verdict persistence, and remediation.

Stage caching: probe/audio/subs/frames each compute the same
`assets.extract.fingerprint()` the extractor itself would use *before*
running it, so a matching `assets` row (keyed by `(file_id, type,
input_fingerprint)`) short-circuits the actual ffmpeg/ffprobe subprocess.
subs and frames fan out into multiple output files; the expected
fingerprint list is derived from probe data (stream list / duration)
without re-running ffmpeg, and the stage is only considered "cached" when
every expected fingerprint already has a row. Transcript caching is
existence-only (no fingerprint check) per spec: any `transcript` asset row
means "already transcribed for this file", not"unchanged since transcript
was last extracted" — the audio slice is expected to be stable input.

Identification: `deps.court_doc` (a validated `dag.document.CourtDocument`)
and `deps.registry` (a `dag.loader.Registry` of loaded experts/judges) drive
`dag.executor.run_court()`, which evaluates the whole expert/judge tree for
this job -- including its own `plugin_results` caching/persistence (keyed by
node path + config fingerprint + the same asset/claimed/series-digest inputs
`_run_plugin_stage` used to fold in) and the claimed-key rule. `process_job`
no longer talks to `plugin_results` or individual plugins directly; it
builds a `dag.executor.JobContext` from the assets/claimed-ident/series-
context/asset-fingerprints it already assembled, and derives the routing
`ScoreSheet` from the resulting ruling via `dag.adapter.sheet_from_ruling()`.
The full ruling tree is also serialized onto the verdict's `ruling` column
(`NodeReport.model_dump(mode="json")`) for the inspect panel's evidence view.

Two id spaces, one boundary. `files.*` carry Sonarr's ids; everything the
court sees carries maparr's (`ClaimedIdent`, `CandidateIdent`,
`verdicts.claimed_episode_ids`, `verdicts.ruling`'s keys,
`proposed_action.target_episode_ids`, `phash_corpus.episode_ids`). This
module is where the two meet, in exactly two places: `_get_series_context`
(`maparr.show_by_sonarr` + `episodes_for_show`) and `_build_claimed_ident`
(`maparr.episodes_by_sonarr`). Neither guesses -- a Sonarr series or
episode maparr doesn't know raises `ClaimUnresolvable`, and `process_job`
fails the job to `error` with that message rather than running a court
against a claim it couldn't state. A `MaparrError` (4xx, malformed body)
takes the same path rather than falling through to the catch-all as an
"unexpected pipeline error". An outage (`MaparrUnavailable`: transport
error, timeout, 5xx) is not the job's fault: `process_job` releases it
back to `pending` and returns True so the worker backs off before claiming
again, instead of draining the whole queue into `error`. The pipeline has
no offline mode, per `maparr.py`.

Dupe detection (spec: "Dupe check"): frame-hash similarity against other
files' stored `frame_hashes` is computed and logged (`log.warning`) for
every other file scoring `hamming_similarity >= 0.9`; the best (highest
similarity) match is also persisted on the verdict as `dupe_info`
(`duplicate_of_file_id`, `similarity`, `sonarr_path`) and served via the
job detail API.

DB access is synchronous throughout this module — every `session.*` call
runs directly in the coroutine, not dispatched via `asyncio.to_thread`.
Accepted for the PoC: SQLite is single-writer regardless, and at PoC
worker-pool scale the blocked-event-loop window per query is small relative
to the ffmpeg/plugin work each job already does. Revisit (to_thread, or an
async engine) if worker concurrency against Postgres becomes a bottleneck.

Unexpected-exception handling: `process_job`'s body runs under a catch-all
that releases the job to `error` on any exception it doesn't already handle
explicitly (a stage helper bug, a scoring/routing bug, etc.), so a
deterministic bug fails the job immediately instead of leaving it `active`
until the reaper's lease timeout expires. `LeaseLost` and
`asyncio.CancelledError` are re-raised rather than swallowed — both are
the caller's (worker.py's) concern, not a pipeline failure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import xxhash
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from impostarr import jobs
from impostarr.api.events import EventBus
from impostarr.assets import extract
from impostarr.assets.transcribe import TranscribeError, Transcriber
from impostarr.config import Settings, SonarrInstance
from impostarr.dag.adapter import sheet_from_ruling
from impostarr.dag.document import CourtDocument
from impostarr.dag.executor import JobContext, run_court
from impostarr.dag.loader import Registry
from impostarr.maparr import MaparrError, MaparrUnavailable, external_ids_snapshot
from impostarr.models import Asset, File, FrameHash, Job, PhashCorpusEntry, Verdict
from impostarr.plugins.base import AssetBundle, ClaimedIdent, SeriesContext
from impostarr.remediate import Remediator
from impostarr.scoring import InstanceFlags, Remap, route
from impostarr.sonarr import SonarrClient

logger = logging.getLogger(__name__)

AUDIO_OFFSET_S = 60.0
AUDIO_DURATION_S = 900.0
FRAME_SAMPLE_N = 16
DUPLICATE_SIMILARITY_THRESHOLD = 0.9


@dataclass
class PipelineDeps:
    session_factory: sessionmaker[Session]
    sonarr_client: SonarrClient
    settings: Settings
    instance_cfg: SonarrInstance
    court_doc: CourtDocument
    registry: Registry
    transcriber: Transcriber
    refsubs: Any
    worker_id: str
    # In-process series-context cache, one `(expires_at, ctx)` entry per
    # (instance, series_id), kept for `settings.maparr.cache_ttl_s` so an
    # operator's correction in maparr reaches later jobs.
    # shortcut: a correction waits out the TTL (up to ~2x behind MaparrClient's memo);
    # call maparr.invalidate() on requeue if operators need it sooner.
    series_cache: dict[tuple[str, int], tuple[float, SeriesContext]] = field(
        default_factory=dict
    )
    series_cache_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Optional: when set, `_publish` notifies SSE subscribers at each
    # terminal point in `process_job` (Task 15). None in existing tests and
    # any caller that doesn't need live updates (default, no behavior change).
    event_bus: EventBus | None = None
    # maparr client (impostarr.maparr.MaparrClient); Any rather than the
    # concrete type to keep `PipelineDeps` free of an import edge into the
    # client module. Required in practice -- `_get_series_context` calls it
    # for every job -- but defaulted so test constructions stay terse.
    maparr: Any = None


def _publish(deps: PipelineDeps, job_id: int, status: str) -> None:
    if deps.event_bus is not None:
        deps.event_bus.publish({"type": "job_update", "job_id": job_id, "status": status})


# -- series context / claimed ident -----------------------------------------


class ClaimUnresolvable(Exception):
    """Sonarr's claim could not be stated in maparr's id space: the series
    or one of its episodes is unknown to maparr. The message names the
    instance, the Sonarr ids, and which of those two it was; `process_job`
    logs it at ERROR and moves the job to `error` through the ordinary
    `jobs.release` path. There is no per-job error text today -- `Job` has
    no column for one -- so the log line is the only place an operator can
    read *which* mapping to go add in maparr."""


async def _get_series_context(deps: PipelineDeps, series_id: int) -> SeriesContext:
    """maparr documents for the Sonarr series `series_id`. Cached per
    `(instance, sonarr series id)` for `settings.maparr.cache_ttl_s`, the
    same TTL `MaparrClient` memoises the underlying reads for."""
    key = (deps.instance_cfg.name, series_id)
    async with deps.series_cache_lock:
        cached = deps.series_cache.get(key)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        instance = deps.instance_cfg.name
        show = await deps.maparr.show_by_sonarr(instance, series_id)
        if show is None:
            raise ClaimUnresolvable(
                f"maparr does not know Sonarr series {series_id} on instance {instance!r}"
            )
        episodes = await deps.maparr.episodes_for_show(show["id"], specials=True)
        ctx = SeriesContext(
            series=show,
            episodes=episodes,
            refsubs=deps.refsubs,
            maparr=deps.maparr,
        )
        deps.series_cache[key] = (time.monotonic() + deps.settings.maparr.cache_ttl_s, ctx)
        return ctx


async def claimed_episode_docs(
    maparr: Any, instance: str, sonarr_episode_ids: list[int]
) -> list[dict[str, Any]]:
    """The maparr documents for a file's claimed Sonarr episode ids, in the
    file's own order -- the Sonarr-to-maparr crossing itself.

    All-or-nothing: one episode maparr doesn't know raises
    `ClaimUnresolvable` rather than producing a claim that silently covers
    fewer episodes than the file does. `MaparrError` propagates.

    Public because `api/routes.py` makes the same crossing when a human
    casts a verdict; a second copy would be a second wording of the same
    refusal, drifting from this one."""
    docs = await maparr.episodes_by_sonarr(instance, list(sonarr_episode_ids))
    missing = sorted(sonarr_id for sonarr_id, doc in docs.items() if doc is None)
    if missing:
        raise ClaimUnresolvable(
            f"maparr does not know Sonarr episode(s) {missing} on instance {instance!r}"
        )
    return [docs[sonarr_id] for sonarr_id in sonarr_episode_ids]


async def _build_claimed_ident(
    deps: PipelineDeps, file: File, ctx: SeriesContext
) -> ClaimedIdent:
    """Translate `file.episode_ids` (Sonarr) into maparr episode ids."""
    docs = await claimed_episode_docs(
        deps.maparr, deps.instance_cfg.name, list(file.episode_ids)
    )
    return ClaimedIdent(show=ctx.series["id"], episode_ids=[doc["id"] for doc in docs])


# -- asset stage helpers ------------------------------------------------


def _asset_row_by_fp(session: Session, file_id: int, type_: str, fp: str) -> Asset | None:
    return session.execute(
        select(Asset).where(
            Asset.file_id == file_id, Asset.type == type_, Asset.input_fingerprint == fp
        )
    ).scalar_one_or_none()


def _latest_asset(session: Session, file_id: int, type_: str) -> Asset | None:
    return (
        session.execute(
            select(Asset)
            .where(Asset.file_id == file_id, Asset.type == type_)
            .order_by(Asset.id.desc())
        )
        .scalars()
        .first()
    )


def _latest_frame_hash(session: Session, file_id: int) -> FrameHash | None:
    return (
        session.execute(
            select(FrameHash).where(FrameHash.file_id == file_id).order_by(FrameHash.id.desc())
        )
        .scalars()
        .first()
    )


def _persist_asset_row(
    session: Session, file_id: int, extracted: extract.ExtractedAsset
) -> Asset:
    row = Asset(
        file_id=file_id,
        type=extracted.type,
        path=extracted.path,
        payload=extracted.payload,
        input_fingerprint=extracted.input_fingerprint,
        tool_meta=extracted.tool_meta,
    )
    session.add(row)
    session.commit()
    return row


def _extracted_from_row(row: Asset) -> extract.ExtractedAsset:
    return extract.ExtractedAsset(
        type=row.type,
        path=row.path,
        payload=row.payload,
        input_fingerprint=row.input_fingerprint,
        tool_meta=row.tool_meta,
    )


async def _stage_probe(session: Session, file: File, path: Path) -> extract.ExtractedAsset | None:
    try:
        fp = extract.fingerprint(path, "probe", "")
    except OSError as exc:
        logger.warning("cannot fingerprint %s for probe: %s", path, exc)
        return None
    row = _asset_row_by_fp(session, file.id, "probe", fp)
    if row is not None:
        return _extracted_from_row(row)
    try:
        result = await extract.probe(path)
    except extract.ExtractError as exc:
        logger.warning("probe failed for file %s: %s", file.id, exc)
        return None
    _persist_asset_row(session, file.id, result)
    return result


async def _stage_audio(
    session: Session,
    file: File,
    path: Path,
    out_dir: Path,
    probe_asset: extract.ExtractedAsset | None,
) -> extract.ExtractedAsset | None:
    try:
        params = f"offset={AUDIO_OFFSET_S}:duration={AUDIO_DURATION_S}"
        fp = extract.fingerprint(path, "extract_audio", params)
    except OSError as exc:
        logger.warning("cannot fingerprint %s for audio: %s", path, exc)
        return None
    row = _asset_row_by_fp(session, file.id, "audio", fp)
    if row is not None:
        return _extracted_from_row(row)
    try:
        result = await extract.extract_audio(
            path,
            out_dir,
            offset_s=AUDIO_OFFSET_S,
            duration_s=AUDIO_DURATION_S,
            probe_result=probe_asset,
        )
    except extract.ExtractError as exc:
        logger.warning("audio extraction failed for file %s: %s", file.id, exc)
        return None
    _persist_asset_row(session, file.id, result)
    return result


def _expected_sub_fingerprints(path: Path, probe_payload: dict[str, Any]) -> list[str]:
    streams = probe_payload.get("streams", [])
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    fps = []
    for idx, stream in enumerate(sub_streams):
        codec = stream.get("codec_name")
        if codec not in extract.TEXT_SUB_CODECS and codec not in extract.IMAGE_SUB_CODECS:
            continue
        params = f"stream={idx}:codec={codec}"
        fps.append(extract.fingerprint(path, "extract_embedded_subs", params))
    return fps


async def _stage_subs(
    session: Session,
    file: File,
    path: Path,
    out_dir: Path,
    probe_asset: extract.ExtractedAsset | None,
) -> list[extract.ExtractedAsset] | None:
    if probe_asset is not None:
        try:
            expected_fps = _expected_sub_fingerprints(path, probe_asset.payload or {})
        except OSError:
            expected_fps = None
        if expected_fps is not None:
            if not expected_fps:
                return []
            rows = [_asset_row_by_fp(session, file.id, "subs", fp) for fp in expected_fps]
            if all(r is not None for r in rows):
                return [_extracted_from_row(r) for r in rows]  # type: ignore[arg-type]
    try:
        results = await extract.extract_embedded_subs(path, out_dir, probe_result=probe_asset)
    except extract.ExtractError as exc:
        logger.warning("subs extraction failed for file %s: %s", file.id, exc)
        return None
    for r in results:
        _persist_asset_row(session, file.id, r)
    return results


def _expected_frame_fingerprints(
    path: Path, probe_payload: dict[str, Any], n: int
) -> list[str]:
    total = float(probe_payload["format"]["duration"])
    fps = []
    for i in range(n):
        ts = (i + 0.5) / n * total
        params = f"n={n}:index={i}:ts={ts:.6f}"
        fps.append(extract.fingerprint(path, "sample_frames", params))
    return fps


async def _stage_frames(
    session: Session,
    file: File,
    path: Path,
    out_dir: Path,
    probe_asset: extract.ExtractedAsset | None,
    n: int = FRAME_SAMPLE_N,
) -> tuple[extract.FrameHashSeq | None, FrameHash | None]:
    existing_hash_row = _latest_frame_hash(session, file.id)
    if probe_asset is not None and existing_hash_row is not None:
        try:
            expected_fps = _expected_frame_fingerprints(path, probe_asset.payload or {}, n)
        except (KeyError, TypeError, ValueError, OSError):
            expected_fps = None
        if expected_fps is not None:
            rows = [_asset_row_by_fp(session, file.id, "frames", fp) for fp in expected_fps]
            if rows and all(r is not None for r in rows):
                seq = extract.FrameHashSeq(
                    algo=existing_hash_row.algo,
                    version=existing_hash_row.version,
                    timestamps=existing_hash_row.timestamps,
                    hashes=existing_hash_row.hashes,
                )
                return seq, existing_hash_row
    try:
        seq, frame_assets = await extract.sample_frames(
            path, out_dir, n=n, probe_result=probe_asset
        )
    except extract.ExtractError as exc:
        logger.warning("frame sampling failed for file %s: %s", file.id, exc)
        return None, None
    for a in frame_assets:
        _persist_asset_row(session, file.id, a)
    hash_row = existing_hash_row
    if hash_row is None:
        hash_row = FrameHash(
            file_id=file.id, algo=seq.algo, version=seq.version,
            timestamps=seq.timestamps, hashes=seq.hashes,
        )
        session.add(hash_row)
        session.commit()
    return seq, hash_row


async def _stage_transcript(
    session: Session,
    file: File,
    audio_asset: extract.ExtractedAsset | None,
    transcriber: Transcriber,
) -> dict[str, Any] | None:
    """Transcribes the audio slice and persists ABSOLUTE (whole-file)
    timestamps. Whisper's segment timestamps are relative to the slice
    `extract_audio` handed it, so `audio_asset.tool_meta["offset_s"]` (the
    slice's actual start within the file -- see `extract.extract_audio`) is
    added into every segment's start/end before the payload is stored, and
    is itself recorded on the transcript asset's own `tool_meta` for
    traceability. Falls back to `start_s` (pre-`offset_s` asset rows) or
    0.0 (missing either key) so stale/legacy `audio` asset rows don't
    crash this stage -- they just don't get shifted."""
    if audio_asset is None or audio_asset.path is None:
        return None
    existing = _latest_asset(session, file.id, "transcript")
    if existing is not None:
        return existing.payload
    try:
        result = await transcriber.transcribe(Path(audio_asset.path))
    except TranscribeError as exc:
        logger.warning("transcription failed for file %s: %s", file.id, exc)
        return None
    offset_s = float(
        audio_asset.tool_meta.get("offset_s", audio_asset.tool_meta.get("start_s", 0.0))
    )
    if offset_s:
        for seg in result.segments:
            seg.start += offset_s
            seg.end += offset_s
    payload = result.model_dump(mode="json")
    row = Asset(
        file_id=file.id,
        type="transcript",
        path=None,
        payload=payload,
        input_fingerprint=audio_asset.input_fingerprint,
        tool_meta={"offset_s": offset_s},
    )
    session.add(row)
    session.commit()
    return payload


def _check_duplicates(
    session: Session, file: File, frame_seq: extract.FrameHashSeq
) -> dict[str, Any] | None:
    """Dupe check against other files' stored frame hashes: every match
    scoring `hamming_similarity >= DUPLICATE_SIMILARITY_THRESHOLD` is
    logged, and the best (highest-similarity) match is returned for
    persistence on the verdict. `None` if no file scored above threshold."""
    others = session.execute(
        select(FrameHash).where(FrameHash.file_id != file.id)
    ).scalars().all()
    best: dict[str, Any] | None = None
    for other in others:
        other_seq = extract.FrameHashSeq(
            algo=other.algo, version=other.version,
            timestamps=other.timestamps, hashes=other.hashes,
        )
        similarity = extract.hamming_similarity(frame_seq, other_seq)
        if similarity >= DUPLICATE_SIMILARITY_THRESHOLD:
            logger.warning(
                "possible duplicate: file %s looks like file %s (similarity=%.3f)",
                file.id, other.file_id, similarity,
            )
            if best is None or similarity > best["similarity"]:
                best = {"duplicate_of_file_id": other.file_id, "similarity": similarity}
    if best is None:
        return None
    dupe_file = session.get(File, best["duplicate_of_file_id"])
    best["sonarr_path"] = dupe_file.sonarr_path if dupe_file is not None else None
    return best


# -- phash corpus --------------------------------------------------------


def _episode_docs(
    ctx: SeriesContext, episode_ids: Iterable[int], *, job_id: int
) -> list[dict[str, Any]]:
    """The maparr documents in `ctx.episodes` for `episode_ids`, in the
    context's own (aired) order.

    An id with no document is warned about individually rather than folded
    into a single "nothing matched": it means the show listing and whatever
    produced the id (the claim, or a judge's winning key) disagree about
    which episodes the show has, and knowing *which* id is the whole value
    of the log line."""
    wanted = set(episode_ids)
    docs = [doc for doc in ctx.episodes if doc.get("id") in wanted]
    missing = sorted(wanted - {doc.get("id") for doc in docs})
    if missing:
        logger.warning(
            "job %s: maparr episode(s) %s are not in show %s's episode listing",
            job_id, missing, ctx.series.get("id"),
        )
    return docs


def write_phash_corpus(
    session: Session,
    frame_hash_row: FrameHash,
    episode_docs: list[dict[str, Any]],
    confidence: float,
    source: str,
) -> None:
    """One corpus row for the maparr episodes `episode_docs` names.

    Public, and the only writer of `phash_corpus`: `api/routes.py`'s human
    `is_claimed` verdict writes the same row from the same shapes, so it
    calls this rather than keeping a second copy that drifts.

    `external_ids` is every non-Sonarr `alt` id on those documents, merged
    (`maparr.external_ids_snapshot`) -- a portability snapshot, so a row
    that travels to another library is still identifiable there without
    that library sharing our maparr instance's ids. A merge across a
    multi-episode set is deliberate and lossy in the same way the row
    itself is: the row describes one frame-hash sequence covering all of
    them, not one episode."""
    if not episode_docs:
        # `_episode_docs` already named the job and the unmatched ids.
        logger.warning("phash corpus: no episode documents, skipping the row")
        return
    external_ids: dict[str, Any] = {}
    for doc in episode_docs:
        external_ids.update(external_ids_snapshot(doc))
    entry = PhashCorpusEntry(
        frame_hash_id=frame_hash_row.id,
        external_ids=external_ids,
        episode_ids=[doc["id"] for doc in episode_docs],
        confidence=confidence,
        source=source,
    )
    session.add(entry)
    session.commit()


# -- top-level -----------------------------------------------------------


async def process_job(job_id: int, deps: PipelineDeps) -> bool:
    """Run one job through the full pipeline. `deps.worker_id` must already
    hold the job's active lease (the caller's claim) — this function trusts
    that and does not re-validate job status itself.

    The body runs under a catch-all (see module docstring): any exception
    not already handled explicitly below releases the job to `error` rather
    than leaving it `active` for the reaper. `jobs.LeaseLost` and
    `asyncio.CancelledError` are re-raised, not swallowed — both are the
    caller's (worker.py's) concern, not a pipeline failure.

    Returns True only when maparr was unreachable and the job went back to
    `pending` (see module docstring); the caller should wait before its next
    claim.
    """
    with deps.session_factory() as session:
        job = session.get(Job, job_id)
        file = session.get(File, job.file_id)

        try:
            try:
                ctx = await _get_series_context(deps, file.series_id)
                claimed = await _build_claimed_ident(deps, file, ctx)
            except MaparrUnavailable as exc:
                logger.warning("job %s: maparr unreachable, back to pending: %s", job_id, exc)
                jobs.release(session, job, "pending", deps.worker_id)
                _publish(deps, job_id, "pending")
                return True
            except (ClaimUnresolvable, MaparrError) as exc:
                logger.error("job %s: cannot resolve the claim: %s", job_id, exc)
                jobs.release(session, job, "error", deps.worker_id)
                _publish(deps, job_id, "error")
                return False

            path = Path(file.local_path)
            out_dir = deps.settings.assets_dir / str(file.id)

            probe_asset = await _stage_probe(session, file, path)
            audio_asset = await _stage_audio(session, file, path, out_dir, probe_asset)
            subs_assets = await _stage_subs(session, file, path, out_dir, probe_asset)
            frame_seq, frame_hash_row = await _stage_frames(
                session, file, path, out_dir, probe_asset
            )

            if sum(x is None for x in (probe_asset, audio_asset, subs_assets, frame_seq)) == 4:
                logger.error("job %s: all asset extraction stages failed", job_id)
                jobs.release(session, job, "error", deps.worker_id)
                _publish(deps, job_id, "error")
                return False

            transcript_payload = await _stage_transcript(
                session, file, audio_asset, deps.transcriber
            )

            dupe_info = _check_duplicates(session, file, frame_seq) if frame_seq is not None else None

            bundle = AssetBundle(
                probe=probe_asset.payload if probe_asset else None,
                audio_path=audio_asset.path if audio_asset else None,
                transcript=transcript_payload,
                sub_paths=[a.path for a in subs_assets] if subs_assets else [],
                frame_hashes=frame_seq.model_dump(mode="json") if frame_seq else None,
            )
            asset_fingerprints = {
                "probe": probe_asset.input_fingerprint if probe_asset else None,
                "audio": audio_asset.input_fingerprint if audio_asset else None,
                "subs": [a.input_fingerprint for a in subs_assets] if subs_assets else [],
                "transcript": (
                    audio_asset.input_fingerprint if transcript_payload is not None else None
                ),
                "frames": xxhash.xxh64(":".join(frame_seq.hashes).encode()).hexdigest()
                if frame_seq else None,
            }

            job_ctx = JobContext(
                job_id=job.id,
                assets=bundle,
                claimed=claimed,
                series_ctx=ctx,
                asset_fingerprints=asset_fingerprints,
            )
            ruling = await run_court(deps.court_doc, deps.registry, job_ctx, deps.session_factory)
            sheet = sheet_from_ruling(ruling, frozenset(claimed.episode_ids))
            flags = InstanceFlags(
                auto_remap=deps.instance_cfg.auto_remap,
                auto_replace=deps.instance_cfg.auto_replace,
                approval_required=deps.settings.approval_required,
            )
            decision = route(sheet, deps.settings.thresholds, flags)

            proposed_action = None
            if not decision.auto and decision.action is not None:
                proposed_action = decision.action.model_dump(mode="json")

            verdict = Verdict(
                job_id=job.id,
                s_claimed=sheet.s_claimed,
                s_alt=sheet.s_alt,
                outcome=decision.outcome,
                proposed_action=proposed_action,
                source="auto",
                dupe_info=dupe_info,
                ruling=ruling.model_dump(mode="json"),
                claimed_episode_ids=list(claimed.episode_ids),
            )
            session.add(verdict)
            session.commit()

            final_status = decision.outcome
            if decision.outcome in ("matched", "quarantine", "inconclusive"):
                jobs.release(session, job, decision.outcome, deps.worker_id)
            else:  # "remediate" -- route() only sets this outcome when auto is True.
                remediator = Remediator(
                    deps.sonarr_client, deps.instance_cfg, deps.session_factory, deps.maparr,
                    dry_run=deps.settings.dry_run, trash_cfg=deps.settings.trash,
                )
                if isinstance(decision.action, Remap):
                    await remediator.remap(
                        job, decision.action.target_episode_ids, deps.worker_id
                    )
                else:
                    await remediator.replace(job, deps.worker_id)
                with deps.session_factory() as check_session:
                    final_status = check_session.get(Job, job.id).status
            _publish(deps, job_id, final_status)

            if frame_hash_row is not None:
                threshold = deps.settings.thresholds.phash_store
                if (
                    final_status == "matched"
                    and sheet.s_claimed is not None
                    and sheet.s_claimed >= threshold
                ):
                    write_phash_corpus(
                        session, frame_hash_row,
                        _episode_docs(ctx, claimed.episode_ids, job_id=job_id),
                        sheet.s_claimed, "auto",
                    )
                elif (
                    final_status == "remediated"
                    and isinstance(decision.action, Remap)
                    and sheet.s_alt is not None
                    and sheet.s_alt >= threshold
                ):
                    write_phash_corpus(
                        session, frame_hash_row,
                        _episode_docs(
                            ctx, decision.action.target_episode_ids, job_id=job_id
                        ),
                        sheet.s_alt, "auto",
                    )
        except jobs.LeaseLost:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("job %s: unexpected pipeline error", job_id)
            if job.status == "active":
                jobs.release(session, job, "error", deps.worker_id)
                _publish(deps, job_id, "error")
    return False
