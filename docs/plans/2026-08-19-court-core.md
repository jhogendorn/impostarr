# Court Core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the flat plugin list + `scoring.aggregate()` with the court
engine from `docs/specs/2026-08-19-court-design.md`: NodeReport contract,
judge plugins, court documents, executor, default court, DB/config/API
migration.

**Architecture:** Experts (leaf plugins) and judges (interior plugins) form a
tree described by a data-only court document; a core executor evaluates it
via child handles (owning caching, persistence, parallelism, `skipped`
stamping); a fixed adapter derives `ScoreSheet` for the untouched `route()`.

**Tech Stack:** Python 3.12, pydantic 2, SQLAlchemy 2 + Alembic, pytest;
entry points via `importlib.metadata`.

**Read first:** the spec (normative), `CLAUDE.md` invariants,
`src/impostarr/scoring.py` (math to port), `src/impostarr/pipeline.py`
(`_run_plugin_stage`, `process_job`), `src/impostarr/plugins/base.py`.

**Conventions for every task:** TDD (failing test → minimal code → green →
commit); `uv run pytest -q` must stay green at every commit; module
docstrings carry design rationale and are updated in the same edit as
behaviour changes; branch `feat/court-core` off `main`.

---

### Task 1: Rename ident packages and entry-point group

**Files:**
- Rename dirs: `src/impostarr_plugin_whisper_subs` → `src/impostarr_expert_whisper_subs`, same for `_subs_llm`, `_transcript_llm` (inner module names too)
- Modify: `pyproject.toml` (`[project.entry-points."impostarr.identifiers"]` → `"impostarr.experts"`, update module paths), `src/impostarr/plugins/loader.py` (group name constant), any test imports
- Grep for stragglers: `grep -rn "impostarr_plugin_\|impostarr.identifiers" src tests docs README.md`

- [ ] Step 1: `git mv` the three package dirs; update `pyproject.toml` entry points and the loader's group name.
- [ ] Step 2: Fix every import/reference the grep finds (tests, docs, README). Docs may keep historical mentions in `docs/specs/` and `docs/scoring.md` narrative — code and current-behaviour docs must not.
- [ ] Step 3: `uv run pytest -q` and `uv run ruff check .` — both clean. `uv sync` first so the renamed packages install.
- [ ] Step 4: Commit `refactor: rename identifier plugins to experts (impostarr.experts group)`.

### Task 2: NodeReport contract (`src/impostarr/dag/report.py`)

**Files:**
- Create: `src/impostarr/dag/__init__.py`, `src/impostarr/dag/report.py`
- Test: `tests/test_dag_report.py`

Pydantic models (spec "NodeReport" section is normative):

- `NodeStatus = Literal["ok", "abstain", "error", "skipped"]`
- `CandidateScore`: `key: NormalizedCandidate` (reuse the union from
  `impostarr/normalize.py`), `confidence: float` (0..1), `evidence: dict`,
  `derived: bool = False`
- `NodeStats`: `duration_s`, `tokens_in`, `tokens_out`, `cost`, `provider`,
  `model` — all optional
- `NodeReport`: `node_path: str`, `label: str | None`, `plugin: str`,
  `kind: Literal["expert", "judge"]`, `status: NodeStatus`,
  `candidates: list[CandidateScore]`, `reason: str | None`,
  `children: list[NodeReport]`, `stats: NodeStats`

Validators (each gets a test): non-`ok` reports carry no candidates;
confidences clamped-invalid outside [0,1]; `skipped` reports have no
children.

- [ ] Step 1: Failing tests for construction + each validator rejection.
- [ ] Step 2: Implement models; docstring states the false-zero rule and that `skipped` is executor-stamped.
- [ ] Step 3: `uv run pytest tests/test_dag_report.py -v` green; commit `feat(dag): NodeReport contract`.

### Task 3: JudgePlugin base + child handles (`src/impostarr/plugins/base.py`)

**Files:**
- Modify: `src/impostarr/plugins/base.py`
- Test: `tests/test_judge_base.py`

