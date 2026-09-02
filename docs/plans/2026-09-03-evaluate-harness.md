# Evaluate Harness Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `python -m impostarr.evaluate` runs the real engine against labeled
media locally and scores verdicts against typed expectations, per
`docs/specs/2026-09-03-evaluate-harness.md` (the authoritative behavior
reference for every task here — read it first).

**Architecture:** Extract `main.py`'s settings→plugins→court→deps wiring
into a shared builder; the evaluator composes the engine from it (no
workers/API/discovery), synthesizes file+job rows through the real jobs
state machine, awaits `process_job`, and scores from the scratch DB.

**Tech Stack:** Existing repo stack only — Python 3.12, SQLAlchemy 2,
pydantic 2, httpx/respx, pytest. No new dependencies.

**Conventions that bind every task:** branch is `feat/evaluate-harness`;
TDD (write the failing test, watch it fail, implement, watch it pass);
`uv run pytest -q` and `uv run ruff check .` green before every commit;
module docstrings carry design rationale per CLAUDE.md; every task ends in
its own commit.

---

### Task 1: Composition builder extraction

**Files:**
- Create: `src/impostarr/bootstrap.py`
- Modify: `src/impostarr/main.py` (the block from `init_db` through
  `RefSubService` construction, currently `create_app` lines ~118–165)
- Test: `tests/test_bootstrap.py`

`bootstrap.build_engine(settings, *, install_extensions: bool,
court_path: Path | None = None) -> EngineParts`
where `EngineParts` is a frozen dataclass:
`engine, session_factory, registry, court_doc, transcriber, refsub_service,
refsubs_http_client`, plus a method
`make_deps(instance_cfg, worker_id, event_bus=None) -> PipelineDeps`
(constructs the per-instance deps exactly as `create_app`'s instance loop
does today — the spec requires `PipelineDeps` wiring inside the shared
composition root so the evaluator inherits future engine dependencies
automatically; `main.py`'s loop and the evaluator both call this and
never hand-build deps). Behavior is a pure extraction of what
`create_app` does today: `init_db` → `make_session_factory` → (extensions overlay iff
`install_extensions`) → `load_plugins`/`load_judges`/`build_registry` →
court loading — `load_court_from_path(court_path, ...)` (Task 6) when
`court_path` is given, else
`load_court(settings.court, registry, expert_overrides=settings.experts)`
— with CourtLoaderError wrapped in RuntimeError exactly as now (Task 1
lands with the parameter accepted but only the entry-point branch;
Task 6 fills the path branch and tests that `--court` wins over an
invalid `settings.court`) →
`load_transcriber` → refsubs cache-dir defaulting + `RefSubService` with a
`follow_redirects=True` client. `main.py` calls it with
`install_extensions=True` and keeps building instances/deps/app from the
returned parts; move the relevant "why" comments into `bootstrap.py`
docstrings rather than duplicating them.

- [ ] **Step 1:** Write `tests/test_bootstrap.py`: `build_engine` on a
  `Settings(state_dir=tmp_path)` returns parts with a loaded default court
  (`court_doc.name == "default"`), a registry containing the three
  in-repo experts, and a refsubs cache dir defaulted under `state_dir`.
  Run: `uv run pytest tests/test_bootstrap.py -q` — fails (no module).
- [ ] **Step 2:** Implement `bootstrap.py`; refactor `create_app` to use
  it. No behavior change intended anywhere.
- [ ] **Step 3:** `uv run pytest -q` — full suite green (existing
  `tests/test_main.py` is the extraction's regression guard).
- [ ] **Step 4:** Commit `refactor(main): extract engine composition into bootstrap.build_engine`.

### Task 2: Expectation tuples and answers file

**Files:**
- Create: `src/impostarr/evaluate/__init__.py`,
  `src/impostarr/evaluate/answers.py`
- Test: `tests/evaluate/test_answers.py` (+ `tests/evaluate/__init__.py`)

`answers.py` owns the input formats, pure (no I/O beyond reading the YAML):

- `parse_expectation(text: str) -> Expectation` — accepts
  `source:SxxEyy` and multi-episode `source:SxxEyy-Ezz`; `Expectation` is a
  frozen model holding `source: ResolvableSource`, `season: int`,
  `episodes: list[int]`. Rejects (ValueError, message naming the rule):
  bare `SxxEyy` (no source), `declared:` (never resolvable), unknown
  source strings (e.g. `tvmaze:` until the atlas — message says
  "unresolvable source").
- `resolve_expectation(exp, episodes: list[dict]) -> frozenset[int]` —
  maps to episode-ids via `normalize.py`'s matcher table (build a
  `CandidateIdent(series="claimed", season, episodes, source)` and reuse
  `normalize.normalize`, or call the matchers directly — reuse, don't
  reimplement; all-or-nothing like production, unresolvable → ValueError).
