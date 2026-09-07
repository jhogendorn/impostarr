# Courts: composable identification design

Status: agreed design, pre-implementation. Supersedes the flat plugin list +
`scoring.aggregate()` engine and the "Composable scoring DAGs" roadmap entry.

## Motivation and scope

The identification engine becomes a tree of pluggable nodes — a court — that
owns both **execution** (which experts run, in what order, when to stop
early) and **scoring** (how their opinions fuse into one score sheet). This
subsumes the former backlog items "plugin instances, provider groups, tiered
execution" and absorbs the LLM prompt/schema redesign into the rebuild of the
expert plugins against the new contract.

**Routing stays outside the court.** The court's root emits a `NodeReport`
like every other node; a fixed core adapter derives today's `ScoreSheet`
from it (`s_claimed` = the claimed key's confidence; `s_alt`/`alt_key`/
`alt_kind` = the best non-claimed candidate and its kind;
`applicable_count` = the number of `ok` expert reports in the tree), and
`scoring.route()` remains a fixed core function applying thresholds and
per-instance auto flags to that sheet. A community court can mis-score — and
a bad score can still steer a job's outcome through the thresholds — but it
can never change routing/remediation policy or bypass the operator's
thresholds and auto flags: that boundary is core code.

## Taxonomy

Three installable kinds. Experts testify, judges weigh, the court returns a
verdict — and Impostarr decides whether the file is who it claims to be.

| Kind | Entry-point group | Contract |
| --- | --- | --- |
| **expert** | `impostarr.experts` | Leaf. Job assets in, `NodeReport` out. Does I/O against the file (formerly "identifier plugin"). |
| **judge** | `impostarr.judges` | Interior. Child handles in, `NodeReport` out. `pure: true` ⇒ hears all children, replayable (executor-verified). |
| **court** | `impostarr.courts` | No code. A document + dependency manifest convening experts and judges. |

Rules:

