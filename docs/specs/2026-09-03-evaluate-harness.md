# Evaluate harness: run the DAG against labeled media, locally

## Goal

Systematize the tune-deploy-rerun-read loop into: edit code or court in the
working tree, run one command against labeled media, read a scorecard. The
engine runs locally as a library — no deployed impostarr, no worker pool,
no API server, no queue. The only external *metadata* dependency is a
live Sonarr (read-only GETs), because the engine's metadata source today
is Sonarr's roster; the engine's own service dependencies (LLM providers,
OpenSubtitles) apply exactly as in production.

Built knowing where we're going: the numbering atlas
(`docs/ROADMAP.md`) will arrive as a `SeriesContext`-exposed service, and
this tool inherits it (and any future engine data source) automatically
because it wires the engine through the same composition root as `main.py`
— the harness never has its own opinion about data sources; it has the
engine's.

## Non-goals

- Not a replay/stub system. Experts, judges, extraction, routing all run
  for real. Iteration speed comes from the engine's own asset/result
  caching against a local scratch DB, with the media present to
  fingerprint.
- Not isolated from Sonarr. A live Sonarr is assumed (established
  decision); it is only ever read.
- Not an impostor simulator in v1. The claim comes from Sonarr, so
  testing a deliberate mislabel means mislabeling a file in a library
  (future work, below) — not faking a claim via flag.

## CLI

One module: single-file and batch evaluation, plus `--compare`:

```sh
# single file
uv run python -m impostarr.evaluate /media/.../S05E18.mkv \
    --expect tvdb:S05E18 --config eval.yml [--court path/to/court.yml] \
    [--label "logodds, penalty off"] [--verbose] [--allow-degraded]

# batch
uv run python -m impostarr.evaluate --answers s05.yml --config eval.yml \
    [--court ...] [--label ...]
uv run python -m impostarr.evaluate --compare [N] --config eval.yml
```

- `--config` is an impostarr YAML (Sonarr url/key, LLM keys, transcriber,
  court, refsubs, `state_dir`). The tool forces `dry_run: true` AND
  `approval_required: true` regardless of the file: dry-run suppresses
  Sonarr/media mutations (the engine invariant — remediation code may
  still run and log), approval-required stops auto-remediation from being
  chosen at all. Discovery loops and the worker pool are never started.
  `extensions.sources` is unsupported in v1 (working-tree plugins only)
  and refuses at startup if set.
- `--court` overrides the config's court with a YAML document path. This
  is a small loader addition, not a bypass: the path variant runs the same
  `CourtDocument` parse, data-only check, secret check, and registry
  validation as entry-point loading (`dag/loader.py` grows a
  load-from-path that shares every check). Without the flag, editing
  `src/impostarr_court_default/court.yml` in the working tree is
  equivalent.
- A config with `db.dsn` set is refused at startup: evaluation writes
  jobs/verdicts and must never land in a shared or production DB — the
  scratch DB is always the `state_dir` SQLite default.
- `state_dir` holds the scratch SQLite DB; extracted asset files go to
  `assets_dir`, which the evaluator defaults to `<state_dir>/assets` when
  the config doesn't set it. Both persistent by design: the second run of
  the same file hits the engine's fingerprint caches (media is local,
  `path.stat()` works) and only changed layers re-execute.

## Claim and expectation

- **Instance**: v1 requires the config to define exactly one Sonarr
  instance and errors otherwise — an instance selector is not worth its
  surface until a second labeled library exists.
- **Claim**: resolved by asking Sonarr which episode(s) the file is mapped
  to (series scan + episodefile match on path), exactly as production
  discovery would see it. Never supplied by flag. A file Sonarr does not
  know is an error, not a guess.
