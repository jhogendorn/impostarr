# Court vocabulary: control-flow judges, the candidate-scope seam, and a verify-first default court

## Status (2026-12-10)

Built: `NodeReport.evidence`; the candidate-scope seam in full
(`CandidateScope`, `accepts_scope`, `evaluate(scope=...)`, `scoped_children`
and its loader check, the scope in the fingerprint and in
`evidence["scope"]`); the `gate` and `check` judges, `check` with the two
amendments marked below; `claim-verifier` accepting a scope; the adapter's
ancestor rule (without `advisory`), with `alt_support` counting distinct
experts by plugin name so one checker heard under two `check` nodes counts
once. The shipped default court is an interim shape, not "The reference
court" below: `tier[whisper-subs, gate(calibrate(claim-verifier)),
check(subs-llm, claim-verifier), check(transcript-llm, claim-verifier)]`
(see `src/impostarr_court_default/court.yml`).

Not built: `feed`, `retriever`, `advisory`, scope support in `subs-llm` and
`transcript-llm`, spend telemetry, and nesting skipped children into the
ruling tree (skipped nodes are still `plugin_results` rows only). Unscoped
expert fingerprints keep their old payload (no `scope` key), so existing
cache rows stay valid.

## Why

The evaluate harness's S05 baseline (run log 2026-09-03, 14/20 matched
against a gold-labeled, fully-correct season) decomposed the remaining
failures into measured causes:

- The 405-episode roster fed to the LLM experts is the dominant token cost
  (~15–25k/call) and the amplifier of every hard failure: all four
  both-experts-wrong cases were *cross-season* picks where a real dialogue
  element (a recurring bit, a B-plot) matched some other episode's
  synopsis or title better than the true episode's 1–3-line synopsis.
- Two false quarantines had one correct expert outvoted by the other's
  single confidently-wrong alternate.
- Wrong-pick confidences were inflated by evidence quotes that do not
  occur in the input (synopsis echoes, the theme song); nothing verifies
  quotes.
- The experts see only the first 80 cues / 100 segments of the episode —
  the slice every episode shares (cold open, theme song).

The original court design shipped only *fusion* judges (`linear`,
`logodds`, `consensus`, `calibrate`) plus two routing primitives
(`tier`, `fallback`). Nothing in the vocabulary can express "check this
cheap answer, halt if it verifies, set it aside if it's undecided and
continue" — control flow as court documents is the architecture's promise
and the vocabulary is what's thin. This spec adds the control-flow family,
the one executor seam they need, two additive `NodeReport` fields, two
new experts, and the expert-level evidence fixes, so that the verify-first
court is expressible as data.

Settled in discussion and binding here: the full-roster prompt is dead
(never send hundreds of summaries to a model — it survives only as the
unscoped mode of the existing experts, for the old flat court, and no
judge defaults to it); no dynamic tool-wiring
(retrieval and checking happen as experts/judges, not agent loops); the
numbering atlas is out of scope entirely.

## The candidate-scope seam (executor contract change)

One new mechanism carries everything: a judge may scope an expert child's
invocation to an explicit candidate set.

- `IdentifierPlugin.identify(claimed, assets, ctx)` gains a keyword-only
  `scope: CandidateScope | None = None`. `CandidateScope` (in
  `impostarr.plugins.base`, exported from `impostarr.plugins`) is a small
  frozen model: an ordered list of episode-id frozensets (the candidates
  to consider, best first), plus free-form per-candidate hint text (e.g.
  the retriever's matched-term evidence). `None` means unscoped — exactly
  today's behavior; every existing expert ignores the parameter unless it
  declares support.
- Experts declare `accepts_scope: bool` as a class attribute (default
  False). `subs-llm` and `transcript-llm` gain scope support: under a
  scope the roster in the prompt is the scoped candidates only (title +
  overview + hint text), never the full series. Unscoped, they behave as
  today, so the old flat court stays expressible.
- **Handle contract.** `ChildHandle.evaluate()` gains a keyword-only
  `scope: CandidateScope | None = None`. `_NodeHandle` still memoizes one
  task per node: the first `evaluate()` call fixes the node's scope for
  the run, and a later call with a *different* scope (including `None`
  vs a scope) returns a `status="error"` report ("node already evaluated
  under a different scope") rather than silently replaying. A
  `_ReportHandle` (replayed report) with a non-`None` scope errors the
  same way. `node_path` and row identity are unchanged: one evaluation,
  one row, one report per node per run. Scopes never cross a judge: a
  scope may be passed only to an expert node (an error report otherwise);
  scoping through interior judges is not in this spec.
- **Who may scope.** Only judges, only their own children, and only from
  an `order_sensitive` judge — eager child scheduling for a
  non-`order_sensitive` judge would run the child unscoped before
  `weigh()` could scope it. Experts never construct scopes; court
  documents never contain them (runtime data, not configuration).
- **Loader check.** A judge that scopes children declares which, as a
  class attribute `scoped_children: tuple[int, ...]` (positional indexes
  into `hears`; `()` default). `dag/loader.py`'s `_validate_node` checks
  each such position is an expert node whose plugin class has
  `accepts_scope = True`, and that the judge is `order_sensitive`;
  otherwise the court refuses to load, next to the config-model check.
  The executor also enforces at runtime (`evaluate(scope=...)` on a
  non-accepting expert yields an error report) as the backstop.
- **Caching**: the scope joins the expert fingerprint. A scoped
  evaluation is a different question than an unscoped one and than a
  differently-scoped one; the fingerprint payload gains a canonical
  serialization of the scope: the candidate list in its given order (order
  is part of the question — it is the prompt's ranking), each frozenset
  as sorted ids, hint text verbatim per candidate. Cache reuse semantics
  are otherwise unchanged.
- **Visibility.** The executor records the scope on the scoped expert's
  report as `evidence["scope"]` (see "Report-level evidence" below), so
  `verdict.ruling` shows what shortlist the expert was asked about, not
  just what it answered.
- **Claimed-key rule**: unchanged. A scoped expert's `ok` result must
  still cover the claimed key or the executor stamps the derived zero.
  The `check` judge (below) relies on this: scoping to a single non-claimed
  candidate still produces a claimed-key entry, honestly derived.

## Report-level evidence and the routing-evidence marker

Two additive `NodeReport` fields (`dag/report.py`), both defaulting so
every existing producer and consumer is unaffected:

- `evidence: dict[str, Any] = {}` — structured annotations about the node's
  own process, which `reason` (a string) and `CandidateScore.evidence`
  (per-key measurements) cannot carry today. `tier`'s docstring already
  names this gap. Non-`ok` reports keep carrying no candidates; they carry
  `evidence` instead — that is how a gated or discarded report names what
  was set aside and why. Persisted through `verdict.ruling` (the canonical
  tree); no new `plugin_results` column.
- `advisory: bool = False` — "this node's candidates are not
  identification evidence". Experts declare `advisory = True` as a class
  attribute and the executor stamps it onto their reports (experts return
  `PluginResult`, never a `NodeReport`, so the stamp is executor-owned).
  The `retriever` is the one advisory expert in this spec. Only `feed`
  reads an advisory child's candidates, as its source; every other
  shipped judge (`linear`, `logodds`, `consensus`, `calibrate`, `tier`'s
  running fusion through them, `fallback`, `gate`, `check`) treats an
  advisory child exactly as it treats an abstaining one — not an answer,
  never pooled or adopted — and records it in
  `evidence["advisory_ignored"]`, so an advisory expert placed under a
  fusion judge can never reach routing.

`dag/adapter.py`'s `applicable_count` changes from "every `ok` expert
anywhere in the tree" to "every `ok`, non-advisory expert whose every
ancestor is `ok`". A gate's undecided verdict, a `check` discard, and any
other abstain-shaped interior node therefore hide their subtree from
`auto_min_evidence`; a retriever never counts. Outlier exclusions inside
`logodds` still count, as they do today (the excluded expert did measure).
`sheet_from_ruling()`'s docstring changes in the same edit.

## New judges (control-flow family)

All are ordinary judge packages under `src/impostarr_judge_*/`, registered
via `impostarr.judges`, importing only `impostarr.plugins.*` and
`impostarr.dag`'s public exports (`NodeReport`, `CandidateScore`,
`dedupe_candidates` — exactly what the shipped judges import today;
`CLAUDE.md`'s "Plugins" paragraph, which names only `impostarr.plugins.*`
plus `impostarr.llm`, is corrected to say so in the same change).
Every judge report below keeps every child it *evaluated* in `children`,
in evaluation order. Children it never asked for are the executor's
business, and this spec closes a gap there: today the skipped sweep
persists a `skipped` row for an unheard node but never nests it into the
in-memory tree, so `verdict.ruling` — which `CLAUDE.md` names as the one
artifact that reconstructs the whole run — cannot show that a tier never
ran. Change (`dag/executor.py`, `_run_judge`): after `weigh()` returns,
the executor builds and persists the `skipped` report for each direct
child handle that was never started and appends those reports, in
document order, after the judge's own `children`. Nodes *below* a skipped
node stay rows only (a `skipped` report carries no children, by
`NodeReport`'s validator); the end-of-run sweep still covers them. This
applies to `tier`/`fallback` as much as to the judges here. The
canonical-tree invariant is thereby stated precisely, in `CLAUDE.md` and
the 2026-08-19 spec's "API shape" section in the same change:
`verdict.ruling` holds every node the executor made a decision about —
evaluated, errored, or skipped at the point a judge stopped; the shape
below a skipped node is static document structure, reconstructible from
the court document and its `skipped` rows, and carries no run-specific
information the ruling could lose. A judge that
adopts a child's answer copies `status`/`candidates`/`stats` the way
`fallback` copies its winner, never returns the child's report object as
its own.

Shared vocabulary: a report's **claimed-key confidence** is the max
confidence among its candidates whose `evidence["claimed"] is True` —
`tier`'s `_claimed_confidence` rule, reused verbatim (`JudgeContext` does
not expose the claimed key; the executor's flag is the contract). A
report's **top candidate** is its highest-confidence non-derived
`in_series` candidate (adapter key-repr tie-break); `cross_series`,
`junk`, and derived candidates are never scope material, since
`CandidateScope` holds episode-id sets only.

- **`feed`** — `order_sensitive`, not `pure`, `scoped_children = (1,)`.
  Two children: a *source* and a *consumer* (an `accepts_scope` expert).
  Evaluates the source, takes its top-k candidates (`k` in config,
  default 8) as a `CandidateScope` in confidence order with the source's
  per-candidate `evidence` rendered as hint text, scopes the consumer to
  it, and returns a judge report: `children=[source, consumer]`,
  `status`/`candidates`/`stats` copied from the consumer, `evidence:
  {shortlist: [...ids...], k}`. If the source is not `ok` or yields no
  usable candidate, `on_empty: abstain | unscoped` (default `abstain`)
  decides: `abstain` leaves the consumer unheard (the executor appends its
  `skipped` report) and returns an abstain report whose `reason`/`evidence` say
  why; `unscoped` runs the consumer as today (the full-roster prompt —
  never the default, and never used by the reference court).
- **`check`** — `order_sensitive`, not `pure`, `scoped_children = (1,)`.
  Two children: a *subject* and a *checker* (an `accepts_scope` expert).
  Evaluates the subject; if its top candidate's confidence ≥
  `min_confidence` (config, required), scopes the checker to that single
  candidate. Corroborated (the checker's confidence for that candidate ≥
  `corroborate_at`, config, default 0.8): a judge report with
  `children=[subject, checker]`, `status`/`candidates`/`stats` from the
  subject, `evidence: {checked: {candidate, checker_confidence,
  verdict: "corroborated"}}`. Every other outcome is *not corroborated*,
  with `evidence.checked.verdict` naming which: `under_threshold` (the
  subject is not `ok`, has no top candidate, or its top confidence is
  below `min_confidence`; the checker is never evaluated, so the judge
  returns `children=[subject]` and the executor appends the checker's
  `skipped` report), `refuted` (the checker scored the candidate
  below `corroborate_at`), `unscored` (the checker is `ok` but reported
  no score for that candidate — the claimed-key rule guarantees a
  claimed-key entry, not a scoped one), `checker_abstained`, and
  `checker_error`; the last four keep `children=[subject, checker]`.
  Not corroborated resolves per `on_fail: discard | pass-through`
  (default `discard`): `discard` is an abstain report with those children
  and evidence — the surrounding `tier`/`fallback` then continues;
  `pass-through` is the corroborated shape (subject's answer adopted)
  with the failed verdict recorded.
  *Amendment 1 (built):* `skip_claimed: bool = False`. When true and the
  subject's top candidate is the claimed key (its evidence carries
  `claimed: True`), the verdict is `claimed`: the subject's answer is
  adopted and the checker is never evaluated. Reason: the claim is not an
  alternate, and the court verifies it elsewhere (the `verify` gate).
  *Amendment 2 (built):* `on_unchecked: discard | pass-through` (default
  `discard`) decides the verdicts where the checker gave no opinion:
  `under_threshold`, `checker_abstained` and `checker_error`; `on_fail`
  keeps deciding `refuted` and `unscored`, where it was asked and did not
  back the candidate. Reason: a court must be able to say "nothing checked
  it means the subject stands, a checker that disagrees means it does
  not", or a deployment without a decision model would lose its LLM
  experts, and a weak alternate (which cannot become a remap anyway) would
  take the expert's reading of the claim down with it.
  Top-candidate ties break on the ascending comma-joined episode ids, the
  adapter's `in_series` key-repr order.
- **`gate`** — unary, `pure`, not `order_sensitive`. Reads the child's
  claimed-key confidence (v1 gates on the claimed key only — a top-pick
  gate has no coherent low-pass meaning and no use in this spec) and
  passes the child's report through — `children=[child]`,
  `status`/`candidates`/`stats` copied — iff that confidence is
  **decisive**: ≥ `pass_above` (required) or ≤ `pass_below` (optional;
  unset means a low answer never passes). Otherwise — including a child
  that is not `ok` or carries no claimed-flagged candidate — an abstain
  report, `children=[child]`, `reason="gated: claimed 0.42 in (0.15,
  0.85)"`, `evidence: {gated: {confidence, pass_above, pass_below}}`,
  which sequencing judges treat as not-an-answer. `pass_below` exists for
  verifiers: a refutation is evidence and must reach fusion, so the
  claimed key ends low even when the identify tier hedges; only an
  *undecided* verifier is silenced. This puts thresholds *inside* the
  DAG; core routing's thresholds are unchanged and still operator-owned.

