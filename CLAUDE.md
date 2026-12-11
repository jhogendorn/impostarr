# impostarr

## Commands

Backend (Python 3.12, `uv`; tool versions via `mise.toml`):

```sh
uv sync
uv run pytest -q                                  # full suite
uv run pytest tests/test_scoring.py::test_name    # one test
uv run ruff check .                               # line-length 100
IMPOSTARR_CONFIG=/path/to/impostarr.yml uv run uvicorn --factory impostarr.main:app --port 8000  # Vite proxy expects 8000
uv run python -m impostarr.evaluate FILE --expect tvdb:SxxEyy --config eval.yml  # README "Evaluate harness"
uv run python -m impostarr.evaluate --answers answers.yml --config eval.yml
```

`tests/assets/` generates fixture media with real `ffmpeg` (needed on PATH).

Frontend (`web/`, React 19 + Vite + Tailwind 4 + vitest): `npm ci`, `npm test [-- <file>]`, `npm run lint` (oxlint),
`npm run build` (`tsc -b && vite build` → `web/dist`).

Docker: `bash demo/e2e.sh` (throwaway Sonarr + Impostarr + synthetic library, `--down` for CI) and
`bash docker/smoke.sh` are slow. Image tests (seconds):

```sh
docker build -f docker/Dockerfile -t impostarr:latest .
container-structure-test test --image impostarr:latest --config docker/structure-tests.yaml
```

CI (`.github/workflows/build.yml`): ruff, pytest, vitest, `npm run build`, structure tests, then image build/push.

## Architecture

Single FastAPI process. `main.py` is the composition root (no module-level `app`): loads `Settings`, runs Alembic to
head, activates the external-plugin venv overlay, loads plugins and the transcriber, builds one `PipelineDeps` per
Sonarr instance, starts the `WorkerPool`, mounts `web/dist` at `/`. `maparr.py` is the client for the external maparr
service; the worker pool fails closed on its health check (no workers until it has answered healthy once; the
lifespan re-polls with a capped backoff, the API stays up and `/status.maparr` shows the latest poll).

1. **`discovery.py`** — polls Sonarr history (`poll_once`) or walks the library (`backfill_step`), creating `files` +
   `jobs` rows; batch and watermark/cursor commit once together (so it builds `Job` objects rather than calling
   `jobs.create_job`).
2. **`jobs.py`** — queue state machine; `VALID_TRANSITIONS` governs every status change. Claim is
   SELECT-then-conditional-UPDATE (no in-process locks); `heartbeat`/`release` fenced on `claimed_by`,
   `park`/`unpark`/`requeue`/`set_status_checked` on source status; lost fences raise `LeaseLost`/`InvalidTransition`.
   Each function commits its own session.
3. **`worker.py`** — orchestration: per-task `worker_id` (`dataclasses.replace` of `PipelineDeps`), lease reaper,
   hourly trash sweep, discovery loops; throttling via `throttle.py` (active hours, `jobs_per_hour` bucket, pause flag).
4. **`pipeline.py`** — `process_job`: asset extraction (probe → audio → subs → frames → transcript, cached by
   `assets.extract.fingerprint()` in `assets`), dupe detection, then `dag.executor.run_court()` → `NodeReport`,
   `dag.adapter.sheet_from_ruling()` → `ScoreSheet`, `route()` → verdict; persistence, remediation, phash corpus. DB
   access is synchronous inside the coroutine.
5. **`candidates.py`** — `candidate_key_from_ident()`: the executor keys each expert candidate from its ident alone
   (maparr episode ids); nothing normalises.
6. **`scoring.py`** — `route()` only (thresholds + per-instance auto flags → `matched`/`quarantine`/`inconclusive`/
   `remediate`); pure. Confidence fusion lives in judges (`docs/scoring.md`).
7. **`remediate.py`** — `remap` (hardlink to staging + Sonarr manual import) or `replace` (blocklist + delete +
   re-search, via `trash.py`); each step appends to `verdict.remediation_log` and commits.

`api/routes.py` is the whole REST surface (`/api/v1/...`) plus SSE `/events` (`api/events.EventBus`);
`api/logbuffer.py` backs `/logs`.

### Invariants

- Expert `confidence: 0.0` means "compared, no similarity"; "could not measure" is `abstain`.
- Plugin cache reuses only `status="ok"` rows; rows are append-only per execution.
- `ok` results include a candidate with `ident.series == "claimed"` (`PluginResult` validator); otherwise the executor
  stamps a derived zero on the claimed key (`dag/executor.py` "Claimed-key rule"; shape in `dag/report.py`).
- Courts are data-only (`dag/loader.py` check); `_check_no_secrets` refuses credential-shaped keys in court `config:`.
- `verdict.ruling` holds the full `NodeReport` tree; `plugin_results` rows alone are ambiguous across reruns.
- `dry_run` suppresses only Sonarr mutations and media-library writes; DB, assets and phash corpus still written,
  jobs still reach `remediated`, actions log `DRY-RUN: would ...`.