- **Expectation**: a typed numbering tuple, `source:SxxEyy` (e.g.
  `tvdb:S05E18`), honoring the numbering invariant — a bare `SxxEyy` is
  rejected. Multi-episode: `tvdb:S05E01-E02`. Any `ResolvableSource`
  (`tvdb`/`tmdb`/`absolute`/`scene`, `impostarr.numbering`) resolves
  today through `normalize.py`'s matchers over the Sonarr roster —
  the same conversion path candidates use. `declared` and unknown
  sources (e.g. `tvmaze`, until the atlas adds it to the type) fail with
  "unresolvable source", not silence.
- Both resolve to episode-id sets; PASS/FAIL is an id-set comparison —
  the only legal cross-source comparison.

## Answers file (batch)

```yaml
files:
  - path: /media/tv/American Dad!/Season 05/....S05E18....mkv
    expect: "tvdb:S05E18"
  - path: ...
    expect: "tvdb:S05E19"
```

Sonarr connection details live in `--config` only (one source of truth);
the answers file carries no endpoints or credentials.

Paths are local filesystem paths. They map to Sonarr episodefile records
through the instance's existing `path_mappings` config (the same
longest-prefix translation discovery uses); a path matching zero or
multiple episodefiles is a per-file error. `expect` uses the same tuple
syntax as `--expect`. The answers file carries truth only — no claims, no
scores.

## Mechanics

1. **Composition builder**: extract from `main.py` the
   settings → migrations → plugin load → court load → `PipelineDeps`
   wiring into a shared function both `main.py` and the evaluator call.
   The evaluator's variant skips: venv-overlay install (working tree is
   the code under test), worker pool, discovery loops, API app.
2. **Job synthesis**: for each answers entry, upsert the `files` row from
   Sonarr's view of the file and reuse **one job row per file across
   runs** — the executor's result cache is scoped by `job_id`, so a fresh
   job per run would defeat the caching the iteration loop depends on.
   Each run walks the real state machine: create the job once
   (`pending`), thereafter `jobs.requeue()` it, then `jobs.claim()` it
   with the evaluator's worker id — `process_job` documents that it
   trusts an already-held active lease, and the evaluator honors that
   contract rather than poking statuses directly. Then await
   `process_job`. Sequential in v1 (`pool_size`
   semantics don't apply; LLM provider rate limits are the real ceiling).
3. **Scoring**: read the verdict + `ruling` tree from the scratch DB —
   specifically the verdict row created by *this run's* processing of the
   job (newest row for the job, and its `created_at` must postdate the
   run start; reruns append verdicts, so "the verdict" is otherwise
   ambiguous). Per
   file: outcome, s_claimed, s_alt, PASS/FAIL vs expectation, each
   expert's top pick (mapped to episode-ids) and whether it equals truth,
   abstain/error/derived counts. Batch: confusion matrix over outcomes,
   per-expert top-1 accuracy, total duration and token/cost sums from
   node stats.
4. **Run log**: every batch run appends one JSON line (label, git
   describe, court name/path, per-file results, aggregates) to
   `<state_dir>/runs.jsonl`. `--compare [N]` renders the last N runs side
   by side; it takes the same `--config` (that is where `state_dir`, and
   therefore the log, lives). The scorecard is the artifact; scrollback is not.
5. **Staleness visibility**: for each expert, the scorecard marks whether
   its result was computed this run or served from the executor's cache.
   `created_at` cannot carry this (cache reuse also writes rows), so the
   executor records a cache-hit marker on the node evaluation it already
   produces (an addition to its stats/evidence, made in this change) and
   the scorecard reads that. A prompt edit without a version bump then
   shows up as "cached", making the no-op iteration visible instead of
   silently convincing.

## Error handling

- The engine deliberately degrades when tools are missing
  (`NullTranscriber`, LLM abstains, ffmpeg failure at extraction) — fine
  for a resilient daemon, poison for a measurement: a degraded run scores
  a different engine than the one being tuned. The evaluator therefore
  preflights ffmpeg/ffprobe, the configured transcriber's import, and
  LLM key presence itself, and refuses to run with the missing
  prerequisite named — `--allow-degraded` overrides, and the scorecard
  and run log then record the degradation.
- Unloadable court (config or `--court`): startup failure — the court is
  global, so no scorecard exists without one.
- File not in Sonarr, unresolvable expectation: per-file error recorded in
  the scorecard; batch continues.
- The engine's own failure modes (expert error/abstain, extraction
  failure) are results, not harness errors — they appear in the scorecard
  as the engine reported them.

