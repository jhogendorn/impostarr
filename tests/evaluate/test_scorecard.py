"""Tests for `impostarr.evaluate.scorecard`: pure scoring over
`RunOutcome`s and expectations, run-log persistence, and text rendering.

Ruling-tree fixtures are built the same way `tests/test_adapter.py` and
`tests/api/test_routes.py` build them -- real `NodeReport`/`CandidateScore`
models, dumped with `model_dump(mode="json")` so the fixtures are exactly
the shape a verdict's `ruling` column actually stores.
"""

from __future__ import annotations

import json

from impostarr.candidates import InSeriesCandidate, JunkCandidate
from impostarr.dag.report import CandidateScore, NodeReport, NodeStats
from impostarr.evaluate.runner import RunOutcome
from impostarr.evaluate.scorecard import (
    BatchScore,
    ExpertScore,
    FileScore,
    aggregate,
    append_run_log,
    render,
    render_compare,
    score_file,
)
from impostarr.models import Verdict

CLAIMED = frozenset({101})
ALT = frozenset({102})


def IN(episode_ids: frozenset[int]) -> InSeriesCandidate:
    return InSeriesCandidate(episode_ids=episode_ids)


def _leaf(
    node_path: str,
    plugin: str,
    *,
    status: str = "ok",
    candidates: list[CandidateScore] | None = None,
    cached: bool | None = None,
    duration_s: float | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost: float | None = None,
) -> NodeReport:
    return NodeReport(
        node_path=node_path,
        plugin=plugin,
        kind="expert",
        status=status,
        candidates=candidates or [],
        stats=NodeStats(
            cached=cached, duration_s=duration_s, tokens_in=tokens_in,
            tokens_out=tokens_out, cost=cost,
        ),
    )


def _tree(*, top_pick_wrong: bool = False) -> NodeReport:
    """One judge root over five experts: a correct-top-pick expert, a
    wrong-top-pick expert (unless `top_pick_wrong` toggles which candidate
    scores highest), an abstain, an error, and a claimed-key-rule derived
    expert (no real candidate landed on the claimed key, so the executor's
    derived zero is the expert's only candidate)."""
    whisper = _leaf(
        "court[0].hears[0]", "whisper-subs",
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True})],
        cached=False, duration_s=1.0, tokens_in=10, tokens_out=5, cost=0.01,
    )
    subs_llm_candidates = (
        [
            CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True}),
            CandidateScore(key=IN(ALT), confidence=0.3, evidence={}),
        ]
        if top_pick_wrong
        else [
            CandidateScore(key=IN(ALT), confidence=0.9, evidence={}),
            CandidateScore(key=IN(CLAIMED), confidence=0.1, evidence={"claimed": True}),
        ]
    )
    subs_llm = _leaf(
        "court[0].hears[1]", "subs-llm", candidates=subs_llm_candidates, cached=True,
    )
    abstained = _leaf("court[0].hears[2]", "fake-expert", status="abstain")
    errored = _leaf("court[0].hears[3]", "broken-expert", status="error")
    derived = _leaf(
        "court[0].hears[4]", "derived-expert",
        candidates=[
            CandidateScore(
                key=IN(CLAIMED), confidence=0.0, derived=True, evidence={"claimed": True}
            )
        ],
        cached=False,
    )
    return NodeReport(
        node_path="court[0]",
        plugin="logodds",
        kind="judge",
        status="ok",
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.9, evidence={"claimed": True}),
            CandidateScore(key=IN(ALT), confidence=0.3, evidence={}),
        ],
        children=[whisper, subs_llm, abstained, errored, derived],
    )


def _verdict(*, outcome: str, s_claimed=None, s_alt=None, ruling: dict | None = None) -> Verdict:
    return Verdict(
        job_id=1, outcome=outcome, source="auto", s_claimed=s_claimed, s_alt=s_alt, ruling=ruling
    )


def _outcome(
    *,
    job_id=1,
    status: str,
    verdict: Verdict | None,
    ruling: dict | None,
    claimed_ids: frozenset[int] = CLAIMED,
) -> RunOutcome:
    return RunOutcome(
        job_id=job_id, status=status, verdict=verdict, ruling=ruling, claimed_ids=claimed_ids
    )


# -- score_file -------------------------------------------------------------


