"""The evaluate CLI: argument parsing, config forcing, preflight, and the
sequential per-file orchestration loop tying `answers`/`claims`/`runner`/
`scorecard` together. `__main__.py` is the only place `asyncio.run` is
called -- `main()` here is a plain coroutine, directly awaitable from an
async test with no event-loop-owning wrapper needed.

**Config forcing (`load_eval_settings`).** Loads via the normal
`config.load_settings` machinery (so env overrides / YAML parsing behave
exactly as production), then unconditionally forces `dry_run=True` and
`approval_required=True` -- an evaluate run must never mutate Sonarr or
the media library, and must never let `scoring.route()` auto-remediate
(see `runner.py`'s docstring on why that makes `remediated` unreachable
here). Three things make the whole config unusable for evaluation and
refuse with `SystemExit` naming the reason, checked in this order: a
non-default `db.dsn` (evaluation must never land in a shared/production
database -- the scratch DB is always the `state_dir` SQLite default),
non-empty `extensions.sources` (v1 scores the working tree's own court
only, never an operator's installed extensions), and anything but exactly
one `sonarr` instance (no instance selector exists yet). `assets_dir`
isn't a refusal: it's silently redirected to `<state_dir>/assets`
whenever the config leaves it at the packaged default (`/assets`, which
doesn't exist outside the container image) -- an explicit `assets_dir`
in the config is left alone.

**Preflight.** The engine degrades gracefully by design (`NullTranscriber`,
an LLM expert abstaining with "no LLM configured", ffmpeg extraction
failures) -- exactly what a resilient daemon wants and exactly what would
silently corrupt a measurement, since a degraded run scores a different
engine than the one being tuned. `preflight(settings, court_doc)` checks
the same things the engine would otherwise degrade around --
maparr answering its health endpoint (every expectation and claim is
resolved through it), ffmpeg/ffprobe on `PATH`, the configured transcriber's entry point
actually resolving (`ep.load()` only -- never calls the factory, so no
model gets constructed just to check), and an LLM provider key for every
expert node the *resolved* court wires that needs one -- and returns the
missing-prerequisite names rather than deciding what to do about them:
`main()` is what turns a non-empty list into a `SystemExit` (no
`--allow-degraded`) or threads it through to the scorecard/run log as a
recorded degradation (`--allow-degraded`). `court_doc` is the resolved
document (`--court` override or `settings.court`, whichever won) --
`preflight` runs after `bootstrap.build_engine` for exactly that reason,
and is a coroutine because the maparr check is a request.

**LLM key check.** `preflight` has no plugin registry in scope (its
signature is fixed to `(settings, court_doc)`), so it can't generically
look up a plugin's `config_model` to learn its provider-config shape.
Instead it hardcodes the two in-repo LLM-backed experts
(`subs-llm`/`transcript-llm`) and replicates their own "no LLM
configured" abstain check verbatim (see `_missing_llm_keys`): unconfigured
iff there's no `providers` failover list, no single-provider `api_key`,
and `base_url` is still the shared out-of-the-box default. A future
LLM-backed expert would need its own entry here.

**Orchestration.** `--court`'s path is threaded straight into
`bootstrap.build_engine(settings, install_extensions=False, court_path=...)`
-- never by mutating `Settings` -- so the override lives exactly where
Task 6 put it. `build_engine`'s `RuntimeError` (an unloadable court/config)
is caught and re-raised as `SystemExit(f"evaluate: {exc}")` -- every other
CLI failure is already a clean one-line message, and a `--court` typo
shouldn't be the one path that dumps a raw traceback instead.
`install_extensions=False`: the evaluator scores the working tree, not an
operator's installed extension venv (and `load_eval_settings` already
refused a non-empty `extensions.sources` regardless). One `SonarrClient`
is built from the single configured instance (`dry_run` per
`settings.dry_run`, forced true above) and wrapped in one
`claims.ClaimCache` shared across the whole run, exactly as `claims.py`'s
module docstring describes; `EngineParts.make_deps` builds the one
`PipelineDeps` every file in the run shares. Files run sequentially
(`pool_size` semantics don't apply -- see the spec's "Mechanics" section):
`claims.resolve_file` -> `maparr.show_by_sonarr` (the claimed file's show)
-> `answers.resolve_expectation` (to maparr episode ids) ->
`runner.run_file` -> `scorecard.score_file`. Both sides of that last
comparison are maparr ids: the expectation resolves through maparr, and
the claim is `verdicts.claimed_episode_ids` as `process_job` stored it.

**Per-file error handling.** Two separate `try`/`except`s, not one,
around each file -- deliberately, so a genuine engine bug can't hide
behind the same handling as an ordinary per-file skip. The resolution
step (`claims.resolve_file`/`maparr.show_by_sonarr`/`answers.resolve_expectation`)
catches `claims.ClaimError` (unresolvable claim or a show maparr doesn't know),
`MaparrError` (maparr failing mid-batch), `ValueError`
(unresolvable expectation against maparr's documents -- see below for the
distinction from a malformed expectation *tuple*), and `httpx.HTTPError`
(a Sonarr request failing mid-batch). `runner.run_file` gets its own
handler catching only `httpx.HTTPError` and `OSError` (the latter for
`hash_file()` on an unreadable local path -- `run_file`'s own docstring
notes it doesn't catch that itself) -- a bare `ValueError` is NOT caught
there, because `process_job`'s internal pydantic validation failures are
also `ValueError`s, and folding those into the same bucket as claim/
expectation resolution failures would misattribute a real engine defect
as an ordinary, silently-skipped file. Either handler prints
`evaluate: ERROR <path>: <exc>` to stderr and records a `FileScore` stub
(`job_id=-1`, `outcome` named after the exception type, `error` carrying
`str(exc)` in full, `passed=False`) rather than aborting the batch -- see
the spec's "Error handling" section and `scorecard.py`'s field-set
docstring for why the row still carries the full message, not just the
exception's type name. That per-file tolerance is specifically for
resolving an already-well-formed expectation against maparr -- a malformed expectation *tuple* (`--expect`'s syntax, or a bad
row in the answers YAML) fails `answers.parse_expectation`/
`answers.load_answers` before the per-file loop even starts, and is a
`SystemExit` like any other unusable input, not a per-file skip.

**Resource cleanup and partial-scorecard survival.** Two nested
`try`/`finally`s, not one. The outer one starts right after
`build_engine` succeeds -- before `preflight`'s possible `SystemExit` --
and its `finally` always closes `parts.refsubs_http_client` (and
`parts.maparr_http_client` and `client`, once constructed; `client` starts `None` so the `finally` can
tell whether there's anything to close) regardless of which exit path was
taken, so a failed preflight or a bad answers file can never leak the
refsubs HTTP connection pool. The inner one wraps just the per-file loop:
its `finally` prints the scorecard and (for a batch run) appends the run
log unconditionally, so if something DOES escape the two per-file
handlers above (a real bug, not one of the anticipated per-file cases),
whatever got scored before that point still reaches stdout and
`runs.jsonl` instead of being silently discarded when the exception
unwinds the loop -- only then does the original exception keep
propagating past the `finally`.

**Run log.** Per the spec ("every *batch* run appends..."), only
`--answers` runs write to `<state_dir>/runs.jsonl` via
`scorecard.append_run_log` -- a single-file run still prints its
scorecard (`--verbose` and all) but leaves the log untouched, since a
one-off spot check isn't the kind of run `--compare` is meant to trend
against. `--compare` itself never builds the engine at all -- it only
needs `settings.state_dir` to find the log, so it returns straight after
`load_eval_settings`.
"""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

