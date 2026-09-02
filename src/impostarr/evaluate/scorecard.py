"""Scoring, run-log persistence, and text rendering for the evaluate
harness. Pure functions over `runner.RunOutcome`s and resolved
expectations (`answers.resolve_expectation`'s `frozenset[int]` output) --
no DB access, no printing; `render`/`render_compare` build strings, the
CLI (Task 8) is what prints them.

**Field-set design (owned by this module).** `FileScore` carries: `job_id`,
an optional `path` (a display label the CLI attaches after scoring --
`score_file`'s own two positional arguments are exactly `(outcome,
expected_ids)` per the plan; `path` is a keyword-only extra with no effect
on scoring, display only), `outcome` (the verdict's routing outcome, or
the job's terminal status when there is no verdict -- one column, not
two, matching the spec's "the job status as the outcome column" wording
for the no-verdict case), `passed`, `s_claimed`/`s_alt` (copied verbatim
from the verdict row, never recomputed), `experts` (one `ExpertScore` per
`kind="expert"` node anywhere in the ruling tree), `abstain_count`/
`error_count`/`derived_count`, `duration_s`/`tokens_in`/`tokens_out`/
`cost` (summed across every node's `stats` in the tree, `None` treated as
zero) so `aggregate()` can total them by summing `FileScore`s alone,
without re-walking any ruling tree itself, and `error` (`None` for every
row `score_file` itself produces -- it always has a verdict or a terminal
job status to report; set only by the CLI's per-file exception handler,
which has no verdict at all to build a `FileScore` from, carrying the
exception's full `str()` so the reason survives in the printed scorecard
and the run log, not just the terser `outcome` column naming the
exception type). `BatchScore` carries `total`/`passed`, a `confusion`
matrix, `expert_accuracy` (per-`node_path` top-1 counts), and the same
duration/token/cost totals summed across files.

**PASS/FAIL rule.** PASS is defined only for a `matched` outcome: id-set
equality between the file's *claim* (what Sonarr already says the file
is) and the expectation. Every other outcome -- `quarantine`,
`inconclusive`, and (unreachable through the evaluate CLI, which forces
`approval_required=True` -- see `runner.py`'s docstring) `remediate` --
is FAIL by construction, because none of them assert a specific,
comparable identity as confidently as a claim does: quarantine and
inconclusive explicitly decline to decide, and a `remediate` verdict's
`proposed_action` is only ever populated for the *quarantine* path
(`pipeline.py`'s `not decision.auto` guard) so there is nothing on the
verdict row itself to compare for an auto-remediated one anyway.

**Where "the claim" comes from.** `score_file` reads `outcome.claimed_ids`
-- `runner.RunOutcome`'s field carrying the resolved Sonarr claim
(`claims.ResolvedFile.episode_ids`, threaded through by `run_file`) --
rather than deriving it from the ruling tree. An earlier version of this
module instead walked the tree for a `CandidateScore` with
`evidence["claimed"] = True` and trusted that as the claim; that was
unsound, because `evidence` is plugin-authored (any expert can attach
arbitrary keys to any candidate it reports, including a rogue
`claimed: True` on the wrong key), so a misbehaving or malicious plugin
could invert a PASS/FAIL grade. `claimed_ids` is production truth from
Sonarr, resolved before the court ever runs, and is never something the
court measured or reported -- see `runner.py`'s docstring for the full
argument. Compare `dag/adapter.py`'s `sheet_from_ruling()`, which takes
its claimed key as a parameter from job context for exactly the same
reason, never derived from the tree it's scoring.

**Top-pick mapping.** A ruling's `CandidateScore.key` is one of
`InSeriesCandidate`/`CrossSeriesCandidate`/`JunkCandidate`
(`impostarr.candidates`); `candidates.candidate_key()` turns any of the
three into its canonical hashable key -- `frozenset[int]` for in-series,
a `("cross", ...)`/`("junk",)` tuple otherwise. An expert's "top pick" is
its highest-confidence NON-derived candidate's key (tie-broken by
ascending `scoring._key_repr()`, exactly `dag/adapter.py`'s tie-break).
Two cases are deliberately excluded and score `None` instead of a key:
`derived=True` candidates (the executor's claimed-key-rule synthetic
zero, `dag/executor.py`) never enter consideration at all, and if every
remaining real candidate has `confidence == 0.0` the top pick is also
`None` -- an all-derived node never actually looked at anything, and an
all-zero-confidence node never favored one candidate over another, so
counting either as "picked the claimed key" would silently score a
non-functional expert as 100% accurate on a correctly-filed library.
"equals truth" is a plain `==` against `expected_ids` -- always `False`
for a non-`frozenset` key without any special-casing, since a tuple never
equals a frozenset in Python. A `status != "ok"` expert node (abstain,
error, skipped) has no candidates at all (`NodeReport`'s own validator)
and so likewise has no top pick. `BatchScore.expert_accuracy`'s
denominator is exactly "nodes with a non-`None` top pick" -- whatever the
reason, a `None` top pick means no opinion to score.

**Derived counting.** `derived_count` is the number of `CandidateScore`s
with `derived=True` anywhere in the tree (any status, any kind) -- almost
always the claimed-key rule's synthetic zero, but the field doesn't
assume that's the only source. `abstain_count`/`error_count` are node
counts (`status in {"abstain", "error"}`), any kind, anywhere in the tree.

**Run log / JSON shape.** `append_run_log` appends one JSON line per call
to the given path (the CLI derives `<state_dir>/runs.jsonl`, per the
spec). `CandidateKey` values (frozensets, tuples) aren't JSON-native, so
`_jsonify` recursively converts them (frozenset -> sorted list, tuple ->
list) at the log-writing boundary only; every in-memory computation above
works with the real Python types. `aggregate()` returns `confusion` with
both outer `PASS`/`FAIL` keys always present and each inner outcome-name
key in sorted order, so two runs with identical counts produce
byte-identical `confusion` JSON regardless of what order the files were
scored in. `render_compare` reads the raw JSON dicts back and formats
them directly -- it never reconstructs `FileScore`/`BatchScore` objects,
since rendering is display-only and the logged dict already carries
everything `render_compare` needs.

**Verbose rendering.** `render(..., verbose=True)` (Task 8's `--verbose`
flag's home) additionally prints, under each file's summary row, its
abstain/error/derived counts and one line per expert (`node_path`,
`plugin`, `status`, `top_pick` formatted via `scoring._key_repr()`,
`correct`, `cached`) -- exactly the per-file detail `score_file` computes
but the default table omits, per the spec's "the scorecard is the
artifact" framing.

**Degradation visibility.** `degradations` (the preflight's waived
prerequisite names, always `[]` for a clean run) is threaded verbatim
through `append_run_log` into the JSON line. `render` prints a
`DEGRADED:` line naming them whenever the list is non-empty;
`render_compare`'s DEGRADED column does the same (comma-joined,
truncated) rather than a bare yes/no flag, so which prerequisite was
waived is visible without re-opening the log. Neither ever renders
silently, so a degraded run can never be mistaken for a clean one from
the scorecard alone.

**Formatting notes.** `render`'s PATH column and `render_compare`'s
COURT column truncate long values from the LEFT (`_truncate_left`,
keeping the tail), so a deeply-nested file path or court-YAML path keeps
its meaningful filename instead of losing it to a right-truncated
ellipsis. `render_compare(log_path, last_n)` guards `last_n <= 0`
explicitly rather than falling through to Python's `list[-0:]` quirk
(`-0 == 0`, so a naive `entries[-last_n:]` would return everything, not
nothing, for `last_n=0`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..candidates import candidate_key
from ..dag.report import NodeReport
from ..scoring import CandidateKey, _key_repr
from .runner import RunOutcome


@dataclass(frozen=True)
class ExpertScore:
    """One `kind="expert"` node's contribution to a file's score."""

    node_path: str
    plugin: str
    status: str
    top_pick: CandidateKey | None
    correct: bool
    cached: bool | None


@dataclass(frozen=True)
class FileScore:
    """One file's scorecard row. See the module docstring for the field
    choices."""

    job_id: int
    outcome: str
    passed: bool
    s_claimed: float | None
    s_alt: float | None
    experts: list[ExpertScore]
    abstain_count: int
    error_count: int
    derived_count: int
    duration_s: float
    tokens_in: int
    tokens_out: int
    cost: float
    path: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ExpertAccuracy:
    """Top-1 accuracy for one `node_path` across a batch of files."""

    node_path: str
    plugin: str
    correct: int
    total: int


@dataclass(frozen=True)
class BatchScore:
    """Aggregate over a batch of `FileScore`s. See the module docstring
    for the field choices."""

    total: int
    passed: int
    confusion: dict[str, dict[str, int]]
    expert_accuracy: list[ExpertAccuracy] = field(default_factory=list)
    duration_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0


def _walk(node: NodeReport):
    yield node
    for child in node.children:
        yield from _walk(child)


def _top_candidate(node: NodeReport):
    """The node's highest-confidence non-derived candidate, tie-broken by
    ascending key-repr -- or `None` if it reported no real candidates at
    all, or every real candidate it reported was zero-confidence. See the
    module docstring's "Top-pick mapping" section for why both of those
    count as "no pick", not "picked the claimed key"."""
    real = [c for c in node.candidates if not c.derived]
    if not real:
        return None
    top = max(
        sorted(real, key=lambda c: _key_repr(candidate_key(c.key))),
        key=lambda c: c.confidence,
    )
    if top.confidence == 0.0:
        return None
    return top


def _expert_rows(root: NodeReport, expected_ids: frozenset[int]) -> list[ExpertScore]:
    rows = []
    for node in _walk(root):
        if node.kind != "expert":
            continue
        top = _top_candidate(node)
        top_key = candidate_key(top.key) if top is not None else None
        rows.append(
            ExpertScore(
                node_path=node.node_path,
                plugin=node.plugin,
                status=node.status,
                top_pick=top_key,
                correct=top_key is not None and top_key == expected_ids,
                cached=node.stats.cached,
            )
        )
    return rows


def _tree_counts(root: NodeReport) -> tuple[int, int, int]:
    abstain = error = derived = 0
    for node in _walk(root):
        if node.status == "abstain":
            abstain += 1
        elif node.status == "error":
            error += 1
        derived += sum(1 for c in node.candidates if c.derived)
    return abstain, error, derived


def _tree_stats_totals(root: NodeReport) -> tuple[float, int, int, float]:
    duration_s = tokens_in = tokens_out = 0
    cost = 0.0
    for node in _walk(root):
        stats = node.stats
        duration_s += stats.duration_s or 0.0
        tokens_in += stats.tokens_in or 0
        tokens_out += stats.tokens_out or 0
        cost += stats.cost or 0.0
    return duration_s, tokens_in, tokens_out, cost


def score_file(
    outcome: RunOutcome, expected_ids: frozenset[int], *, path: str | None = None
) -> FileScore:
    """Score one `RunOutcome` against a resolved expectation. See the
    module docstring for the PASS/FAIL rule and every other design
    choice. `path` is an optional display label the CLI attaches --
    `score_file` never derives one itself."""
    if outcome.verdict is None:
        # No verdict at all: process_job released the job to a terminal
        # status (e.g. "error") without ever reaching the court. There is
        # nothing to score beyond that status.
        return FileScore(
            job_id=outcome.job_id, path=path, outcome=outcome.status, passed=False,
            s_claimed=None, s_alt=None, experts=[], abstain_count=0, error_count=0,
            derived_count=0, duration_s=0.0, tokens_in=0, tokens_out=0, cost=0.0,
        )

    verdict = outcome.verdict
    # claimed_ids is production truth (see the module docstring), so PASS
    # is computable whether or not a ruling exists.
    passed = verdict.outcome == "matched" and outcome.claimed_ids == expected_ids

    if outcome.ruling is None:
        # A verdict exists but never ran a court (human-sourced today;
        # ruling is nullable for any future non-court verdict source too).
        return FileScore(
            job_id=outcome.job_id, path=path, outcome=verdict.outcome, passed=passed,
            s_claimed=verdict.s_claimed, s_alt=verdict.s_alt, experts=[],
            abstain_count=0, error_count=0, derived_count=0,
            duration_s=0.0, tokens_in=0, tokens_out=0, cost=0.0,
        )

    root = NodeReport.model_validate(outcome.ruling)
    abstain_count, error_count, derived_count = _tree_counts(root)
    duration_s, tokens_in, tokens_out, cost = _tree_stats_totals(root)
    experts = _expert_rows(root, expected_ids)

    return FileScore(
        job_id=outcome.job_id, path=path, outcome=verdict.outcome, passed=passed,
        s_claimed=verdict.s_claimed, s_alt=verdict.s_alt, experts=experts,
        abstain_count=abstain_count, error_count=error_count, derived_count=derived_count,
        duration_s=duration_s, tokens_in=tokens_in, tokens_out=tokens_out, cost=cost,
    )


def aggregate(scores: list[FileScore]) -> BatchScore:
    """Aggregate a batch of `FileScore`s. See the module docstring for
    the confusion-matrix and accuracy shapes."""
    confusion: dict[str, dict[str, int]] = {"PASS": {}, "FAIL": {}}
    expert_totals: dict[str, tuple[str, int, int]] = {}
    duration_s = cost = 0.0
    tokens_in = tokens_out = 0

    for score in scores:
        bucket = "PASS" if score.passed else "FAIL"
        confusion[bucket][score.outcome] = confusion[bucket].get(score.outcome, 0) + 1
        duration_s += score.duration_s
        tokens_in += score.tokens_in
        tokens_out += score.tokens_out
        cost += score.cost
        for expert in score.experts:
            # A `None` top pick means no opinion to score, regardless of
            # *why* -- non-ok status, all-derived, or all-zero-confidence
            # (see `_top_candidate`'s docstring) -- so it never enters the
            # denominator.
            if expert.top_pick is None:
                continue
            plugin, correct, total = expert_totals.get(expert.node_path, (expert.plugin, 0, 0))
            expert_totals[expert.node_path] = (
                plugin, correct + (1 if expert.correct else 0), total + 1,
            )

    expert_accuracy = [
        ExpertAccuracy(node_path=node_path, plugin=plugin, correct=correct, total=total)
        for node_path, (plugin, correct, total) in sorted(expert_totals.items())
    ]
    # Sorted (both the fixed outer PASS/FAIL keys and each inner
    # outcome-name key) for a byte-stable runs.jsonl -- see the module
    # docstring's "Run log / JSON shape" section.
    confusion = {bucket: dict(sorted(inner.items())) for bucket, inner in confusion.items()}

    return BatchScore(
        total=len(scores),
        passed=sum(1 for s in scores if s.passed),
        confusion=confusion,
        expert_accuracy=expert_accuracy,
        duration_s=duration_s,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost=cost,
    )


def _jsonify(value: Any) -> Any:
    """Recursively convert a `CandidateKey` (frozenset/tuple) into
    JSON-native lists. See the module docstring's "Run log / JSON shape"
    section."""
    if isinstance(value, frozenset):
        return sorted(value)
    if isinstance(value, (tuple, list)):
        return [_jsonify(v) for v in value]
    return value


def _file_score_json(score: FileScore) -> dict[str, Any]:
    return {
        "job_id": score.job_id,
        "path": score.path,
        "outcome": score.outcome,
        "passed": score.passed,
        "error": score.error,
        "s_claimed": score.s_claimed,
        "s_alt": score.s_alt,
        "abstain_count": score.abstain_count,
        "error_count": score.error_count,
        "derived_count": score.derived_count,
        "duration_s": score.duration_s,
        "tokens_in": score.tokens_in,
        "tokens_out": score.tokens_out,
        "cost": score.cost,
        "experts": [
            {
                "node_path": e.node_path,
                "plugin": e.plugin,
                "status": e.status,
                "top_pick": _jsonify(e.top_pick),
                "correct": e.correct,
                "cached": e.cached,
            }
            for e in score.experts
        ],
    }


def _batch_score_json(batch: BatchScore) -> dict[str, Any]:
    return {
        "total": batch.total,
        "passed": batch.passed,
        "confusion": batch.confusion,
        "expert_accuracy": [
            {
                "node_path": ea.node_path, "plugin": ea.plugin,
                "correct": ea.correct, "total": ea.total,
            }
            for ea in batch.expert_accuracy
        ],
        "duration_s": batch.duration_s,
        "tokens_in": batch.tokens_in,
        "tokens_out": batch.tokens_out,
        "cost": batch.cost,
    }


def append_run_log(
    path: Path,
    label: str | None,
    git_describe: str,
    court_ref: str,
    scores: list[FileScore],
    degradations: list[str],
) -> None:
    """Append one JSON line describing this run to `path` (the CLI's
    `<state_dir>/runs.jsonl`). `degradations` is always recorded, even
    when empty, so `render_compare` can distinguish "no degradations" from
    "degradations not recorded"."""
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "label": label,
        "git_describe": git_describe,
        "court_ref": court_ref,
        "degradations": list(degradations),
        "files": [_file_score_json(s) for s in scores],
        "batch": _batch_score_json(aggregate(scores)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _fmt_score(value: float | None) -> str:
    return f"{value:.3f}" if value is not None else "-"


def _fmt_key(key: CandidateKey | None) -> str:
    return _key_repr(key) if key is not None else "-"


def _truncate_left(text: str, width: int) -> str:
    """Truncate `text` to `width` characters, keeping the RIGHT end -- a
    file path's meaningful tail (the filename) survives; a long parent
    directory gets the ellipsis instead. See the module docstring's
    "Formatting notes" section."""
    if len(text) <= width:
        return text
    return "…" + text[-(width - 1):]


def _truncate_right(text: str, width: int) -> str:
    """Truncate `text` to `width` characters, keeping the LEFT end -- for
    a comma-joined list (the DEGRADED column) the first-named item, not
    the tail, is what a reader needs to see; a right-truncated ellipsis
    keeps it intact instead of mangling it."""
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def render(
    label: str | None,
    git_describe: str,
    court_ref: str,
    scores: list[FileScore],
    degradations: list[str],
    *,
    verbose: bool = False,
) -> str:
    """Render one run's scorecard as plain text. `verbose=True` (Task 8's
    `--verbose`) additionally prints each file's per-expert rows and
    abstain/error/derived counts -- see the module docstring."""
    batch = aggregate(scores)
    lines = [
        f"Run: {label or '(unlabeled)'}  court={court_ref}  git={git_describe}",
    ]
    if degradations:
        lines.append(f"DEGRADED: {', '.join(degradations)}")
    lines.append("")
    lines.append(
        f"{'JOB':>8} {'PATH':<40} {'RESULT':<6} {'OUTCOME':<12} "
        f"{'S_CLAIMED':>10} {'S_ALT':>10}"
    )
    for score in scores:
        path_disp = _truncate_left(score.path or f"job:{score.job_id}", 40)
        lines.append(
            f"{score.job_id:>8} {path_disp:<40} {'PASS' if score.passed else 'FAIL':<6} "
            f"{score.outcome:<12} {_fmt_score(score.s_claimed):>10} {_fmt_score(score.s_alt):>10}"
        )
        if verbose:
            if score.error:
                lines.append(f"    error: {score.error}")
            lines.append(
                f"    abstain={score.abstain_count} error={score.error_count} "
                f"derived={score.derived_count}"
            )
            for e in score.experts:
                lines.append(
                    f"    expert {e.node_path} ({e.plugin}) status={e.status} "
                    f"top_pick={_fmt_key(e.top_pick)} correct={e.correct} cached={e.cached}"
                )
    lines.append("")
    lines.append(f"Totals: {batch.passed}/{batch.total} passed")
    lines.append("Confusion (result x outcome):")
    for bucket in ("PASS", "FAIL"):
        for outcome_name, count in sorted(batch.confusion[bucket].items()):
            lines.append(f"  {bucket:<5} {outcome_name:<12} {count}")
    lines.append("Per-expert top-1 accuracy:")
    for ea in batch.expert_accuracy:
        accuracy = f"{ea.correct}/{ea.total}" if ea.total else "n/a"
        lines.append(f"  {ea.node_path} ({ea.plugin}): {accuracy}")
    lines.append(
        f"duration={batch.duration_s:.1f}s tokens_in={batch.tokens_in} "
        f"tokens_out={batch.tokens_out} cost={batch.cost:.4f}"
    )
    return "\n".join(lines)


def render_compare(log_path: Path, last_n: int) -> str:
    """Render the last `last_n` runs from `log_path` side by side. Reads
    the raw JSON dicts `append_run_log` wrote -- no `FileScore`/
    `BatchScore` reconstruction, since rendering only ever displays what
    was logged."""
    if last_n <= 0:
        return "No runs requested."
    if not log_path.exists():
        return "No runs recorded."
    raw_lines = [line for line in log_path.read_text().splitlines() if line.strip()]
    entries = [json.loads(line) for line in raw_lines][-last_n:]
    if not entries:
        return "No runs recorded."

    header = f"{'WHEN':<20} {'LABEL':<24} {'COURT':<16} {'GIT':<16} {'PASS':>9} {'DEGRADED':<24}"
    lines = [header]
    for entry in entries:
        batch = entry.get("batch", {})
        total = batch.get("total", 0)
        passed = batch.get("passed", 0)
        degraded = _truncate_right(", ".join(entry.get("degradations") or []), 24)
        lines.append(
            f"{(entry.get('timestamp') or '')[:19]:<20} "
            f"{(entry.get('label') or '')[:24]:<24} "
            f"{_truncate_left(entry.get('court_ref') or '', 16):<16} "
            f"{(entry.get('git_describe') or '')[:16]:<16} "
            f"{f'{passed}/{total}':>9} {degraded:<24}"
        )
    return "\n".join(lines)
