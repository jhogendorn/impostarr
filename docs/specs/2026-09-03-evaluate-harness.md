# Evaluate harness: run the DAG against labeled media, locally

## Goal

Systematize the tune-deploy-rerun-read loop into: edit code or court in the
working tree, run one command against labeled media, read a scorecard. The
engine runs locally as a library — no deployed impostarr, no worker pool,
no API server, no queue. The only external dependency is a live Sonarr
(read-only GETs) because the engine's metadata source today is Sonarr's
roster.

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

One module, two forms:

```sh
# single file
uv run python -m impostarr.evaluate /media/.../S05E18.mkv \
    --expect tvdb:S05E18 --config eval.yml [--court path/to/court.yml] \
    [--label "logodds, penalty off"] [--verbose]

# batch
uv run python -m impostarr.evaluate --answers s05.yml --config eval.yml \
    [--court ...] [--label ...]
uv run python -m impostarr.evaluate --compare [N]
```

- `--config` is an ordinary impostarr YAML (Sonarr url/key, LLM keys,
  transcriber, court, refsubs, `state_dir`). The tool forces
  `dry_run: true` regardless of what the file says and never starts
  discovery, workers, or remediation.
- `--court` overrides the config's court with a YAML document path, so
  court iteration does not require editing config or installing a package.
- `state_dir` holds the scratch SQLite DB and extracted asset files.
  Persistent by design: the second run of the same file hits the engine's
  fingerprint caches (media is local, `path.stat()` works) and only
  changed layers re-execute.

## Claim and expectation

- **Claim**: resolved by asking Sonarr which episode(s) the file is mapped
  to (series scan + episodefile match on path), exactly as production
  discovery would see it. Never supplied by flag. A file Sonarr does not
  know is an error, not a guess.
- **Expectation**: a typed numbering tuple, `source:SxxEyy` (e.g.
  `tvdb:S05E18`), honoring the numbering invariant — a bare `SxxEyy` is
  rejected. Multi-episode: `tvdb:S05E01-E02`. Only `tvdb:` is resolvable
  today (via the Sonarr roster, the engine's one numbering view); the
  parser accepts the general form so `tvmaze:`/`scene:` become resolvable
  when the atlas lands, and until then they fail with "unresolvable
  source", not silence.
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

Paths are matched against Sonarr's episodefile records; `expect` uses the
same tuple syntax as `--expect`. The answers file carries truth only — no
claims, no scores.

## Mechanics

1. **Composition builder**: extract from `main.py` the
   settings → migrations → plugin load → court load → `PipelineDeps`
   wiring into a shared function both `main.py` and the evaluator call.
   The evaluator's variant skips: venv-overlay install (working tree is
   the code under test), worker pool, discovery loops, API app.
2. **Job synthesis**: for each answers entry, upsert the `files` row from
   Sonarr's view of the file and create a **fresh job per run** (append-only
   job history in the scratch DB; no rerun transitions to reason about),
   then call `process_job` directly and await it. Sequential in v1 (`pool_size`
   semantics don't apply; LLM provider rate limits are the real ceiling).
3. **Scoring**: read the verdict + `ruling` tree from the scratch DB. Per
   file: outcome, s_claimed, s_alt, PASS/FAIL vs expectation, each
   expert's top pick (mapped to episode-ids) and whether it equals truth,
   abstain/error/derived counts. Batch: confusion matrix over outcomes,
   per-expert top-1 accuracy, total duration and token/cost sums from
   node stats.
4. **Run log**: every batch run appends one JSON line (label, git
   describe, court name/path, per-file results, aggregates) to
   `<state_dir>/runs.jsonl`. `--compare [N]` renders the last N runs side
   by side. The scorecard is the artifact; scrollback is not.
5. **Staleness visibility**: for each expert, the scorecard marks whether
   its result was computed this run or served from cache
   (`plugin_results.created_at` vs run start). A prompt edit without a
   version bump shows up as "cached", making the no-op iteration visible
   instead of silently convincing.

## Error handling

- Missing ffmpeg/whisper/LLM keys: fail at startup with the missing
  prerequisite named, before touching any file.
- File not in Sonarr, unresolvable expectation, unloadable court: per-file
  error recorded in the scorecard; batch continues.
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
- Non-tvdb expectation sources, resolved through the numbering atlas.
- Parallel job execution if provider rate limits stop being the ceiling.