- **One thing per plugin.** A judge implements one algorithm; an expert
  measures one kind of evidence. Config tunes behaviour, config never
  switches it (`reject_outliers: true` tunes; `method: logodds|linear` would
  switch and is forbidden — those are two judges). Config MAY reference
  another plugin by name (e.g. `tier`'s `fuse_with: logodds`): that is
  composition, the same relationship `hears:` expresses, not an embedded
  alternative algorithm. Composition is realized through a `JudgeContext`
  passed to `weigh(children, config, ctx)`: `ctx.resolve_judge(name)`
  returns the referenced judge instance, and `ctx.handle_for(report)` wraps
  an already-evaluated report as a `ChildHandle` so one judge can convene
  another over reports it has heard. The executor constructs the context;
  judges never touch the registry directly.
- **Plugin metadata is class attributes** on the contract base classes:
  `JudgePlugin.pure: ClassVar[bool]` and
  `JudgePlugin.order_sensitive: ClassVar[bool]` (plus name/version as
  today). Not entry-point extras, not manifest fields — one place,
  importable, type-checked. The judge contract lives in
  `impostarr/plugins/judge.py`, a sibling of `base.py` (expert contract) —
  one module per taxonomy kind. The normalized-candidate types live in the
  leaf module `impostarr/candidates.py` (pydantic/stdlib only; `normalize.py`
  re-exports them) so `dag/report.py` never transitively imports the plugin
  contract modules — this is what keeps the contract importable in every
  import order without cycles.
- Transcriber backends (`impostarr.transcribers`) are unchanged: extraction
  infrastructure, not court nodes.
- "DAG" remains the correct term for the structure in architecture docs;
  "court" is the product noun for the installable kind.

### Package layout and naming

One directory per plugin under `src/`, each a one-module, one-entry-point,
copy-me example. PyPI naming mirrors it: `impostarr-expert-<name>`,
`impostarr-judge-<name>`, `impostarr-court-<name>`.

```
src/
  impostarr/
    dag/                  # report.py, document.py, executor.py, loader.py
    scoring.py            # shrinks to route() + Thresholds
  impostarr_expert_whisper_subs/    # renamed from impostarr_plugin_*
  impostarr_expert_subs_llm/
  impostarr_expert_transcript_llm/
  impostarr_judge_linear/
  impostarr_judge_logodds/
  impostarr_judge_consensus/
  impostarr_judge_calibrate/
  impostarr_judge_tier/
  impostarr_judge_fallback/
  impostarr_court_default/          # court.yml + manifest, no code
```

The `impostarr.identifiers` group and `impostarr_plugin_*` packages are
renamed in one mechanical commit (pre-1.0, one known deployment).

## NodeReport: the uniform node contract

Every node — expert leaf or judge — emits the same shape. An interior node's
output is indistinguishable in form from a leaf's; that is what makes the
grammar freely nestable.

- `status`: `ok` | `abstain` | `error` | `skipped`.
  - `abstain` = ran, could not measure ("outside my expertise").
  - `error` = failed to run.
  - `skipped` = the executor never evaluated this node (tier not reached,
    early exit). **Stamped by the executor, never self-reported.**
  - Min-evidence accounting counts these distinctly: `skipped` nodes are
    not executions and never count toward or against minimum evidence.
  - `skipped` reports ARE persisted (the evidence tree must be complete:
    "the paid tier never ran" is information) but are **never cache-reused**
    — cache reuse remains `ok`-only, exactly as today.
- `candidates`: list of `{key, confidence, evidence}`. `key` is the existing
  **normalized candidate union** from `normalize.py` — `in_series`
  (episode-id set), `cross_series` (external ids), or `junk` — since routing
  uses the kind to choose remap vs replace. Normalization happens once at
  the leaf boundary, applied by the executor to raw expert output, so judges
  only ever compare like keys.
- **Claimed-key rule.** An `ok` expert result must assert a claimed-series
  candidate (today's `PluginResult` validator, unchanged). If none of its
  candidates *normalize* to the claimed key, the executor records a derived
  `0.0` claimed-key candidate flagged `derived: true` in evidence — a real
  inference (the expert asserted a different episode, implicitly disputing
  the claim), matching today's `aggregate()` behaviour but now visible in
  the evidence tree instead of silently injected. This is the only
  *executor*-derived confidence. An expert may itself derive a claimed-key
  confidence from a successful inference (e.g. the LLM experts'
  `max(0, 1 - llm_confidence)` after the model asserted a different episode
  — see `docs/scoring.md`), provided provenance marks it derived; what
  remains forbidden for every node is turning "could not measure" into any
  number — that is always `abstain`.
- `evidence`: structured per-candidate payload — similarity scores,
  `evidence_quotes`, provenance (model from response body, attempts list),
  ref-vs-number disagreement flags. Judges aggregate child evidence; they
  never fabricate it.
- `children`: the child reports consumed, by node id — the run is a
  self-describing tree the inspect panel renders ("why this score" = walk the
  tree). Outlier exclusions are annotations on the rejecting judge's node,
  replacing the special-cased `outliers_excluded` field.
- `stats`: duration, tokens/cost per node (telemetry backlog lands here).

**Generalized evidence-integrity invariant:** no node may emit a confidence
for a key it did not measure or derive from a child that measured it. A
confidence of 0.0 means either "compared, found nothing" or a
provenance-marked derived disputation (the claimed-key rule above — the
node measured *something else* and asserted it instead); it never means
"could not measure" — that is `abstain`. This is the false-zero rule,
stated once at the contract level.

## Executor

Core code (`impostarr/dag/executor.py`), not pluggable. Owns everything a
plugin must not be trusted with:

- **Child handles.** A judge never touches children directly; it receives
  handles and asks the executor to evaluate them. Caching (input
  fingerprints), `plugin_results` persistence, and timing all happen at that
  boundary. A judge can only choose *which* children run and how reports
  fuse; it cannot bypass persistence or accounting. Unevaluated handles
  become `skipped` reports.
- **`dry_run` is untouched by the court.** Courts always execute fully —
  experts run, reports persist, assets and phash rows are written. The
  `dry_run` invariant stays exactly as documented in `CLAUDE.md`:
  suppression applies only to Sonarr API mutations and media-library
  filesystem writes, downstream of routing. The executor has no dry-run
  behaviour.
- **Sessions.** Node evaluation holds no DB session. The executor opens a
  short-lived session per persistence event (cache lookup; report row
  write + commit), preserving the repo convention that every DB-touching
  operation commits its own session — which is also what makes concurrent
  child evaluation safe without sharing a session across tasks.
- **Purity verification.** A judge declaring `pure: true` that leaves a child
  unevaluated is a detected contract violation. The backtest harness replays
  exactly the verified-pure nodes from stored reports.
- **Parallelism.** Children of a node may evaluate concurrently; order is
  meaningful only to judges that declare it (tier, fallback).

## Court document grammar

Four universal keys; everything plugin-specific lives under `config:`.

- `judge:` / `expert:` — node type and plugin name.
- `config:` — validated against *that plugin's* declared schema (pydantic).
  A typo fails at load with the plugin's own field list. Plugin-specific
  settings never appear outside `config:`.
- `hears:` — children (judges only).
- `label:` — optional human name, used by the inspect panel and logs.

```yaml
name: default

court:
  - judge: tier
    config: {satisfied_when: {claimed: 0.95}}
    hears:
      - judge: logodds
        label: free experts
        config: {reject_outliers: true}
        hears:
          - expert: whisper-subs
          - expert: subs-llm
            config: {provider: ollama, model: qwen2.5}
      - judge: logodds
        label: paid experts
        hears:
          - expert: subs-llm
            config: {provider: openai, model: gpt-4o-mini}
          - expert: transcript-llm
```

Reading: the court tries to resolve with free/local experts; only if their
pooled evidence is not decisive does it spend on paid APIs, and all heard
evidence fuses into the ruling.

- Dedupe via stock YAML anchors; an optional `snippets:` top-level section is
  a semantically-ignored parking spot for anchors.
- `court:` is a list; validation requires exactly one root node (error
  message: "wrap them in a judge").
- Load-time validation: every referenced plugin resolves to an installed,
  registered entry point; unknown names/cycles fail with the path to the
  offending node.
- **Named instances are call sites.** Config lives at every use; a node's
  identity for `plugin_results` rows is its tree path + config
  fingerprint. Cache *reuse* is keyed on config (plus job inputs), not
  path: two call sites asking the same question share the cached answer
  (`dag/executor.py`'s `_lookup_cache`; clarified by
  `docs/specs/2026-09-03-court-vocabulary-design.md`). The former "named
  instances" backlog concept is subsumed.

### Initial judges

| Judge | Pure | One thing |
| --- | --- | --- |
| `linear` | yes | weighted arithmetic opinion pool (today's `fusion: linear`) |
| `logodds` | yes | log-odds opinion pool; `reject_outliers` screens testimony first (today's default engine) |
| `consensus` | yes | intra-group vote → one signal |
| `calibrate` | yes | unary; remaps one child's confidences (Platt/isotonic hook) |
| `tier` | no | hears children in order, keeps a running fusion (`fuse_with:`, default `logodds`); stops when `satisfied_when` is met by the running result. Evidence from earlier tiers is never discarded. |
| `fallback` | no | first `ok` child wins |

Future judges (Dempster–Shafer, rank fusion, correlation discounting) are the
evidence-fusion research spike's deliverables, shipped as ordinary judge
packages and backtested via replay.

## Court distribution: data-only wheels

A court ships as a pip package for one-shot install (`pip install
impostarr-court-anime` pulls its expert/judge deps via `Requires-Dist`), but
is enforced as a **composer that provides no code**:

- The loader **never imports** court packages. Discovery convention: a
  court wheel declares an `impostarr.courts` entry point whose value is a
  file pointer (`<package>:court.yml`), which the loader resolves through
  `importlib.metadata.distribution(...).files` and reads as text — the
  entry point is never `load()`ed, unlike expert/judge entry points. Python
  code in the wheel never executes, and the loader rejects wheels whose
  file list contains modules beyond an empty `__init__.py`.
- At load, every node must resolve to a registered expert/judge or the court
  refuses to load.
- Honest limit: pip cannot stop a dependency from being an arbitrary package.
  The "deps are valid plugins" check happens at impostarr load time; experts
  and judges are code you chose to install. The court layer adds none of its
  own.

`impostarr_court_default` ships in the image like the expert packages do,
resolved through the same discovery path as any community court — the default
is permanently proving the format. It reproduces today's behaviour: logodds +
outlier rejection over all three experts, no tiers.

## Migration

Breaking config change, pre-1.0, no compatibility shim:

- `plugins:` and `scoring:` (fusion/outlier fields) are replaced by three
  sections: `court: <name>` (default: `default`) selecting the court;
  `extensions: {sources: [...]}` replacing `plugins.sources` as the
  boot-time pip-install list for expert/judge/court wheels (same overlay
  venv mechanism in `main.py`); and `experts: {<name>: {<options>}}` —
  operator-local per-expert options (endpoints, credentials, model
  choices: deployment infrastructure that a shareable court must never
  carry).
- **Config merge rule.** An expert node's effective config = the court
  node's `config:` (behavioural intent, shareable) overlaid by the
  operator's `experts.<name>` options (deployment infra) — **operator
  wins on conflict**. The merge happens in the court-loading path before
  config-model validation, so a court that works unconfigured also works
  configured, and validation errors always describe the effective config.
- **Secrets never live in court documents** — courts are shareable.
  Provider credentials (LLM API keys, OpenSubtitles) stay in `impostarr.yml`
  / env; an expert's `config:` in a court names a provider, and the
  credential resolves locally at load time.
- `scoring.py` keeps `route()` and `Thresholds`; `aggregate()` and
  `ScoringConfig` fusion fields move into the judge packages.
- `docs/scoring.md` becomes the design rationale for the `logodds` judge;
  the false-zero/evidence-integrity section moves to the NodeReport contract
  docs.
- **DB shape** (one Alembic revision): `plugin_results` becomes the
  per-node report store — existing columns stay; new columns `node_path`
  (court tree path), `node_config_fingerprint`, `node_label`, and
  `parent_path`; the status enum gains `skipped`; `stats` fields (duration,
  tokens in/out, cost, provider, model) land as columns per the telemetry
  backlog item. That item's run-context snapshot and aggregates endpoint
  stay in backlog scope — not part of this migration. Rows remain
  append-only, one per node report — including executor-stamped `skipped`
  rows, which record a decision not to execute. The ruling's derived `ScoreSheet` persists
  on the verdict as today.
- **API shape**: the job-detail response keeps flat `plugin_results` rows
  (now carrying node identity) and adds the report tree for the inspect
  panel's evidence view. **The tree's source is `verdict.ruling`** — the
  serialized `NodeReport` snapshot persisted with the verdict — not a
  reconstruction from `plugin_results` rows: rows are append-only across
  reruns with no run identifier, so row-based reconstruction is ambiguous
  by design. Rows serve telemetry, cost queries, and superseded-run
  history; the ruling column is the authoritative "tree behind this
  verdict". (Size note: the snapshot scales with court width/depth and
  evidence payloads; acceptable now, revisit if evidence_quotes grow it
  materially.) `web/src/api/types.ts` updates alongside, per convention.
- The LLM prompt/schema redesign (former backlog item 1) is implemented as
  part of rebuilding `subs-llm`/`transcript-llm` against the NodeReport
  contract, not as a separate pass. **`docs/BACKLOG.md` item 1 is normative
  for that rebuild**, in full: episode list with synopses, opaque-ref answer
  channel, season/episode + numbering convention as cross-check only, no
  season scoping, ranked multi-candidate output with empty/"none of these"
  allowed, `json_schema` + `strict` where supported, anchored confidence
  rubric, `evidence_quotes` as a schema field, provenance from the response
  body plus an attempts list.
- Acceptance gate: re-run American Dad S05 as the calibration benchmark after
  the court + rebuilt experts land. A correctly-labelled season should come
  back overwhelmingly matched.

## Out of scope

- Routing/remediation changes (sentencing stays core).
- New experts (vision, OCR, character recognition) — they arrive later as
  ordinary expert packages against this contract.
- Choosing the final fusion formula — that is the research spike, now shaped
  as "write and backtest judge packages".
- Any node-flow editor UI. Courts are documents.
