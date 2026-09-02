# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Backend (Python 3.12, `uv`; tool versions via `mise.toml`):

```sh
uv sync
uv run pytest -q                                  # full suite
uv run pytest tests/test_scoring.py -v            # one file
uv run pytest tests/test_scoring.py::test_name    # one test
uv run ruff check .                               # line-length 100
```

`tests/assets/` generates fixture media with real `ffmpeg` — those tests fail
without `ffmpeg` on PATH (CI installs it).

Run the backend locally (Vite dev proxy expects port 8000):

```sh
IMPOSTARR_CONFIG=/path/to/impostarr.yml uv run uvicorn --factory impostarr.main:app --port 8000
```

Evaluate the engine against labeled media locally (README's "Evaluate
harness" section):

```sh
uv run python -m impostarr.evaluate FILE --expect tvdb:SxxEyy --config eval.yml  # single file
uv run python -m impostarr.evaluate --answers answers.yml --config eval.yml      # batch
```

Frontend (`web/`, React 19 + Vite + Tailwind 4 + vitest):

```sh
cd web && npm ci
npm test                                # vitest run
npm test -- src/components/QueueTable.test.tsx
npm run lint                            # oxlint
npm run build                           # tsc -b && vite build -> web/dist
```

End-to-end and image checks: `bash demo/e2e.sh` (full throwaway Sonarr +
Impostarr + synthetic library stack, `--down` for CI mode) and
`bash docker/smoke.sh`. Both are slow and spin up Docker. Tests against a
built image (git transport, ffmpeg closure, strip/prune, app layout,
privilege drop; seconds, CI runs them before pushing):

```sh
docker build -f docker/Dockerfile -t impostarr:latest .
container-structure-test test --image impostarr:latest --config docker/structure-tests.yaml
```

Every empirical decision in the Dockerfile (a prune list, a copied
closure) has a structure test that covers it; add one alongside any new
such decision rather than a RUN check, which would add a layer and run
only during a build.

CI (`.github/workflows/build.yml`) runs ruff, pytest, vitest, `npm run build`,
then builds/pushes the image. Keep all four green.

## Architecture

Single FastAPI process. `main.py` is the composition root: it loads
`Settings`, runs Alembic to head, installs+activates the external-plugin venv
overlay, loads identifier plugins and the transcriber backend, builds one
`PipelineDeps` per Sonarr instance, starts the `WorkerPool` in the lifespan,
and mounts `web/dist` as an SPA under `/`. There is deliberately no
module-level `app = create_app()`.

Data flow for one file:

1. **`discovery.py`** — polls Sonarr history (`poll_once`) or walks the
   library (`backfill_step`) per instance, creating `files` + `jobs` rows.
   Whole batch plus its watermark/cursor commits exactly once so the cursor
   can never outrun the rows; that is why it builds `Job` objects directly
   instead of calling `jobs.create_job` (which commits per call).
2. **`jobs.py`** — the queue state machine over the `jobs` table.
   `VALID_TRANSITIONS` is the single source of truth for every status change.
   Claiming is SELECT-then-conditional-UPDATE (no in-process locking, so
   remote workers stay possible); `heartbeat`/`release` are fenced on
   `claimed_by`, `park`/`unpark`/`requeue`/`set_status_checked` on the
   expected source status. A lost fence raises `LeaseLost`/`InvalidTransition`
   rather than clobbering the current holder. Every function commits its own
   session — never share a session across one of these calls and other
   uncommitted work.
3. **`worker.py`** — orchestration glue only. Each worker-loop task gets its
   own `worker_id` (`dataclasses.replace` of the shared `PipelineDeps`) so the
   `claimed_by` fence can tell concurrent tasks apart while the series-context
   cache stays shared. Also hosts the lease reaper, hourly trash sweep, and
   per-instance discovery loops. Throttling (`throttle.py`: active hours,
   pool-wide `jobs_per_hour` token bucket, runtime pause flag) is checked here.
4. **`pipeline.py`** — `process_job` runs asset extraction (probe → audio →
   subs → frames → transcript, each cached by `assets.extract.fingerprint()`
   against the `assets` table), dupe detection over stored frame hashes, then
   the court engine: `dag.executor.run_court()` evaluates the job's whole
   expert/judge tree into a `NodeReport` ruling, `dag.adapter.
   sheet_from_ruling()` derives the routing `ScoreSheet` from it, and
   `route()` (below) turns that into the verdict. Also handles verdict
   persistence, remediation, and phash corpus writes. DB access is
   synchronous inside the coroutine by design.
5. **`normalize.py`** — pure mapping of expert candidates to Sonarr episode
   ids (tvdb/tmdb/absolute/scene numbering, multi-episode all-or-nothing).
   Invoked by the executor at the leaf boundary, not by `pipeline.py`
   directly.
6. **`scoring.py`** — routing only: `route()` (thresholds + per-instance auto
   flags → `matched`/`quarantine`/`inconclusive`/`remediate`) plus the
   `_key_repr`/`_kind_of_key` helpers `dag/adapter.py` reuses. Pure, no I/O.
   Per-candidate confidence fusion (the old `aggregate()`) is now a judge's
   job — judges own fusion, not core code (`impostarr_judge_linear`,
   `impostarr_judge_logodds`; see `docs/scoring.md`).
7. **`remediate.py`** — `remap` (hardlink into staging + Sonarr manual import)
   or `replace` (blocklist + delete + re-search, trashing via `trash.py`).
   Each step appends to `verdict.remediation_log` and commits before the next,
   so a crash leaves an accurate partial log.

`api/routes.py` is the whole REST surface (`/api/v1/...`) plus an SSE
`/events` stream fed by `api/events.EventBus`; `api/logbuffer.py` backs
`/logs`. The UI drives everything through it — queues, job detail, verdict
submission, approve/reject/replace/park/rerun, trash, backfill.

### Load-bearing invariants

- **Experts never fabricate evidence.** A `confidence` of `0.0` means "I
  compared and found no similarity", never "I could not measure this" — the
  latter must be an `abstain`. See `docs/scoring.md`; a regression here
  (`whisper-subs` emitting a fake 0.0) is what motivated log-odds fusion and
  outlier rejection.
- **Plugin cache reuses only `status="ok"` rows.** `abstain`/`error` are
  environmental/transient; replaying them would freeze a job forever since the
  input fingerprint never changes. Rows are append-only (one per execution).
- **`ok` results must include a candidate with `ident.series == "claimed"`**
  (enforced by `PluginResult`'s validator). If none of an expert's candidates
  normalize to the claimed episode-id set, the executor stamps a *derived*
  zero (`CandidateScore(confidence=0.0, derived=True, evidence={"claimed":
  True})`) onto the claimed key rather than letting it go unmeasured —
  see `dag/executor.py`'s "Claimed-key rule" for the full contract, and
  `dag/report.py`'s `NodeReport` for the shape every node evaluation
  produces.
- **Courts never execute.** A court package is data-only: at most one empty
  `__init__.py` on disk, no code the loader would ever import or run
  (`dag/loader.py`'s data-only check). And **secrets never live in court
  documents** — `_check_no_secrets` walks every node's `config:` for a
  credential-shaped key and refuses to load the court if it finds one;
  operator-local secrets belong in `settings.experts`, overlaid onto the
  court's expert nodes at startup (operator wins on conflict).
- **`verdict.ruling` is the canonical report tree.** The full `NodeReport`
  the court produced is serialized onto the verdict row (`ruling` column)
  for the inspect panel's evidence view; individual `plugin_results` rows
  are append-only per node evaluation and are ambiguous across reruns on
  their own — `ruling` is the one artifact that reconstructs "this job, this
  run, this whole tree."
- **`dry_run` suppresses only Sonarr API mutations and media-library
  filesystem writes.** Impostarr's own DB rows, extracted assets, and phash
  corpus still get written, and jobs still walk to `remediated`; suppressed
  actions log `DRY-RUN: would ...`.
- **Remediation is non-resumable.** Re-entry is blocked only when the log
  contains a *mutating*, successful, non-DRY-RUN step (`MUTATING_STEPS`), so
  refusals and notes never wedge a legitimate retry.
- **An episode numbering is a type: season, episode, source — everywhere.**
  Databases genuinely disagree show-by-show (TVDB vs scene vs Wikipedia
  order), so a bare `SxxEyy` is not a fact; `(tvdb, SxxEyy)` is. Numbers
  from different sources never compare; Sonarr episode-ids are the only
  cross-source comparison currency, and `normalize.py` is the one
  sanctioned conversion point. The type lives in `impostarr.numbering`;
  every model carrying season/episode carries `source` (`CandidateIdent`,
  `ClaimedIdent`, `HumanIdent`, `PhashCorpusEntry.numbering_source`,
  `RefSubService.get`). `"declared"` marks self-reported numbers (an LLM's
  declaration, a subtitle uploader's claimed slot): record-only, and
  deliberately excluded from `ResolvableSource` so the type system keeps
  them out of resolution — `refsubs.py` title-verifies search results for
  exactly this reason (`docs/integrations.md` § OpenSubtitles).

### Plugins

Three plugin kinds, each a data-only-or-code wheel registered via its own
entry-point group in the root `pyproject.toml`: **experts** (leaf nodes that
do the actual identification work — `whisper-subs`, `subs-llm`,
`transcript-llm`, each its own package under `src/impostarr_expert_*/`,
registered via `impostarr.experts`) and **judges** (interior nodes that fuse
or route their children's reports — `linear`, `logodds`, `consensus`,
`calibrate`, `fallback`, `tier`, each under `src/impostarr_judge_*/`,
registered via `impostarr.judges`). Experts and judges import only from
`impostarr.plugins.*` (plus `impostarr.llm`); keep them free of private-core
imports. **Courts** (`src/impostarr_court_default/`, registered via
`impostarr.courts`) are the third kind but are data-only — a YAML document
naming which experts/judges to run and how they're wired, never code (see
"Courts never execute" above). The court document grammar (parsing/
validating that YAML into a `CourtDocument`) lives in `impostarr/dag/
document.py`; the executor that walks it, handles caching/persistence, and
enforces the handles boundary between judges and their children lives in
`impostarr/dag/executor.py` — see both modules' docstrings for the full
contract. Transcriber backends use the parallel `impostarr.transcribers`
group with a factory-function convention (`plugins/transcribers.py`). The
expert contract lives in `plugins/base.py` — `identify()` must never raise.

### Config

`config.py` — pydantic-settings, one YAML file (`IMPOSTARR_CONFIG`, default
`/config/impostarr.yml`), with `IMPOSTARR__SECTION__KEY` env overrides that
always win. Every new option needs: the pydantic field with a docstring/comment
explaining behaviour, an annotated entry in `examples/impostarr.yml`, and a
README row if user-facing. Missing config file → defaults, not an error.
The old `plugins:`/`scoring:` keys are gone, replaced by `court:` (the
installed court's `impostarr.courts` entry-point name), `extensions:`
(pinned pip specs for external expert/judge/court packages, installed at
boot into a dedicated venv overlay), and `experts:` (operator-local
per-expert options — endpoints, credentials, model choices — keyed by
expert plugin name). `experts:` is overlaid onto the loaded court's expert
nodes at startup; the operator's value wins on any key conflict with what
the court document itself specifies (`dag.loader.load_court`'s config merge
rule) — a shareable court document must never carry deployment infra.

### Database

SQLAlchemy 2 declarative models in `models.py`; SQLite by default (WAL, 30s
busy timeout) or Postgres via `db.dsn`. Schema changes need an Alembic
revision under `src/impostarr/migrations/versions/` — `init_db` upgrades to
head on every startup, so a model change without a migration silently
diverges. `alembic.ini` exists for CLI autogenerate only; the app builds its
`Config` programmatically.

### Frontend

`web/src/api/` is the only place that talks HTTP (`client.ts`) or SSE
(`sse.ts`); `types.ts` mirrors the API's response shapes by hand — update it
alongside `api/routes.py` changes. `App.tsx` owns queue/tab/pagination state
and uses per-fetch-kind request tokens plus refs so slow responses can't
clobber newer ones. The inspect panel is composed from
`InspectModal` + `Lhs/RhsPanel` + section components, with data shaping in
`lib/inspectData.tsx`. Components are colocated with `*.test.tsx`.

## Working on the UI

Component tests pass while the rendered page is broken — this has happened
repeatedly (collapsed grid columns, dead-looking sort headers, raw database
ids in cells, a wrapper div silently defeating a width). jsdom does not run
CSS layout, so a passing vitest suite is not evidence that anything looks or
works right.

Before claiming any UI change is done:

- Run it against real data (see `docs/local-deployment.md` for the
  port-forward + dev-proxy recipe) and screenshot it with Playwright.
- **Assert layout with numbers**, not eyeballs: `getBoundingClientRect` /
  `getComputedStyle` for widths, ratios, alignment, gaps, and
  `cursor: pointer` on anything clickable. Report the measurements.
- Exercise the interaction, not just the render: click the header and assert
  both the request *and* that the rows reordered; click the checkbox and
  assert the DOM state changed.
- Check the cells contain human-meaningful values. `Series 4` / `699` passed
  every structural test for four rounds while being useless to a human.

**Copy is data, not prose to re-author.** Button labels and explanation
strings are specified; reuse the exact strings rather than rewriting them in
a new voice each time, and never reference layout position in copy ("the
button below") — it goes stale the moment anything moves.

## Working on the Docker image

`docker/Dockerfile` was measured layer by layer (`docs/docker-image.md`:
the ideas, the numbers, and the alternatives rejected with numbers). Read
that document before changing the image. The rules that a tidy-up most
often reverses:

- **Tests are not layers.** Checks against the image go in
  `docker/structure-tests.yaml`, never in a `RUN`. CI runs them before the
  push build.
- **A layer's digest must depend on content only.** Every runtime `COPY`
  lands directly under `/`; trees are assembled in their builder stage;
  `WORKDIR` comes after the copies. BuildKit records a parent directory's
  changed mtime, so copying into an existing directory gives a build-time
  digest.
- **`/venv` is dependencies only; the project is a `--target` install at
  `/app/pkg`.** Never install into the venv in the runtime, never `uv sync`
  the project. `/app/pkg` rather than `/app` because uvicorn puts its cwd
  on `sys.path` and a dist-info reachable twice breaks the court loader.
- **ffmpeg and git arrive as library closures from their own stages**, not
  apt packages in the runtime. The closure is proven by a structure test
  that runs `extract.py`'s four operations.
- **No uv, gosu or curl in the runtime**, and `VOLUME`, `mkvtoolnix`,
  `tesseract-ocr` stay commented out. Each has a reason in the Dockerfile
  and a structure test asserting its absence.
- **Every `RUN` opens with `echo "<area>: <intent>"`** and assembled trees
  are named for their content, so dive's history reads.
- Before claiming an image change is done: build, run the structure tests,
  and if a copy into the runtime changed, prove layer stability (two
  builds, only `/app` differs). Report sizes from `docker/layer-sizes.py`,
  which gives gzip as a registry stores it, not the uncompressed
  `docker images` column.

## Conventions

- Module docstrings carry the design rationale ("why this shape, what it
  guards against"). When changing behaviour in `jobs.py`, `pipeline.py`,
  `worker.py`, `remediate.py`, or `scoring.py`, update the docstring in the
  same edit — they are the primary spec for these invariants.
- Branch per change off `main` (`feat/...`, `fix/...`), merge back with a
  `Merge <branch>: <summary>` commit. Worktrees go in `.worktrees/`
  (gitignored).
- `docs/` holds the original spec (`docs/specs/`), the PoC plan
  (`docs/plans/`), `docs/scoring.md` (now the `logodds` judge's design
  rationale specifically — fusion strategies and outlier rejection moved
  from `scoring.py` into judge packages; read "expert" for "plugin" and the
  judge's own `config:` block for `ScoringConfig` throughout),
  `docs/BACKLOG.md` (agreed work whose shape is settled — startable without
  further decisions), `docs/integrations.md` (hard-won Sonarr/OpenSubtitles/provider
  behaviour — read before touching those clients), `docs/llm-identification.md`
  (measured results on what LLMs can identify, and why the prompts are shaped
  the way they are), `docs/docker-image.md` (why the image is shaped the way
  it is: the ideas, the measurements, and the alternatives rejected with
  numbers), and `docs/ROADMAP.md` (unsettled direction; items graduate to the backlog
  once their shape is agreed, and are deleted from the roadmap when they do).
  `docs/local-deployment.md` is gitignored operator notes.
- **External-service behaviour is verified live, not from docs or mocks.**
  Several integrations behave differently from their documentation
  (`docs/integrations.md`); a mocked test proves only that the code matches
  the mock.