def test_matched_with_correct_claim_passes():
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="matched", s_claimed=0.9, s_alt=0.3, ruling=ruling)
    outcome = _outcome(status="matched", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.passed is True
    assert score.outcome == "matched"
    assert score.s_claimed == 0.9
    assert score.s_alt == 0.3
    assert score.job_id == 1


def test_matched_with_wrong_expectation_fails():
    # The file's actual Sonarr claim (read off the ruling's claimed-flagged
    # candidate) is CLAIMED, but the operator's expectation says ALT --
    # the engine confirmed the current filing, which is wrong.
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="matched", s_claimed=0.9, s_alt=0.3, ruling=ruling)
    outcome = _outcome(status="matched", verdict=verdict, ruling=ruling)

    score = score_file(outcome, ALT)

    assert score.passed is False
    assert score.outcome == "matched"


def test_quarantine_never_passes_even_if_claim_matches():
    # Quarantine never asserts a specific identity -- it hands the
    # decision to a human -- so it can't PASS regardless of id overlap.
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", s_claimed=0.5, s_alt=0.3, ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.passed is False
    assert score.outcome == "quarantine"


def test_inconclusive_never_passes():
    ruling = NodeReport(
        node_path="court[0]", plugin="logodds", kind="judge", status="abstain",
    ).model_dump(mode="json")
    verdict = _verdict(outcome="inconclusive", ruling=ruling)
    outcome = _outcome(status="inconclusive", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.passed is False
    assert score.outcome == "inconclusive"
    assert score.s_claimed is None


def test_no_verdict_error_scores_fail_with_job_status_as_outcome():
    outcome = _outcome(status="error", verdict=None, ruling=None)

    score = score_file(outcome, CLAIMED)

    assert score.passed is False
    assert score.outcome == "error"
    assert score.experts == []
    assert score.s_claimed is None
    assert score.s_alt is None
    assert score.abstain_count == 0
    assert score.error_count == 0
    assert score.derived_count == 0


def test_verdict_without_ruling_still_scores_via_claimed_ids():
    # Human-sourced verdicts (or any future non-court verdict) never ran a
    # court -- ruling stays None even though a verdict row exists. PASS/FAIL
    # is still computable, though: claimed_ids lives on RunOutcome, not the
    # ruling, so a matched outcome with no ruling can still be graded.
    verdict = _verdict(outcome="matched", s_claimed=None, s_alt=None, ruling=None)
    outcome = _outcome(status="matched", verdict=verdict, ruling=None, claimed_ids=CLAIMED)

    score = score_file(outcome, CLAIMED)

    assert score.passed is True
    assert score.outcome == "matched"
    assert score.experts == []


def test_verdict_without_ruling_fails_when_claim_mismatches_expectation():
    verdict = _verdict(outcome="matched", ruling=None)
    outcome = _outcome(status="matched", verdict=verdict, ruling=None, claimed_ids=CLAIMED)

    score = score_file(outcome, ALT)

    assert score.passed is False
    assert score.experts == []


def test_abstain_error_derived_counts():
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.abstain_count == 1
    assert score.error_count == 1
    assert score.derived_count == 1


def test_per_expert_top_pick_and_correctness_and_cached():
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)
    by_path = {e.node_path: e for e in score.experts}

    whisper = by_path["court[0].hears[0]"]
    assert whisper.plugin == "whisper-subs"
    assert whisper.top_pick == CLAIMED
    assert whisper.correct is True
    assert whisper.cached is False

    subs_llm = by_path["court[0].hears[1]"]
    assert subs_llm.top_pick == ALT
    assert subs_llm.correct is False
    assert subs_llm.cached is True

    abstained = by_path["court[0].hears[2]"]
    assert abstained.status == "abstain"
    assert abstained.top_pick is None
    assert abstained.correct is False
    assert abstained.cached is None

    errored = by_path["court[0].hears[3]"]
    assert errored.status == "error"
    assert errored.top_pick is None

    # An expert whose only candidate is the executor's claimed-key-rule
    # derived zero never actually looked at anything -- it must NOT score
    # as having correctly picked the claimed key (the Critical fix: this
    # assertion used to pin the opposite, wrong behavior).
    derived = by_path["court[0].hears[4]"]
    assert derived.top_pick is None
    assert derived.correct is False

    assert len(score.experts) == 5