## Testing

- Unit: expectation-tuple parsing (rejects bare numbers, unknown sources),
  answers-file loading, claim resolution against a mocked Sonarr,
  scorecard computation from fixture verdicts, run-log append/compare.
- End-to-end smoke: reuse `tests/assets/` fixture media (real ffmpeg,
  already gated on ffmpeg presence) with a mocked Sonarr and a fake-expert
  court to walk one file from CLI to PASS.

## Future work (explicitly out of v1)

- Impostor mode: hardlink a labeled file into the library under a wrong
  name, answers file states the truth — exercises false-negative rate
  with a physically mislabeled file.
- Expectation sources beyond `ResolvableSource` (e.g. `tvmaze:`),
  resolved through the numbering atlas.
- Parallel job execution if provider rate limits stop being the ceiling.

## Shipped deviations

- Job claiming uses `jobs.claim_for_api(session, job, worker_id,
  from_statuses={"pending"})` rather than `jobs.claim_next` — claiming the
  exact row `run_file` just created/requeued by id, not "the oldest
  pending job in the table," so one stray pending job elsewhere can't
  cascade a claim mismatch into every later file of a batch run; the
  implementation plan was amended to this before Task 4 shipped.
- `scorecard.aggregate`'s per-expert top-1 accuracy is keyed by
  `node_path`, with `plugin` carried alongside for display, not keyed by
  plugin name alone — two nodes running the same expert with different
  `config:` are distinct engines and must not be conflated into one
  accuracy figure.
- A `matched` verdict with no ruling tree can still score PASS, via
  `claimed_ids` alone (`scorecard.score_file`'s ruling-independent
  PASS/FAIL rule) — unreachable through the evaluate CLI, since the court
  always produces a ruling, but reachable for a direct caller of
  `run_file`/`score_file` whose verdict came from a non-court source.
- `runner.RunOutcome` carries `claimed_ids` threaded straight from claim
  resolution (`claims.resolve_file`), not derived from the ruling tree:
  `scorecard.py` never trusts a ruling's plugin-authored
  `evidence["claimed"]` flags to grade PASS/FAIL, since any expert can
  attach that key to any candidate.
- Preflight's LLM-key check hardcodes the two in-repo LLM-backed experts
  (`subs-llm`, `transcript-llm`) rather than generically introspecting the
  registry, because `preflight`'s signature has no registry to look one up
  from — guarded against silently going stale by
  `tests/evaluate/test_cli.py`'s drift-guard tests, which pin the shared
  default base URL and assert every registry expert with a `providers`
  config field is in the hardcoded set.
- Two known limitations, recorded rather than fixed in v1: the CLI never
  configures the `impostarr` logger (`main.py`'s `create_app` does; the
  evaluator does not), so INFO-level engine log lines (e.g. `DRY-RUN:
  would ...`) go nowhere by default; and `assets_dir` redirection
  (`load_eval_settings`) can't distinguish "left at the packaged default"
  from "explicitly set to `/assets`" — an operator who explicitly
  configures `assets_dir: /assets` still gets silently redirected to
  `<state_dir>/assets`.
- `resolve_file` takes the `ClaimCache` (which binds the client), not a
  separate client parameter — a bare client alongside a cache went unused
  at every real call site.
- `make_deps` takes `sonarr_client` explicitly; the caller constructs the
  client (main's lifespan and the CLI each need their own handle).
- The path-court variant skips the data-only *wheel scan* by construction
  — one YAML document is the entire package content; the secret check and
  registry validation still run (see `dag/loader.py`).
- The e2e smoke generates its own fixture clip rather than reusing
  `tests/assets/` media: pytest conftest fixtures are directory-scoped and
  invisible to a sibling test package.
