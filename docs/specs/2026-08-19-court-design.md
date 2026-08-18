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

**Routing stays outside the court.** The court's root emits a score sheet;
`scoring.route()` remains a fixed core function applying thresholds and
per-instance auto flags. A community court can mis-score, but it can never
change what actions are taken — the safety boundary is core code.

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
  switch and is forbidden — those are two judges).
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
  - Min-evidence accounting counts these distinctly.
- `candidates`: list of `{key, confidence, evidence}`. `key` is a
  **normalized episode-id set** — normalization (`normalize.py`) happens once
  at the leaf boundary, applied by the executor to raw expert output, so
  judges only ever compare like keys. An `ok` report must include the claimed
  key (today's plugin invariant, now enforced on every node).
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
confidence of 0.0 means "compared, found nothing", never "could not measure"
— the latter is `abstain`. This is the false-zero rule, stated once at the
contract level.

## Executor

Core code (`impostarr/dag/executor.py`), not pluggable. Owns everything a
plugin must not be trusted with:

- **Child handles.** A judge never touches children directly; it receives
  handles and asks the executor to evaluate them. Caching (input
  fingerprints), `plugin_results` persistence, timing, and dry-run
  suppression all happen at that boundary. A judge can only choose *which*
  children run and how reports fuse; it cannot bypass persistence or
  accounting. Unevaluated handles become `skipped` reports.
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
  identity for caching and `plugin_results` is its tree path + config
  fingerprint. The former "named instances" backlog concept is subsumed.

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

- The loader **never imports** court packages. It discovers them via
  `importlib.metadata` and reads `court.yml` + manifest straight from the
  installed distribution's files. Python code in the wheel never executes,
  and the loader may reject wheels containing modules at all.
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

- `plugins:` and `scoring:` (fusion/outlier fields) are replaced by
  `court: <name>` (default: `default`). Thresholds and auto flags stay where
  they are — routing is untouched.
- `scoring.py` keeps `route()` and `Thresholds`; `aggregate()` and
  `ScoringConfig` fusion fields move into the judge packages.
- `docs/scoring.md` becomes the design rationale for the `logodds` judge;
  the false-zero/evidence-integrity section moves to the NodeReport contract
  docs.
- `plugin_results` grows node identity (tree path + config fingerprint) —
  Alembic revision required.
- The LLM prompt/schema redesign (former backlog item 1) is implemented as
  part of rebuilding `subs-llm`/`transcript-llm` against the NodeReport
  contract, not as a separate pass.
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