- Remediation re-entry is blocked only by a successful, non-DRY-RUN step in `MUTATING_STEPS`.
- An episode is a maparr id; a number is an `alt.<system>` entry read from a maparr document. Expert contract v2
  (`plugins/base.py` `CONTRACT_VERSION`): idents, `verdicts.claimed_episode_ids`, ruling keys, `proposed_action`
  targets and `phash_corpus.episode_ids` carry maparr ids. `files.*` keep Sonarr ids; the two meet only in
  `pipeline.py` (fails the job rather than guessing) and `api/routes.py` (label degrades to `episode <sonarr id>`, a
  verdict it cannot state in maparr ids is a 409). maparr (`impostarr.maparr`) is the only place numbers convert.
- A remap target is corroborated: named by two experts, or one expert's measured match (`logodds`
  `uncorroborated_alt_discount`/`corroborate_at`, `docs/scoring.md`); auto-remap counts the alternate's backers
  (`ScoreSheet.alt_support`: distinct experts by plugin name), not every `ok` expert. The adapter counts only experts
  whose every ancestor is `ok`: a gate's abstain or a check's discard hides its subtree.
- Module docstrings in `jobs.py`, `pipeline.py`, `worker.py`, `remediate.py`, `scoring.py` are the primary spec for
  these invariants.

### Plugins

Entry-point groups in the root `pyproject.toml`: `impostarr.experts` (`src/impostarr_expert_*`: whisper-subs, subs-llm,
transcript-llm, claim-verifier), `impostarr.judges` (`src/impostarr_judge_*`: linear, logodds, consensus, calibrate,
fallback, tier, gate, check), `impostarr.courts` (`src/impostarr_court_default/`, YAML only), `impostarr.transcribers`
(factory functions, `plugins/transcribers.py`). Experts and judges import only `impostarr.plugins.*`, `impostarr.dag`'s
public exports and `impostarr.llm`. Court grammar: `dag/document.py`; executor: `dag/executor.py`. Expert contract:
`plugins/base.py` (`identify()` never raises). An expert with `accepts_scope = True` takes a keyword-only `scope:
CandidateScope` (a judge's candidate list; claim-verifier does); a judge names the children it scopes in
`scoped_children` and must be `order_sensitive` (loader-checked). Interior notes go in `NodeReport.evidence`.
Contract version 2 (`CONTRACT_VERSION`): experts declare `contract_version = 2`; the loader refuses any other.

### Config, database, frontend

- `config.py`: pydantic-settings, one YAML (`IMPOSTARR_CONFIG`, default `/config/impostarr.yml`), env overrides
  `IMPOSTARR__SECTION__KEY` win; missing file → defaults. Options are documented in the field, `examples/impostarr.yml`
  and the README. Keys `court:`, `extensions:` (pip specs installed at boot into a venv overlay), `experts:`
  (operator-local options overlaid on the court's expert nodes; operator wins).
- SQLAlchemy 2 models in `models.py`; SQLite (WAL, 30s busy timeout) or Postgres via `db.dsn`. Alembic revisions in
  `src/impostarr/migrations/versions/`; `init_db` upgrades to head on startup. `alembic.ini` is for autogenerate only.
- `web/src/api/` is the only HTTP (`client.ts`) / SSE (`sse.ts`) code; `types.ts` mirrors `api/routes.py` by hand.
  `App.tsx` owns queue/tab/pagination state with per-fetch request tokens. Inspect panel: `InspectModal` +
  `Lhs/RhsPanel` + sections, data shaping in `lib/inspectData.tsx`. Tests colocated as `*.test.tsx`; jsdom does no CSS
  layout. Real-data recipe: `docs/local-deployment.md` (gitignored operator notes).

### Docker image

Design and measurements: `docs/docker-image.md`. Image checks live in `docker/structure-tests.yaml`, not `RUN`. Runtime
`COPY`s land directly under `/`, `WORKDIR` after copies (content-only digests). `/venv` holds dependencies only; the
project is a `--target` install at `/app/pkg` (uvicorn's cwd on `sys.path` would double the dist-info). ffmpeg and git
arrive as library closures from their own stages. No uv, gosu or curl in the runtime; `VOLUME`, `mkvtoolnix`,
`tesseract-ocr` commented out. Every `RUN` opens with `echo "<area>: <intent>"`. Gzip layer sizes:
`docker/layer-sizes.py`.

## Repo

- Branches off `main` (`feat/...`, `fix/...`), merged with `Merge <branch>: <summary>`. Worktrees in `.worktrees/`.
- `docs/`: `specs/`, `plans/`, `scoring.md` (logodds judge rationale), `BACKLOG.md` (settled work), `ROADMAP.md`
  (unsettled direction), `integrations.md` (observed Sonarr/OpenSubtitles/provider behaviour, differs from their docs),
  `llm-identification.md`, `docker-image.md`.