Additions (experts' `IdentifierPlugin`/`identify()` contract unchanged):

- `class ChildHandle(Protocol)`: `label: str | None`, `plugin: str`,
  `kind: str`, `async def evaluate(self) -> NodeReport` — implemented by the
  executor; judges only ever see this protocol.
- `class JudgePlugin(ABC)`: class attrs `name: str`, `version: str`,
  `pure: ClassVar[bool]`, `order_sensitive: ClassVar[bool]`,
  `config_model: ClassVar[type[BaseModel]]`; method
  `async def weigh(self, children: Sequence[ChildHandle], config: BaseModel) -> NodeReport`.
  Contract in docstring: `weigh()` must never raise (mirror of
  `identify()`); one algorithm per judge — config tunes, never switches;
  config may reference another plugin by name (composition).

- [ ] Step 1: Failing test: a trivial fake judge subclass instantiates, exposes metadata, `weigh()` returns a `NodeReport`.
- [ ] Step 2: Implement; commit `feat(plugins): JudgePlugin base and ChildHandle protocol`.

### Task 4: Judge discovery (`impostarr.judges` group)

**Files:**
- Modify: `src/impostarr/plugins/loader.py` (mirror the expert loader for judges), `pyproject.toml` (add empty `[project.entry-points."impostarr.judges"]` — filled by Task 7)
- Test: `tests/test_judge_loader.py`

Behaviour identical to expert loading: entry point resolves to a
`JudgePlugin` subclass; a failing plugin disables that plugin, not the app.

- [ ] Step 1: Failing test using a locally-registered fake entry point (see existing loader tests for the pattern).
- [ ] Step 2: Implement; commit `feat(plugins): judge discovery via impostarr.judges`.

### Task 5: Court document schema (`src/impostarr/dag/document.py`)

**Files:**
- Create: `src/impostarr/dag/document.py`
- Test: `tests/test_court_document.py`

Grammar (spec "Court document grammar" is normative). Parse YAML text →
`CourtDocument` with `name: str` and a validated node tree. Node keys:
exactly one of `judge:`/`expert:` (plugin name), plus optional `config:`
(dict, opaque here), `hears:` (judges only), `label:`. Top-level `snippets:`
is ignored. Validation errors carry the node path (e.g.
`court[0].hears[1]`).

Checks implemented here (no plugin registry yet): exactly one root; experts
have no `hears:`; judges have non-empty `hears:`; unknown node keys
rejected. Registry-dependent checks (plugin exists, config matches its
schema) live in Task 8's loader validation step.

`node_path` derivation: positional (`court[0].hears[1]`), stable across
runs of the same document; `label` never affects it.

- [ ] Step 1: Failing tests: the spec's example document parses; two roots reject; expert-with-`hears` rejects; error message contains node path.
- [ ] Step 2: Implement; commit `feat(dag): court document schema and validation`.

### Task 6: Court loader (`src/impostarr/dag/loader.py`)

**Files:**
- Create: `src/impostarr/dag/loader.py`
- Test: `tests/test_court_loader.py`

Behaviour (spec "Court distribution" is normative):

- Enumerate `impostarr.courts` entry points via `importlib.metadata` —
  **never `ep.load()`**. Entry-point value is `<package>:court.yml`; read
  that file via `distribution.files`.
- Reject a distribution whose file list contains Python modules other than
  an empty `__init__.py` — error names the offending file.
- `load_court(name, registry) -> CourtDocument`: find by document `name`;
  then registry validation: every referenced plugin is a loaded
  expert/judge; each node's `config` validates against that plugin's
  `config_model` (experts: their existing config model). Failure messages
  carry node path + the plugin's field list.

- [ ] Step 1: Failing tests with a fake installed distribution (build a wheel-shaped dir in tmp_path; see `importlib.metadata.DistributionFinder` or point `distributions(path=...)`).
- [ ] Step 2: Implement discovery + rejection + registry validation; commit `feat(dag): court loader — data-only wheel discovery`.

### Task 7: The six judges (six tasks' worth — one commit each)

**Files (pattern, per judge):**
- Create: `src/impostarr_judge_<name>/__init__.py` (+ one module)
- Modify: `pyproject.toml` (entry point under `impostarr.judges`)
- Test: `tests/test_judge_<name>.py`

All are `pure = True` except `tier` and `fallback`. Port the math from
`scoring.py` — `_fuse` (linear + logodds branches, `eps` clamp) and
`_reject_outliers` — do not re-derive it; the ported code must reproduce
`docs/scoring.md`'s job-14 worked example, which becomes a test.

1. `linear` — weighted arithmetic pool per candidate key across child
   reports; config: per-child weights (default 1.0).
2. `logodds` — log-odds pool; config: `eps` (default 0.02),
   `reject_outliers: bool` (default false), `outlier_high/low/min_agreeing`
   (defaults from today's `ScoringConfig`). Outlier exclusions recorded as
   evidence annotations on the judge's own report.
3. `consensus` — config `quorum: float` (default 0.5): candidate keys
   reported by ≥ quorum of `ok` children survive, confidence = pooled mean
   of agreeing children; below quorum → dropped.
4. `calibrate` — unary (validation: exactly one child); config:
   `scale: float`, `shift: float` applied in log-odds space (placeholder for
   Platt; the *hook* is the deliverable, not fitted parameters).
5. `tier` — hears children strictly in order; after each, fuses everything
   heard so far by convening the judge named in `fuse_with` (default
   `logodds`, resolved from the registry — composition, not embedded math);
   stops when `satisfied_when: {claimed: <float>}` holds on the running
   fused report. Unheard children left unevaluated (executor stamps
   `skipped`). `order_sensitive = True`, `pure = False`.
6. `fallback` — first child whose report is `ok` wins verbatim; later
   children unevaluated. `order_sensitive = True`, `pure = False`.

Shared behaviours every judge test must cover: `abstain`/`error` children
are excluded from pooling but preserved in `children`; a judge with zero
`ok` children returns `abstain` with a reason; judges never fabricate
candidates for unmeasured keys.

- [ ] For each judge, in the order above: failing tests (including the shared behaviours + the judge-specific ones named here) → implement → green → commit `feat(judge): <name>`.
- [ ] After `logodds`: add the job-14 regression test (two 0.90 + one 0.00, `reject_outliers: true` → ≈0.90; without → ≈0.542 per `docs/scoring.md`).

### Task 8: Executor (`src/impostarr/dag/executor.py`)

**Files:**
- Create: `src/impostarr/dag/executor.py`
- Test: `tests/test_executor.py` (fake experts/judges; sqlite via existing test fixtures)

`async def run_court(doc: CourtDocument, registry, job_ctx, session_factory) -> NodeReport`

Behaviours (spec "Executor" section is normative; each is a test):

- Builds handles per node; a judge receives handles, never plugins.
- Expert leaf evaluation: run `identify()`, normalize via
  `normalize.normalize()` at the boundary, apply the claimed-key rule
  (derived `0.0` `CandidateScore(derived=True)` when no candidate
  normalizes to the claimed key — port from `aggregate()`'s
  `per_plugin.setdefault`).
- Caching: before running an expert, look up `plugin_results` by
  (job, plugin, input fingerprint, status="ok") exactly as
  `pipeline._run_plugin_stage` does today; reuse only `ok`.
- Persistence: one append-only row per node report (experts and judges),
  committed in a short-lived session per event; no session held during
  plugin execution.
- Concurrency: children of a non-`order_sensitive` judge evaluate
  concurrently (`asyncio.gather` over handle evaluations); order-sensitive
  judges get sequential-on-demand handles.
- `skipped`: any handle never evaluated when the court run completes gets a
  `skipped` report stamped by the executor and persisted. A judge cannot
  emit `skipped` for itself (validator from Task 2 + executor assertion).
- Purity verification: after a `pure` judge returns, every child handle must
  have been evaluated; violation → that judge's report becomes `error` with
  reason `purity violation`, logged.
- Timing: `stats.duration_s` stamped on every evaluated node.
- No dry-run branch anywhere in this module (assert via grep in review, not
  code).

- [ ] Step 1: Failing tests, one behaviour at a time in the order listed.
- [ ] Step 2: Implement incrementally; keep each behaviour's test green before the next.
- [ ] Step 3: Commit `feat(dag): executor — handles, caching, persistence, skipped, purity`.

### Task 9: DB migration

**Files:**
- Modify: `src/impostarr/models.py` (`PLUGIN_RESULT_STATUSES` += `"skipped"`; `PluginResult` columns: `node_path: str | None`, `node_config_fingerprint: str | None`, `node_label: str | None`, `parent_path: str | None`, `duration_s`, `tokens_in`, `tokens_out`, `cost`, `provider`, `model` — all nullable)
- Create: `src/impostarr/migrations/versions/<rev>_court_node_reports.py`
- Test: `tests/test_migrations.py` (extend existing upgrade-to-head test if present; else assert columns exist post-`init_db`)

- [ ] Step 1: Model changes + `alembic` revision (autogenerate against a scratch DB, then hand-check the diff — the app upgrades to head on startup, so a model/migration mismatch silently diverges).
- [ ] Step 2: Test: fresh `init_db` yields the columns; existing rows survive upgrade (nullable columns, no backfill).
- [ ] Step 3: Commit `feat(db): plugin_results node identity, skipped status, stats columns`.

### Task 10: ScoreSheet adapter + pipeline integration

**Files:**
- Create: `src/impostarr/dag/adapter.py`
- Modify: `src/impostarr/pipeline.py` (`process_job` plugin stage), `src/impostarr/scoring.py` (delete `aggregate`, `_fuse`, `_reject_outliers`, `ScoringConfig` fusion fields; keep `ScoreSheet`, `route`, `Thresholds`, key helpers)
- Test: `tests/test_adapter.py`; update `tests/test_scoring.py` (fusion tests moved to judge tests in Task 7 — delete duplicates, keep `route()` tests), `tests/test_pipeline.py`

`def sheet_from_ruling(ruling: NodeReport, claimed_key) -> ScoreSheet` —
spec's derivation: `s_claimed` from the claimed key's candidate; best
non-claimed candidate → `s_alt`/`alt_key`/`alt_kind` (reuse `_key_for`/
`_kind_of_key`); `applicable_count` = count of `ok` expert reports in the
tree. Zero `ok` experts → the all-`None` sheet (inconclusive path), matching
today's `applicable_count == 0` branch.

Pipeline: `process_job` replaces `_run_plugin_stage` + `aggregate()` with
`run_court(...)` + `sheet_from_ruling(...)`; `route()` call unchanged.
`_run_plugin_stage` is deleted. Verdict evidence gains the ruling tree
(serialized `NodeReport`).

- [ ] Step 1: Failing adapter tests (claimed present; claimed absent; cross_series alt; zero-ok tree).
- [ ] Step 2: Implement adapter; green.
- [ ] Step 3: Rewire `process_job`; run the full pipeline test module; fix fallout — behaviour with the default court must match the old engine's outcomes on existing pipeline tests.
- [ ] Step 4: Shrink `scoring.py`; update its module docstring (it now documents routing only) and `docs/scoring.md` header note ("fusion now lives in judge packages; this doc is the logodds judge's rationale").
- [ ] Step 5: Full suite green; commit `feat(pipeline): jobs run through the court executor`.

### Task 11: Default court package + config swap

**Files:**
- Create: `src/impostarr_court_default/court.yml` (+ empty `__init__.py`)
- Modify: `pyproject.toml` (`[project.entry-points."impostarr.courts"]` → `default = "impostarr_court_default:court.yml"`), `src/impostarr/config.py` (delete `PluginsConfig.identifiers` + `scoring:` fusion fields; add `court: str = "default"`; rename `plugins.sources` → `extensions.sources` — keep `PluginConfig` for expert config *inside* court docs), `src/impostarr/main.py` (load court at startup, fail fast if unresolvable), `examples/impostarr.yml`, `README.md`
- Test: `tests/test_config.py`, `tests/test_court_default.py`

`court.yml`: single `logodds` root, `reject_outliers: true`, hearing all
three experts with today's default expert config — the spec requires the
default court to reproduce current behaviour.

Config rules per `CLAUDE.md`: every new field gets a docstring, an annotated
`examples/impostarr.yml` entry, and a README row. Secrets stay in
`impostarr.yml` (provider names in court docs resolve locally — assert one
test: a court doc containing an `api_key` field fails validation).

- [ ] Step 1: Failing test: `load_court("default", registry)` resolves via the real entry point and validates.
- [ ] Step 2: Config model changes + startup wiring; migration note in README ("breaking: `plugins:`/`scoring:` → `court:`/`extensions:`").
- [ ] Step 3: Full suite green; commit `feat(court): default court package; config court:/extensions.sources`.

### Task 12: API report tree

**Files:**
- Modify: `src/impostarr/api/routes.py` (job detail: add `report_tree` sourced from `verdict.ruling` — the canonical serialized NodeReport snapshot; do NOT reconstruct from `plugin_results` rows, which are append-only across reruns with no run id; flat `plugin_results` list stays, now including node fields), `web/src/api/types.ts` (mirror by hand, per convention)
- Test: `tests/test_api.py`

- [ ] Step 1: Failing test: job-detail response contains the tree with statuses (including a `skipped` node) and stats fields.
- [ ] Step 2: Implement; `cd web && npm test && npm run build` still green (types compile).
- [ ] Step 3: Commit `feat(api): job detail exposes the court report tree`.

### Task 13: Docs and close-out

**Files:**
- Modify: `CLAUDE.md` (architecture data-flow items 4/6, invariants section: false-zero rule now cites NodeReport; plugin section: three kinds), `docs/BACKLOG.md`/`docs/ROADMAP.md` only if drift is found
- Verify: `bash docker/smoke.sh` (slow; once), `uv run pytest -q`, `cd web && npm test && npm run lint && npm run build`

- [ ] Step 1: Update `CLAUDE.md` to describe the court engine (keep it terse — the spec is the deep doc).
- [ ] Step 2: All four CI legs green locally; commit `docs: court engine in CLAUDE.md`.
- [ ] Step 3: Merge `feat/court-core` → `main` with `Merge feat/court-core: court engine — experts/judges/courts replace flat plugin scoring`.

---

## Explicitly out of scope (Plan 2: `2026-08-19-expert-rebuild.md`)

LLM prompt/schema redesign inside `subs-llm`/`transcript-llm`; richer
evidence fields from experts; the American Dad S05 acceptance benchmark;
inspect-panel UI for the report tree (API only here).