import httpx

from .. import bootstrap
from ..config import Settings, load_settings
from ..dag.document import CourtDocument, CourtNode
from ..maparr import MaparrClient, MaparrError
from ..plugins.transcribers import ENTRY_POINT_GROUP as TRANSCRIBER_ENTRY_POINT_GROUP
from ..sonarr import SonarrClient
from . import answers, claims, runner, scorecard

logger = logging.getLogger(__name__)

DEFAULT_COMPARE_N = 5

# Mirrors both `subs-llm`/`transcript-llm`'s own "no LLM configured"
# abstain check -- see the module docstring's "LLM key check" section.
_LLM_PROVIDER_EXPERTS = frozenset({"subs-llm", "transcript-llm"})
_LLM_DEFAULT_BASE_URL = "https://api.openai.com/v1"


# -- config forcing -----------------------------------------------------


def load_eval_settings(config_path: Path) -> Settings:
    """Load `Settings` from `config_path`, force the two safety flags
    every evaluate run needs, and refuse to proceed when the config
    carries something evaluation must never touch. See the module
    docstring for the full contract and refusal order."""
    settings = load_settings(config_path)
    settings = settings.model_copy(update={"dry_run": True, "approval_required": True})

    if settings.db.dsn is not None:
        raise SystemExit(
            "evaluate: refusing to run with db.dsn set -- evaluation always uses "
            "the state_dir SQLite scratch DB, never a shared/production database"
        )
    if settings.extensions.sources:
        raise SystemExit(
            "evaluate: refusing to run with extensions.sources set -- evaluate "
            "scores the working tree's own court only (v1)"
        )
    if len(settings.sonarr) != 1:
        raise SystemExit(
            "evaluate: exactly one sonarr instance is required, got "
            f"{len(settings.sonarr)}"
        )

    if settings.assets_dir == Settings.model_fields["assets_dir"].default:
        settings = settings.model_copy(update={"assets_dir": settings.state_dir / "assets"})

    return settings