def test_expert_with_only_zero_confidence_real_candidates_has_no_top_pick():
    # Distinct from the derived-only case above: these candidates are real
    # (derived=False) but every one reported zero confidence -- the expert
    # never favored one over another, so it still has no meaningful pick.
    leaf = _leaf(
        "court[0].hears[0]", "whisper-subs",
        candidates=[
            CandidateScore(key=IN(CLAIMED), confidence=0.0, evidence={"claimed": True}),
            CandidateScore(key=IN(ALT), confidence=0.0, evidence={}),
        ],
    )
    root = NodeReport(
        node_path="court[0]", plugin="logodds", kind="judge", status="ok",
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.0, evidence={"claimed": True})],
        children=[leaf],
    )
    ruling = root.model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.experts[0].top_pick is None
    assert score.experts[0].correct is False


def test_expert_top_pick_maps_junk_candidate_never_equals_id_set_truth():
    leaf = _leaf(
        "court[0].hears[0]", "whisper-subs",
        candidates=[CandidateScore(key=JunkCandidate(), confidence=0.7)],
    )
    claimed_zero = CandidateScore(
        key=IN(CLAIMED), confidence=0.0, derived=True, evidence={"claimed": True}
    )
    root = NodeReport(
        node_path="court[0]", plugin="logodds", kind="judge", status="ok",
        candidates=[claimed_zero],
        children=[leaf],
    )
    ruling = root.model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.experts[0].top_pick == ("junk",)
    assert score.experts[0].correct is False


def test_skipped_expert_node_has_no_top_pick_and_is_not_counted():
    skipped = NodeReport(
        node_path="court[0].hears[0]", plugin="subs-llm", kind="expert", status="skipped",
    )
    root = NodeReport(
        node_path="court[0]", plugin="logodds", kind="judge", status="ok",
        candidates=[CandidateScore(key=IN(CLAIMED), confidence=0.0, evidence={"claimed": True})],
        children=[skipped],
    )
    ruling = root.model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert len(score.experts) == 1
    assert score.experts[0].status == "skipped"
    assert score.experts[0].top_pick is None
    assert score.experts[0].correct is False
    assert score.experts[0].cached is None
    assert score.abstain_count == 0
    assert score.error_count == 0


def test_expert_top_pick_maps_cross_series_key_never_equals_id_set_truth():
    from impostarr.candidates import CrossSeriesCandidate

    cross_key = CrossSeriesCandidate(external_ids={"tvdb": 5000})
    leaf = _leaf(
        "court[0].hears[0]", "whisper-subs",
        candidates=[CandidateScore(key=cross_key, confidence=0.9)],
    )
    claimed_zero = CandidateScore(
        key=IN(CLAIMED), confidence=0.0, derived=True, evidence={"claimed": True}
    )
    root = NodeReport(
        node_path="court[0]", plugin="logodds", kind="judge", status="ok",
        candidates=[claimed_zero],
        children=[leaf],
    )
    ruling = root.model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.experts[0].correct is False
    assert score.experts[0].top_pick == ("cross", (("tvdb", 5000),))


def test_stats_totals_sum_across_whole_tree_treating_none_as_zero():
    ruling = _tree().model_dump(mode="json")
    verdict = _verdict(outcome="quarantine", ruling=ruling)
    outcome = _outcome(status="quarantine", verdict=verdict, ruling=ruling)

    score = score_file(outcome, CLAIMED)

    assert score.duration_s == 1.0
    assert score.tokens_in == 10
    assert score.tokens_out == 5
    assert score.cost == 0.01


def test_path_kwarg_attaches_a_label_score_file_itself_never_receives():
    outcome = _outcome(status="error", verdict=None, ruling=None)

    score = score_file(outcome, CLAIMED, path="/media/tv/Show/S01E01.mkv")

    assert score.path == "/media/tv/Show/S01E01.mkv"


# -- aggregate ----------------------------------------------------------


