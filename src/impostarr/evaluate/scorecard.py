"""Scoring, run-log persistence, and text rendering for the evaluate
harness. Pure functions over `runner.RunOutcome`s and resolved
expectations (`answers.resolve_expectation`'s `frozenset[int]` output) --
no DB access, no printing; `render`/`render_compare` build strings, the
CLI (Task 8) is what prints them.

**Field-set design (owned by this module).** `FileScore` carries: `job_id`,
an optional `path` (a display label the CLI attaches -- `score_file` never
receives one, since its signature is fixed at `(outcome, expected_ids)`;
`path` is a keyword-only extra), `outcome` (the verdict's routing outcome,
or the job's terminal status when there is no verdict -- one column, not
two, matching the spec's "the job status as the outcome column" wording
for the no-verdict case), `passed`, `s_claimed`/`s_alt` (copied verbatim
from the verdict row, never recomputed), `experts` (one `ExpertScore` per
`kind="expert"` node anywhere in the ruling tree), `abstain_count`/
`error_count`/`derived_count`, and `duration_s`/`tokens_in`/`tokens_out`/
`cost` (summed across every node's `stats` in the tree, `None` treated as
zero) so `aggregate()` can total them by summing `FileScore`s alone,
without re-walking any ruling tree itself. `BatchScore` carries `total`/
`passed`, a `confusion` matrix, `expert_accuracy` (per-`node_path` top-1
counts), and the same duration/token/cost totals summed across files.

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

**Where "the claim" comes from.** `score_file` never receives the file's
claimed episode ids as a parameter (its signature is fixed at
`(outcome, expected_ids)`), so they are read back off the ruling tree
itself: the executor's claimed-key rule (`dag/executor.py`) stamps
`evidence["claimed"] = True` on every candidate that normalizes to the
job's claimed episode-id set, and appends a derived zero-confidence one
if no real candidate did -- guaranteeing at least one such candidate on
every `ok` expert node. `_claimed_ids` walks the tree depth-first and
returns the first one it finds. `route()` never returns `matched` unless
`applicable_count > 0` (an all-`None` `ScoreSheet` routes `inconclusive`),
so a `matched` outcome always has at least one `ok` expert node to find
this on.

**Top-pick mapping.** A ruling's `CandidateScore.key` is one of
`InSeriesCandidate`/`CrossSeriesCandidate`/`JunkCandidate`
(`impostarr.candidates`); `candidates.candidate_key()` turns any of the
three into its canonical hashable key -- `frozenset[int]` for in-series,
a `("cross", ...)`/`("junk",)` tuple otherwise. An expert's "top pick" is
its highest-confidence candidate's key (tie-broken by ascending
`scoring._key_repr()`, exactly `dag/adapter.py`'s tie-break), and
"equals truth" is a plain `==` against `expected_ids` -- always `False`
for a non-`frozenset` key without any special-casing, since a tuple never
equals a frozenset in Python. A `status != "ok"` expert node (abstain,
error, skipped) has no candidates at all (`NodeReport`'s own validator),
so its top pick is `None` and it never counts toward
`BatchScore.expert_accuracy`'s denominator -- it had no opinion to score.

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
works with the real Python types. `render_compare` reads the raw JSON
dicts back and formats them directly -- it never reconstructs
`FileScore`/`BatchScore` objects, since rendering is display-only and the
logged dict already carries everything `render_compare` needs.

**Degradation visibility.** `degradations` (the preflight's waived
prerequisite names, always `[]` for a clean run) is threaded verbatim
through `append_run_log` into the JSON line, and both `render` and
`render_compare` print a `DEGRADED:` line/column whenever it is
non-empty -- never silently, so a degraded run can never be mistaken for
a clean one from the scorecard alone.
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


def _claimed_ids(root: NodeReport) -> frozenset[int] | None:
    for node in _walk(root):
        for cand in node.candidates:
            if cand.evidence.get("claimed") is True:
                key = candidate_key(cand.key)
                if isinstance(key, frozenset):
                    return key
    return None


def _top_candidate(node: NodeReport):
    if not node.candidates:
        return None
    return max(
        sorted(node.candidates, key=lambda c: _key_repr(candidate_key(c.key))),
        key=lambda c: c.confidence,
    )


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
    if outcome.ruling is None:
        # A verdict exists but never ran a court (human-sourced today;
        # ruling is nullable for any future non-court verdict source too).
        return FileScore(
            job_id=outcome.job_id, path=path, outcome=verdict.outcome, passed=False,
            s_claimed=verdict.s_claimed, s_alt=verdict.s_alt, experts=[],
            abstain_count=0, error_count=0, derived_count=0,
            duration_s=0.0, tokens_in=0, tokens_out=0, cost=0.0,
        )

    root = NodeReport.model_validate(outcome.ruling)
    abstain_count, error_count, derived_count = _tree_counts(root)
    duration_s, tokens_in, tokens_out, cost = _tree_stats_totals(root)
    experts = _expert_rows(root, expected_ids)

    passed = False
    if verdict.outcome == "matched":
        claimed = _claimed_ids(root)
        passed = claimed is not None and claimed == expected_ids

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
            if expert.status != "ok":
                continue
            plugin, correct, total = expert_totals.get(expert.node_path, (expert.plugin, 0, 0))
            expert_totals[expert.node_path] = (
                plugin, correct + (1 if expert.correct else 0), total + 1,
            )

    expert_accuracy = [
        ExpertAccuracy(node_path=node_path, plugin=plugin, correct=correct, total=total)
        for node_path, (plugin, correct, total) in sorted(expert_totals.items())
    ]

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


def render(
    label: str | None,
    git_describe: str,
    court_ref: str,
    scores: list[FileScore],
    degradations: list[str],
) -> str:
    """Render one run's scorecard as plain text."""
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
        path_disp = (score.path or f"job:{score.job_id}")[:40]
        lines.append(
            f"{score.job_id:>8} {path_disp:<40} {'PASS' if score.passed else 'FAIL':<6} "
            f"{score.outcome:<12} {_fmt_score(score.s_claimed):>10} {_fmt_score(score.s_alt):>10}"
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
    if not log_path.exists():
        return "No runs recorded."
    raw_lines = [line for line in log_path.read_text().splitlines() if line.strip()]
    entries = [json.loads(line) for line in raw_lines][-last_n:]
    if not entries:
        return "No runs recorded."

    header = f"{'WHEN':<20} {'LABEL':<24} {'COURT':<16} {'GIT':<16} {'PASS':>9} {'DEGRADED':<10}"
    lines = [header]
    for entry in entries:
        batch = entry.get("batch", {})
        total = batch.get("total", 0)
        passed = batch.get("passed", 0)
        degraded = "yes" if entry.get("degradations") else ""
        lines.append(
            f"{(entry.get('timestamp') or '')[:19]:<20} "
            f"{(entry.get('label') or '')[:24]:<24} "
            f"{(entry.get('court_ref') or '')[:16]:<16} "
            f"{(entry.get('git_describe') or '')[:16]:<16} "
            f"{f'{passed}/{total}':>9} {degraded:<10}"
        )
    return "\n".join(lines)