# -- preflight ------------------------------------------------------------


def _iter_nodes(node: CourtNode):
    yield node
    for child in node.hears:
        yield from _iter_nodes(child)


def _missing_llm_keys(court_doc: CourtDocument) -> list[str]:
    missing = []
    for node in _iter_nodes(court_doc.root):
        if node.kind != "expert" or node.plugin not in _LLM_PROVIDER_EXPERTS:
            continue
        cfg = node.config
        if (
            not cfg.get("providers")
            and not cfg.get("api_key")
            and cfg.get("base_url", _LLM_DEFAULT_BASE_URL) == _LLM_DEFAULT_BASE_URL
        ):
            missing.append(f"LLM provider key for {node.plugin!r} ({node.node_path})")
    return missing


async def preflight(
    settings: Settings, court_doc: CourtDocument, maparr: MaparrClient
) -> list[str]:
    """Missing-prerequisite names for a non-degraded run. See the module
    docstring's "Preflight" section. Never exits, never raises for a
    missing prerequisite -- `main()` decides what a non-empty result
    means."""
    missing: list[str] = []
    try:
        await maparr.health()
    except MaparrError as exc:
        missing.append(f"maparr ({exc})")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            missing.append(tool)

    transcriber_name = settings.workers.transcriber
    eps = {ep.name: ep for ep in entry_points(group=TRANSCRIBER_ENTRY_POINT_GROUP)}
    ep = eps.get(transcriber_name)
    if ep is None:
        missing.append(f"transcriber {transcriber_name!r} (no impostarr.transcribers entry point)")
    else:
        try:
            ep.load()
        except Exception as exc:
            logger.exception("preflight: transcriber %r failed to import", transcriber_name)
            missing.append(f"transcriber {transcriber_name!r} (import failed: {exc})")

    missing.extend(_missing_llm_keys(court_doc))
    return missing


# -- argument parsing -------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m impostarr.evaluate",
        description="Run the real engine against labeled media locally and "
        "score verdicts against typed expectations.",
    )
    parser.add_argument("file", nargs="?", type=Path, help="local media file to evaluate")
    parser.add_argument("--expect", type=str, help="expectation, e.g. tvdb:S05E18 or maparr:26")
    parser.add_argument("--answers", type=Path, help="batch answers YAML")
    parser.add_argument(
        "--compare",
        nargs="?",
        const=DEFAULT_COMPARE_N,
        type=int,
        metavar="N",
        help=f"show the last N runs (default {DEFAULT_COMPARE_N})",
    )
    parser.add_argument("--config", type=Path, required=True, help="impostarr config YAML")
    parser.add_argument(
        "--court", type=Path, default=None, help="override the court with a YAML document path"
    )
    parser.add_argument("--label", type=str, default=None, help="label recorded with this run")
    parser.add_argument("--verbose", action="store_true", help="print per-expert detail")
    parser.add_argument(
        "--allow-degraded",
        action="store_true",
        help="run despite a failed preflight, recording the degradation",
    )
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.expect is not None and args.file is None:
        parser.error("--expect requires FILE")
    if args.file is not None and args.expect is None:
        parser.error("FILE requires --expect")
    forms = [args.file is not None, args.answers is not None, args.compare is not None]
    if sum(forms) != 1:
        parser.error("exactly one of FILE (with --expect), --answers, or --compare is required")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    return args


# -- orchestration ----------------------------------------------------------