def test_aggregate_confusion_matrix_and_totals_and_expert_accuracy():
    pass_ruling = _tree().model_dump(mode="json")
    pass_score = score_file(
        _outcome(
            status="matched",
            verdict=_verdict(outcome="matched", ruling=pass_ruling),
            ruling=pass_ruling,
        ),
        CLAIMED,
        path="pass.mkv",
    )

    fail_ruling = _tree(top_pick_wrong=True).model_dump(mode="json")
    fail_score = score_file(
        _outcome(
            status="quarantine",
            verdict=_verdict(outcome="quarantine", ruling=fail_ruling),
            ruling=fail_ruling,
        ),
        CLAIMED,
        path="fail.mkv",
    )

    error_score = score_file(
        _outcome(status="error", verdict=None, ruling=None), CLAIMED, path="error.mkv"
    )

    batch = aggregate([pass_score, fail_score, error_score])

    assert isinstance(batch, BatchScore)
    assert batch.total == 3
    assert batch.passed == 1
    assert batch.confusion == {
        "PASS": {"matched": 1},
        "FAIL": {"quarantine": 1, "error": 1},
    }

    accuracy_by_path = {ea.node_path: ea for ea in batch.expert_accuracy}
    whisper = accuracy_by_path["court[0].hears[0]"]
    assert whisper.plugin == "whisper-subs"
    assert whisper.correct == 2
    assert whisper.total == 2

    subs_llm = accuracy_by_path["court[0].hears[1]"]
    # pass_score's subs-llm top-picks ALT (wrong); fail_score's top-picks
    # CLAIMED (right, because top_pick_wrong flips which candidate wins).
    assert subs_llm.correct == 1
    assert subs_llm.total == 2

    # abstain/error experts, and the all-derived expert, never enter the
    # accuracy denominator -- none of them had a real top pick.
    assert "court[0].hears[2]" not in accuracy_by_path
    assert "court[0].hears[3]" not in accuracy_by_path
    assert "court[0].hears[4]" not in accuracy_by_path

    assert batch.duration_s == pass_score.duration_s + fail_score.duration_s
    assert batch.tokens_in == pass_score.tokens_in + fail_score.tokens_in
    assert batch.cost == pass_score.cost + fail_score.cost


def test_aggregate_empty_scores():
    batch = aggregate([])

    assert batch.total == 0
    assert batch.passed == 0
    assert batch.confusion == {"PASS": {}, "FAIL": {}}
    assert batch.expert_accuracy == []


def _bare_score(job_id: int, outcome: str) -> FileScore:
    return FileScore(
        job_id=job_id, outcome=outcome, passed=False, s_claimed=None, s_alt=None, experts=[],
        abstain_count=0, error_count=0, derived_count=0, duration_s=0.0, tokens_in=0,
        tokens_out=0, cost=0.0,
    )


def test_aggregate_confusion_dict_keys_are_sorted_for_byte_stable_log():
    # Insertion order (quarantine, error, inconclusive) is deliberately not
    # alphabetical -- the assertion only holds if aggregate() sorts.
    scores = [
        _bare_score(1, "quarantine"), _bare_score(2, "error"), _bare_score(3, "inconclusive"),
    ]

    batch = aggregate(scores)

    assert list(batch.confusion["FAIL"].keys()) == ["error", "inconclusive", "quarantine"]
    assert list(batch.confusion.keys()) == ["PASS", "FAIL"]


# -- run log + rendering -------------------------------------------------


def _sample_scores() -> list[FileScore]:
    ruling = _tree().model_dump(mode="json")
    return [
        score_file(
            _outcome(
                status="matched", verdict=_verdict(outcome="matched", ruling=ruling), ruling=ruling
            ),
            CLAIMED,
            path="s01e01.mkv",
        )
    ]


def test_append_run_log_writes_one_jsonl_line(tmp_path):
    log_path = tmp_path / "runs.jsonl"
    scores = _sample_scores()

    append_run_log(log_path, "logodds, penalty off", "v1.2.3-4-gdeadbee", "default", scores, [])

    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["label"] == "logodds, penalty off"
    assert entry["git_describe"] == "v1.2.3-4-gdeadbee"
    assert entry["court_ref"] == "default"
    assert entry["degradations"] == []
    assert entry["batch"]["total"] == 1
    assert entry["batch"]["passed"] == 1
    assert entry["files"][0]["path"] == "s01e01.mkv"
    assert entry["files"][0]["passed"] is True


def test_append_run_log_appends_not_overwrites(tmp_path):
    log_path = tmp_path / "runs.jsonl"
    scores = _sample_scores()

    append_run_log(log_path, "run1", "v1", "default", scores, [])
    append_run_log(log_path, "run2", "v2", "default", scores, [])

    lines = log_path.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["label"] == "run1"
    assert json.loads(lines[1])["label"] == "run2"


def test_append_run_log_creates_parent_dir(tmp_path):
    log_path = tmp_path / "nested" / "state" / "runs.jsonl"

    append_run_log(log_path, "run1", "v1", "default", _sample_scores(), [])

    assert log_path.exists()