**`logodds` additions** (config, `LogoddsConfig`), both measured against
baseline jobs 3 and 6 — one correct expert outvoted by the other's single
confidently-wrong alternate:

- `uncorroborated_alt_discount: float = 0.5` (1.0 disables). After
  per-key pooling, when ≥ 2 children are `ok`, a non-claimed key reported
  by exactly one of them is *uncorroborated*: its fused confidence is
  multiplied by the discount, annotated `evidence["uncorroborated"] =
  {reporter, discount}`. And that reporter's claimed-key entry, when it
  is a *derived dispute* — `CandidateScore.derived` (the executor's zero)
  or `evidence["derived"] is True` (the LLM experts' own
  `1 - top_confidence` stand-in, `impostarr.llm.identify.
  build_identified_candidates`), either provenance — is excluded from the
  claimed key's pool, annotated `evidence["uncorroborated_disputes_
  excluded"]` on the claimed candidate: a disputation implied only by an
  uncorroborated pick inherits that pick's credibility. A claimed-key
  confidence carrying neither derived mark was measured and always stays
  in the pool, whatever the reporter's alternates did. Worked baseline
  case: A says claimed 0.9; B says X 0.9 and claimed 0.1 (derived
  dispute). Today: claimed = logodds(0.9, 0.1) = 0.5 → quarantine. With
  the discount: claimed = 0.9, X = 0.45 → matched, X shown as the
  discounted alternate.
- No new outlier machinery. The spec's earlier `discard-outliers` judge
  is dropped: `logodds`'s existing `reject_outliers` rule is a per-key
  high/low/min-agreeing screen (not MAD-based, and not whole-report
  dropping), no measured baseline failure needs a whole-report screen,
  and the reference court keeps `reject_outliers: true` exactly as the
  shipped default court does.

Recorded as the first graduate of backlog item 3's correlation-discounting
line; a full correlation-aware judge remains that spike's deliverable.

## New experts

- **`claim-verifier`** (`src/impostarr_expert_claim_verifier/`) — a
  decision-model expert, not an LLM chat call. A decision model is
  non-generative: one `state` (the transcript) plus typed `noul` questions
  in, a probability per question out, so there is no prompt or JSON to
  drift. It asks one question per candidate episode, "is this transcript
  the dialogue of the episode this synopsis describes?", for the claim and
  its same-season neighbours in one request, and emits one claimed-key
  candidate per episode with the model's probability as confidence.
  Abstains without a configured endpoint, transcript or synopsis, and on a
  double-episode claim (the transcript covers only the first 15 minutes);
  failures are errors, never a fabricated zero. Spike (14 labelled American
  Dad S05 files, 3000 sampled characters, Clef-Flash Q4 on a CPU): the true
  episode scored 0.40 to 0.90, adjacent episodes at most 0.04. About 40 s
  per single question at 2000 characters.
  *Corrected after a wider measurement* (20 labelled files of one season
  plus 8 deliberately mislabelled ones): a high score is evidence for an
  episode, a low score is **not** evidence against it. The true episode
  scored 0.40 to 0.90 (median 0.80) on one show, but 0.24 and 0.67 on two
  files of a second show whose synopses are thin; adjacent episodes scored
  at most 0.11 (38 answers) and wrong LLM picks at most 0.34, except one
  episode with a generic synopsis at 0.75 (40 answers). The verifier
  therefore speaks only to confirm: no `pass_below` on its gate, and a
  `check` reads its score only as corroboration. Under a `CandidateScope`
  it asks about the scoped single-episode candidates that have a synopsis,
  not the claim or its neighbours (built: `accepts_scope = True`).
  *Held out* on the second show (6 files, no reference subtitles): at the
  gate's bar 3 of 6 true episodes confirm and 0 of 10 neighbours; at
  `corroborate_at` 0.35, 4 of 6 and 0 of 10 (highest 0.30). Scorecards on
  the shipped court with the model answering: 20 correctly labelled files
  without references, 18 matched and no remap proposed (the flat tier
  matched 16 and proposed 2 wrong remaps); the second show, 6 of 6 matched;
  8 mislabelled files, 8 right remap proposals with references, and
  without them 4 right, 0 wrong, 4 left for a person. On a CPU-only host a
  question took a median 160 s (63 calls, 3000 characters), one to three
  questions per file that no reference subtitle settled.
- **`retriever`** (`src/impostarr_expert_retriever/`) — pure code, no
  LLM, no network, `advisory = True`. Scores the transcript/subs text
  against every episode overview in `SeriesContext.episodes` with a
  lexical scheme (BM25-class; implementation may hand-roll — no new
  heavy dependency) and emits ranked candidates with scores normalized
  to confidences and matched-term evidence. Exists to be the `feed`
  source; its confidences are retrieval scores, not identification
  opinions — `advisory` keeps them out of `applicable_count`, and the
  reference court never routes on them directly. The two `feed` nodes in
  the reference court each name a retriever node; same fingerprint, so
  the second is a cache hit when the first has committed, and cheap pure
  code when both run concurrently. That reuse is how the executor's
  cache has always worked: `_lookup_cache` keys on `(job, plugin,
  input_fingerprint, ok)` and `input_fingerprint` folds in the node's
  *config*, never its `node_path` — two call sites asking the same
  question share the answer, while their `plugin_results` rows stay
  distinct by path. The 2026-08-19 spec's "tree path + config
  fingerprint" sentence described row identity, not cache identity, and
  is amended alongside this spec.

## Expert fixes (measured individually)

- **Quote verification** (`subs-llm`, `transcript-llm`): every
  `evidence_quotes` entry is checked as a normalized fuzzy substring of
  the input text; candidates whose quotes fail to verify are discounted
  (factor in expert config, default 0.5) and annotated
  (`unverified_quotes: [...]`) so the inspect panel shows it. The
  measured motivator: wrong picks at 0.95 whose "quotes" were the
  candidate's own synopsis text and the theme song.
- **Full evidence** (`subs-llm`, `transcript-llm`): head-truncation
  (`max_cues=80` / `max_segments=100`) is replaced by sending the full
  text the expert *receives* when it fits the configured budget, else
  uniform sampling across it (never head-only). For `subs-llm` that is
  the whole subtitle file. For `transcript-llm` it is the transcribed
  slice, which `pipeline.py` fixes at 900 s from 60 s
  (`AUDIO_OFFSET_S`/`AUDIO_DURATION_S`) — most of a 21-minute episode,
  so the cap, not the slice, is what starves the expert today. Widening
  the slice is a pipeline/asset-fingerprint change with a transcription
  cost, and is not taken here. Theme-song stoplisting is deliberately
  deferred: the theme dominates because of head-truncation; it becomes a
  change only if the harness still shows theme-driven matches afterward.
- **Spend telemetry at the expert boundary** (the part of backlog item 5
  the acceptance below needs): `PluginResult` gains an optional `stats`
  (tokens in/out, cost, provider, model — the `NodeStats` fields the
  executor already persists but no expert fills). The executor copies it
  onto the node's `NodeStats`; the LLM experts fill it from the
  response's usage block. A cache hit carries zero spend this run
  (`cached=True` says why), so a scorecard's token total is what the run
  actually spent. Spend lives on expert nodes only: judges that adopt a
  child's `stats` verbatim (`tier`, `fallback`, `feed`, `check`, `gate`)
  would otherwise be counted twice by the scorecard's tree walk, so
  `evaluate/scorecard.py`'s token/cost totals sum `kind == "expert"`
  nodes only (its `duration_s` total is unchanged by this spec). Price
  tables, budgets, and the aggregates endpoint stay in backlog item 5.
- Expert version bumps per the cache rules (changed behavior must not
  replay cached rows).

## The reference court

The default court document becomes the verify-first shape (existing court
package, new document; the old flat court remains expressible):

```yaml
name: default

court:
  - judge: tier
    config: {satisfied_when: {claimed: 0.85}}
    hears:
      - label: verify
        judge: gate
        config: {pass_above: 0.85, pass_below: 0.15}
        hears:
          - expert: claim-verifier
      - label: identify
        judge: logodds
        config: {reject_outliers: true, uncorroborated_alt_discount: 0.5}
        hears:
          - judge: feed
            config: {k: 8}
            hears:
              - expert: retriever
              - expert: subs-llm
          - judge: feed
            config: {k: 8}
            hears:
              - expert: retriever
              - expert: transcript-llm
          - expert: whisper-subs
```

Tier semantics are unchanged (`satisfied_when.claimed` is a required
`tier` field; it matches the gate's `pass_above` so a confirmed claim
satisfies the tier in one step). Three paths:

- Confirmed (verifier ≥ 0.85): the gate passes it through, `tier`'s
  running fusion over one report is that confidence, the trial ends —
  the common, correct-library case runs one small LLM call.
- Refuted (≤ 0.15): the gate passes it through too; the tier is not
  satisfied and hears `identify`, whose shortlists find what the file
  is; the final fusion pools the refutation with the identify result, so
  the claimed key ends low and the file quarantines with an alternate.
- Undecided: the gate abstains; `identify` alone decides.

Both `feed`s default to `on_empty: abstain`, so if the retriever cannot
shortlist, the LLM experts stay unheard rather than falling back to the
roster prompt; `identify` is then `whisper-subs` alone, honestly. The
`check` judge does not appear in the default court — it exists for
operator courts expressing the cheap-but-unreliable pattern — but ships
tested like every judge.

## Acceptance

Every change lands with an evaluate-harness scorecard against the S05
baseline: 14/20 matched, recorded in the operator's
`<state_dir>/runs.jsonl` under the label "baseline: default court
(logodds), post-numbering-refactor, no refsubs" (the run log is
operator-local, not committed; the matched count is pinned here). That
baseline carries no token totals — no expert reported spend before this
spec — so cost comparisons are between two post-telemetry runs: the flat
court and the reference court, same media, both with the LLM nodes
uncached.