def _git_describe() -> str:
    # cwd anchored to this file's own directory, not the process's --
    # `git describe` still walks up to find the repo root from there, but
    # this way the result doesn't depend on where the CLI happened to be
    # invoked from.
    try:
        result = subprocess.run(
            ["git", "describe", "--always", "--dirty"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    return result.stdout.strip() or "unknown"


def _error_score(path: Path, exc: Exception) -> scorecard.FileScore:
    return scorecard.FileScore(
        job_id=-1,
        path=str(path),
        outcome=type(exc).__name__,
        passed=False,
        s_claimed=None,
        s_alt=None,
        experts=[],
        abstain_count=0,
        error_count=0,
        derived_count=0,
        duration_s=0.0,
        tokens_in=0,
        tokens_out=0,
        cost=0.0,
        error=str(exc),
    )


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_eval_settings(args.config)

    if args.compare is not None:
        log_path = settings.state_dir / "runs.jsonl"
        print(scorecard.render_compare(log_path, args.compare))
        return 0

    try:
        parts = bootstrap.build_engine(settings, install_extensions=False, court_path=args.court)
    except RuntimeError as exc:
        # Every other CLI failure is a clean SystemExit message -- an
        # unloadable court (a --court typo, a bad settings.court) gets the
        # same treatment instead of a raw traceback.
        raise SystemExit(f"evaluate: {exc}") from exc

    # From here on, parts.refsubs_http_client (and, once constructed,
    # client) must be torn down on every exit path -- including the
    # preflight-failure SystemExit below, before either resource is even
    # used for a single file. Hence the try/finally starts here, not at
    # the first per-file operation.
    client: SonarrClient | None = None
    try:
        degradations = await preflight(settings, parts.court_doc, parts.maparr)
        if degradations and not args.allow_degraded:
            raise SystemExit(
                "evaluate: preflight failed, missing: "
                + ", ".join(degradations)
                + " -- pass --allow-degraded to run anyway"
            )

        if args.answers is not None:
            try:
                entries = answers.load_answers(args.answers)
            except ValueError as exc:
                raise SystemExit(f"evaluate: {exc}") from exc
        else:
            try:
                expectation = answers.parse_expectation(args.expect)
            except ValueError as exc:
                raise SystemExit(f"evaluate: {exc}") from exc
            entries = [answers.AnswerEntry(path=args.file, expect=expectation)]

        instance_cfg = settings.sonarr[0]
        client = SonarrClient(instance_cfg.url, instance_cfg.api_key, dry_run=settings.dry_run)
        cache = claims.ClaimCache(client)
        deps = parts.make_deps(instance_cfg, worker_id="evaluate", sonarr_client=client)

        court_ref = str(args.court) if args.court is not None else settings.court
        git_describe = _git_describe()
        scores: list[scorecard.FileScore] = []
        # A second try/finally, scoped to just the per-file loop: whatever
        # scores got computed before an uncaught exception (a real bug,
        # not one of the per-file cases below) must still reach the
        # printed scorecard and the run log rather than being silently
        # discarded when that exception unwinds the loop.
        try:
            for entry in entries:
                try:
                    resolved = await claims.resolve_file(cache, instance_cfg, entry.path)
                    show = await parts.maparr.show_by_sonarr(
                        instance_cfg.name, resolved.series_id
                    )
                    if show is None:
                        raise claims.ClaimError(
                            f"show: maparr has no show for Sonarr series {resolved.series_id} "
                            f"on instance {instance_cfg.name!r}"
                        )
                    expected_ids = await answers.resolve_expectation(
                        entry.expect, parts.maparr, show["id"]
                    )
                except (claims.ClaimError, ValueError, httpx.HTTPError, MaparrError) as exc:
                    print(f"evaluate: ERROR {entry.path}: {exc}", file=sys.stderr)
                    scores.append(_error_score(entry.path, exc))
                    continue

                try:
                    outcome = await runner.run_file(deps, resolved, entry.path)
                except (httpx.HTTPError, OSError) as exc:
                    # OSError: e.g. hash_file() on an unreadable local
                    # path (run_file's own docstring -- it doesn't catch
                    # this itself). A bare ValueError is deliberately NOT
                    # caught here: process_job's internal pydantic
                    # validation failures are also ValueErrors, and
                    # lumping those in with claim/expectation resolution
                    # failures would misattribute a real engine bug as an
                    # ordinary per-file skip.
                    print(f"evaluate: ERROR {entry.path}: {exc}", file=sys.stderr)
                    scores.append(_error_score(entry.path, exc))
                    continue

                scores.append(scorecard.score_file(outcome, expected_ids, path=str(entry.path)))
        finally:
            print(
                scorecard.render(
                    args.label, git_describe, court_ref, scores, degradations,
                    verbose=args.verbose,
                )
            )
            if args.answers is not None:
                scorecard.append_run_log(
                    settings.state_dir / "runs.jsonl",
                    args.label,
                    git_describe,
                    court_ref,
                    scores,
                    degradations,
                )
    finally:
        if client is not None:
            await client.close()
        await parts.refsubs_http_client.aclose()
        await parts.maparr_http_client.aclose()

    return 0