def test_append_run_log_records_degradations(tmp_path):
    log_path = tmp_path / "runs.jsonl"

    append_run_log(
        log_path, "run1", "v1", "default", _sample_scores(),
        ["ffmpeg not on PATH", "OPENAI_API_KEY unset"],
    )

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["degradations"] == ["ffmpeg not on PATH", "OPENAI_API_KEY unset"]


def test_render_includes_scores_and_is_free_of_exceptions():
    text = render("my run", "v1.2.3", "default", _sample_scores(), [])

    assert "my run" in text
    assert "default" in text
    assert "v1.2.3" in text
    assert "s01e01.mkv" in text
    assert "PASS" in text


def test_render_surfaces_degradations_so_a_degraded_run_never_reads_clean():
    clean = render("run", "v1", "default", _sample_scores(), [])
    degraded = render("run", "v1", "default", _sample_scores(), ["ffmpeg not on PATH"])

    assert "ffmpeg not on PATH" not in clean
    assert "ffmpeg not on PATH" in degraded
    assert "DEGRADED" in degraded
    assert "DEGRADED" not in clean


def test_render_compare_reads_log_and_marks_degraded_runs(tmp_path):
    log_path = tmp_path / "runs.jsonl"
    append_run_log(log_path, "clean run", "v1", "default", _sample_scores(), [])
    append_run_log(
        log_path, "degraded run", "v2", "default", _sample_scores(), ["ffmpeg not on PATH"]
    )

    text = render_compare(log_path, 5)

    assert "clean run" in text
    assert "degraded run" in text
    degraded_line = next(line for line in text.splitlines() if "degraded run" in line)
    clean_line = next(line for line in text.splitlines() if "clean run" in line)
    # Names the waived prerequisite itself, not just a yes/no flag.
    assert "ffmpeg not on PATH" in degraded_line
    assert "ffmpeg not on PATH" not in clean_line


def test_render_compare_respects_last_n(tmp_path):
    log_path = tmp_path / "runs.jsonl"
    for i in range(5):
        append_run_log(log_path, f"run{i}", "v1", "default", _sample_scores(), [])

    text = render_compare(log_path, 2)

    assert "run3" in text
    assert "run4" in text
    assert "run0" not in text
    assert "run1" not in text
    assert "run2" not in text


def test_render_compare_no_log_file(tmp_path):
    text = render_compare(tmp_path / "missing.jsonl", 5)

    assert "no run" in text.lower()


def test_render_compare_zero_last_n_does_not_return_everything(tmp_path):
    # `entries[-0:]` is a Python slicing trap -- -0 == 0, so a naive
    # `entries[-last_n:]` would silently return the whole log instead of
    # nothing for last_n=0. Must be guarded explicitly.
    log_path = tmp_path / "runs.jsonl"
    append_run_log(log_path, "run1", "v1", "default", _sample_scores(), [])

    text = render_compare(log_path, 0)

    assert "run1" not in text


def test_render_compare_negative_last_n_does_not_return_everything(tmp_path):
    log_path = tmp_path / "runs.jsonl"
    append_run_log(log_path, "run1", "v1", "default", _sample_scores(), [])

    text = render_compare(log_path, -1)

    assert "run1" not in text


def test_render_verbose_includes_per_expert_rows_and_counts():
    ruling = _tree().model_dump(mode="json")
    scores = [
        score_file(
            _outcome(
                status="quarantine",
                verdict=_verdict(outcome="quarantine", ruling=ruling),
                ruling=ruling,
            ),
            CLAIMED,
            path="s01e01.mkv",
        )
    ]

    terse = render("run", "v1", "default", scores, [])
    verbose = render("run", "v1", "default", scores, [], verbose=True)

    # "court[0].hears[0]" itself already appears in terse mode's aggregate
    # "Per-expert top-1 accuracy" section -- the per-file detail line is
    # what's new in verbose mode.
    assert "top_pick=" not in terse
    assert "expert court[0].hears[0]" in verbose
    assert "top_pick=" in verbose
    assert "whisper-subs" in verbose
    assert "abstain=1 error=1 derived=1" in verbose


def test_expert_score_is_a_dataclass_with_expected_fields():
    field_names = {f.name for f in __import__("dataclasses").fields(ExpertScore)}
    assert {"node_path", "plugin", "status", "top_pick", "correct", "cached"} <= field_names