- `load_answers(path: Path) -> list[AnswerEntry]` — YAML per the spec
  schema; `AnswerEntry` = `path: Path` + `expect: Expectation`.

- [ ] **Step 1:** Write tests: valid tvdb single + range; tmdb, scene
  and absolute accepted (all members of `impostarr.numbering`'s
  `ResolvableSource` — today's name; the atlas spec renames it later);
  rejects bare/declared/unknown; resolution against a fixture roster
  (reuse the episode-dict shape from `tests/test_normalize.py`);
  answers YAML round-trip. Run: fails.
- [ ] **Step 2:** Implement. Run: passes.
- [ ] **Step 3:** Commit `feat(evaluate): expectation tuples and answers file`.

### Task 3: Claim resolution against Sonarr

**Files:**
- Create: `src/impostarr/evaluate/claims.py`
- Test: `tests/evaluate/test_claims.py`

`resolve_file(client: SonarrClient, instance_cfg: SonarrInstance,
local_path: Path) -> ResolvedFile` where `ResolvedFile` carries the
matched `EpisodeFile`, its `series_id`, and `episode_ids`.

`Series.path` is not currently modeled (`sonarr/types.py`): add it as a
nullable field (alias `path`) with fixture updates in this task —
additive, no behavior change elsewhere; a series without a path cannot
prefix-match and is skipped.

Behavior: translate the local path to the Sonarr-side path by reversing
`instance_cfg.path_mappings` (longest local-prefix match — the inverse of
`discovery.py`'s sonarr→local translation; factor a shared helper into
`discovery.py` or a small `paths.py` rather than duplicating the
longest-prefix logic). Find the series via `client.all_series()` by
longest `series.path` prefix over the Sonarr-side path; then match one
`EpisodeFile` from `client.episode_files(series_id)` by exact path.
Episode-ids come from the matching `Episode` rows
(`client.episodes(series_id)`, `episode_file_id` join — the same linkage
discovery uses). Zero or multiple matches at any stage: `ClaimError`
naming the stage. Cache `all_series`/per-series calls per evaluator run
(plain dict; one process, read-only).

- [ ] **Step 1:** Tests with a stubbed client (respx or a plain fake
  mirroring `sonarr/types.py` models): happy path, path-mapping
  translation, unknown file, ambiguous prefix. Run: fails.
- [ ] **Step 2:** Implement. Run: passes; full suite green (discovery
  untouched behavior-wise if the helper moved).
- [ ] **Step 3:** Commit `feat(evaluate): resolve local files to Sonarr claims`.

### Task 4: Job lifecycle + single-file run

**Files:**
- Create: `src/impostarr/evaluate/runner.py`
- Test: `tests/evaluate/test_runner.py`

`run_file(deps: PipelineDeps, resolved: ResolvedFile, local_path: Path)
-> RunOutcome`:

- Upsert the `Instance` row (by `instance_cfg.name`) and the `File` row
  (unique key `(instance_id, episode_file_id)`, fields per
  `models.File`; `content_hash` as discovery computes it, `local_path` =
  the given path).
- One job row per file across runs (spec: cache is job-scoped): first run
  `jobs.create_job`; later runs `jobs.requeue` from its terminal status
  (skipped if the row is already `pending` -- a prior run was killed
  between create and claim -- since `pending -> pending` isn't a legal
  transition). Claim via `jobs.claim_for_api(session, job, worker_id,
  from_statuses=frozenset({"pending"}))`, claiming that specific job row
  by id rather than "the oldest pending job in the table". This plan
  originally specified `jobs.claim_next(session, worker_id)` plus an
  assert that the claimed id matched the expected job; implementation
  review found that depends on the evaluator being the DB's only writer
  and, worse, lets one stray pending job anywhere in the table fail
  every later file in a batch run with the same mismatch error --
  `claim_for_api` keeps the same fenced, rowcount-checked
  `pending -> active` atomicity without either cost.
- `await process_job(job_id, deps)`; read back the job's terminal status
  and the verdict row whose `created_at` postdates the run start (spec:
  "this run's verdict"); `RunOutcome` carries job id, status, verdict
  row, and the ruling tree — verdict and ruling are **nullable**:
  `process_job` legitimately releases a job to `error` with no verdict
  (claim-build or extraction failure), and that is a scoreable outcome,
  not a harness crash.

- [ ] **Step 1:** Tests against a real scratch SQLite (per-test tmp
  `Settings(state_dir=tmp_path)` + `init_db`, the `tests/test_pipeline.py`
  pattern) with `process_job` monkeypatched to a stub that writes a
  verdict + terminal status: first-run create, second-run requeue reuses
  the same job id, this-run verdict selection ignores a pre-existing
  older verdict, and an error-release with no verdict yields a
  `RunOutcome` with `verdict=None`. Run: fails.
- [ ] **Step 2:** Implement. Run: passes.
- [ ] **Step 3:** Commit `feat(evaluate): job lifecycle over the real state machine`.

### Task 5: Executor cache-hit marker

**Files:**
- Modify: `src/impostarr/dag/executor.py` (`_lookup_cache` /
  `_eval_expert` seam), `src/impostarr/dag/report.py` only if stats live
  there
- Test: extend `tests/test_executor.py`

When an expert evaluation is served by `_lookup_cache`, the produced
`NodeReport`'s stats carry `cached: true`; a fresh execution carries
`cached: false`. Additive field — existing report consumers (adapter,
routes, UI) must not require it; update the executor module docstring's
caching section in the same edit (CLAUDE.md convention).

- [ ] **Step 1:** Test: run a court twice over the same job via the
  existing executor-test harness; assert second run's expert node stats
  say `cached: true`, first's `false`. Run: fails.
- [ ] **Step 2:** Implement. Run: `uv run pytest tests/test_executor.py
  tests/test_adapter.py tests/api -q` then full suite — green.
- [ ] **Step 3:** Commit `feat(executor): mark cache-served expert evaluations in node stats`.

### Task 6: Court-from-path loading

**Files:**
- Modify: `src/impostarr/dag/loader.py`
- Test: extend `tests/test_court_loader.py`

`load_court_from_path(path: Path, registry, expert_overrides) ->
CourtDocument`: reads the YAML at `path` and runs the exact validation
pipeline entry-point loading runs, in its order — document parse, secret
check on the raw document, expert-overrides merge, then registry/
config-model validation of the effective document. The data-only safety property holds by construction for the path
variant, and the docstring must say so: entry-point loading scans the
court *package* because a package can carry importable code; a path
court is one YAML document, nothing else is read or imported — "the
document is the entire package content" is the reconciliation, and the
same secret check and registry validation still run on it. Refactor the shared tail of `load_court` so both paths call
one internal function — no duplicated checks.

- [ ] **Step 1:** Tests: loads a valid YAML path; rejects a
  credential-shaped config key (same error as entry-point path); unknown
  expert name fails registry validation; `build_engine(court_path=...)`
  uses the path court even when `settings.court` names a nonexistent
  entry point. Run: fails.
- [ ] **Step 2:** Implement via refactor. Run: `uv run pytest
  tests/test_court_loader.py -q`, then full suite. Green.
- [ ] **Step 3:** Commit `feat(dag): load a court document from a YAML path`.

### Task 7: Scorecard, run log, compare

**Files:**
- Create: `src/impostarr/evaluate/scorecard.py`
- Test: `tests/evaluate/test_scorecard.py`

Pure functions over `RunOutcome`s + expectations:

- `score_file(outcome, expected_ids) -> FileScore`: a no-verdict
  terminal `error` scores as FAIL with the job status as the outcome
  column and empty expert rows. Otherwise: PASS/FAIL (id-set
  equality of verdict target vs expectation — a `matched` outcome
  passes iff the claim ids equal expected ids), outcome, s_claimed,
  s_alt, per-expert top pick + `== truth`, per-expert `cached` flag
  (Task 5's stats), abstain/error/derived counts. All read from the
  verdict row + ruling tree (shapes per `dag/report.py` and
  `api/routes.py`'s ruling consumption).
- `aggregate(scores) -> BatchScore`: outcome confusion matrix, per-expert
  top-1 accuracy, totals (duration/tokens/cost from node stats).
- `append_run_log(path, label, git_describe, court_ref, scores,
  degradations)` — one JSON line to `<state_dir>/runs.jsonl`;
  `degradations` is the (possibly empty) list of preflight-waived
  prerequisites, and `render`/`render_compare` surface it so a degraded
  run can never read as a clean one.
- `render(...)` / `render_compare(log_path, last_n)` — plain-text
  tables; compare reads the JSONL at the path the CLI derives from the
  config's `state_dir` (the `--compare --config` contract).

- [ ] **Step 1:** Tests from fixture verdict+ruling dicts — including a
  degraded run carrying `degradations` through log and render (crib the
  shapes from `tests/test_adapter.py` fixtures and a stored
  `report_tree` example): pass, fail-wrong-episode, degraded/abstain
  counting, aggregation, JSONL round-trip + compare rendering. Run:
  fails.
- [ ] **Step 2:** Implement. Run: passes.
- [ ] **Step 3:** Commit `feat(evaluate): scorecard, run log, compare`.

### Task 8: Config forcing, preflight, CLI

**Files:**
- Create: `src/impostarr/evaluate/__main__.py`,
  `src/impostarr/evaluate/cli.py`
- Test: `tests/evaluate/test_cli.py`

`cli.py`:

- `load_eval_settings(config_path) -> Settings`: loads
  via `config.load_settings` machinery from the given path; then forces
  `dry_run=True`, `approval_required=True`; refuses (SystemExit with
  named reason): `db.dsn` set, `extensions.sources` non-empty, zero or
  >1 `sonarr` instances; defaults `assets_dir` to
  `<state_dir>/assets` when the config leaves it at the packaged
  default.
- `preflight(settings, court_doc) -> list[str]`: missing-prerequisite
  names — ffmpeg/ffprobe on PATH, configured transcriber importable
  (`plugins/transcribers.py` factory resolution without constructing a
  model), LLM provider keys present for the experts `court_doc` wires.
  Non-empty + no `--allow-degraded` → SystemExit naming them; with the
  flag → recorded into the run log/scorecard as degradations.
- argparse per the spec's CLI section (single-file `FILE --expect`,
  batch `--answers`, `--compare [N]`, `--config` required for all three
  forms, `--court`, `--label`, `--verbose`, `--allow-degraded`).
  Orchestration: `--court`'s path is held by the CLI and passed as
  `bootstrap.build_engine(settings, install_extensions=False,
  court_path=court_path)` — the override happens inside the builder
  (Task 1/6), never by mutating `Settings`. `preflight` runs after the
  engine builds, as `preflight(settings, court_doc)`, so the key check
  covers the experts the *resolved* court actually wires (config court
  or `--court`, whichever won). Deps come from
  `EngineParts.make_deps(instance_cfg, worker_id="evaluate")` — the CLI
  never hand-builds `PipelineDeps`. Sequential over files,
  per-file errors recorded and batch continues (spec's error-handling
  section), scorecard printed, batch runs appended to the log.
  `asyncio.run` at the `__main__` edge; everything under it testable.

- [ ] **Step 1:** Tests: forcing + each refusal; assets_dir defaulting;
  preflight failure vs `--allow-degraded`; argparse form validation
  (`--expect` without FILE errors, etc.). Engine building mocked at the
  `bootstrap.build_engine` boundary. Run: fails.
- [ ] **Step 2:** Implement. Run: passes; full suite + ruff green.
- [ ] **Step 3:** Commit `feat(evaluate): CLI — config forcing, preflight, orchestration`.

### Task 9: End-to-end smoke

**Files:**
- Test: `tests/evaluate/test_e2e.py`

One test, gated like the other ffmpeg-dependent tests (see
`tests/assets/` conventions): fixture media from `tests/assets`
generation, a fake Sonarr (respx over the real `SonarrClient` — series /
episodes / episodefiles payloads mirroring `sonarr/types.py`), a court
YAML wiring `tests/plugins/fake_plugin.py`-style experts via a test
registry, `NullTranscriber` config with `--allow-degraded`. Drive
`cli.main([...])` for one file: exits 0, prints a PASS line, run log has
one entry; a second invocation shows the expert `cached` flag set.

- [ ] **Step 1:** Write it; iterate until green (this test *is* the
  verification — expected initial failures are wiring bugs, fix them in
  the modules they belong to).
- [ ] **Step 2:** `uv run pytest -q` + `uv run ruff check .` — all green.
- [ ] **Step 3:** Commit `test(evaluate): end-to-end smoke over fixture media`.

### Task 10: Docs and closeout

**Files:**
- Modify: `README.md` (user-facing tool: one section under the existing
  operational docs pattern), `CLAUDE.md` (Commands block gains the
  evaluate invocation), `docs/specs/2026-09-03-evaluate-harness.md`
  (mark shipped deviations, if any — there should be none),
  `docs/BACKLOG.md` (item 3's "backtest harness" deliverable: note it
  shipped as the evaluate harness, link the spec)

- [ ] **Step 1:** Write the docs; every claim in them checked against
  the implemented behavior (run the commands you document). This
  includes one manual live verification per the CLAUDE.md convention: a
  single-file evaluate run against the operator's real Sonarr — the
  claim-resolution endpoints (`all_series`/`episodes`/`episode_files`)
  are already live-verified by production use, so this checks the
  evaluator's use of them, not new Sonarr behavior.
- [ ] **Step 2:** Full suite + ruff green. Commit
  `docs(evaluate): document the evaluate harness`.
- [ ] **Step 3:** Merge `feat/evaluate-harness` to main with a
  `Merge feat/evaluate-harness: <summary>` commit per repo convention.