- Expert fixes alone (flat court): fewer wrong-pick 0.9s; quote
  annotations visible in rulings.
- Reference court: ≥ baseline matched count at a fraction of the flat
  court's token cost (the verifier call replaces two roster calls per
  file); target 20/20 on the correct season.
- Mislabel set: the harness resolves the claim from Sonarr, so a
  mislabel test is media Sonarr files under the wrong episode with an
  answers file carrying the truth — a manufactured set (copies of S05
  episodes filed into other slots), since the real season is correct.
  The scorecard's PASS rule gains the mislabel branch it lacks today:
  when `expected_ids != claimed_ids`, PASS iff the outcome is not
  `matched` (the court did not wave the mislabel through); the existing
  expert-accuracy column already reports whether the top pick found the
  truth. The verify tier must refute, not confirm, on this set — the
  false-negative check the correct season cannot provide.
- Unit/behavioral tests per judge and expert as established by the
  existing judge/expert test suites; executor tests for the scope seam
  (fingerprint inclusion and ordering, loader refusal of scoping
  non-accepting experts and of scoping from a non-`order_sensitive`
  judge, runtime error on a second differing scope, claimed-key rule
  under scope, `evidence["scope"]` on the report); adapter tests for the
  ancestor rule and `advisory`.

## Non-goals

- Agentic search experts (possible future tier behind `gate`; separate
  spec if ever).
- The numbering atlas and anything depending on it.
- The remaining backlog-item-3 fusion algorithms (Dempster–Shafer, rank
  fusion, full correlation discounting) — unblocked by the harness, not
  taken here beyond the two graduates noted above.
- Reference-text enrichment (fuller per-episode plots): the verifier is
  built to accept richer references when they exist; sourcing them is its
  own decision.
- Scopes crossing judges (a scoped fusion subtree), a whole-report
  outlier screen, widening the transcribed audio slice, and spend
  budgets/price tables (backlog item 5 beyond the expert-boundary stats
  taken above).
