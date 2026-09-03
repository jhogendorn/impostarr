# Court vocabulary: control-flow judges, the candidate-scope seam, and a verify-first default court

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
cheap answer, halt if it verifies, discard it if it's an outlier and
continue" — control flow as court documents is the architecture's promise
and the vocabulary is what's thin. This spec adds the control-flow family,
the one executor seam they need, two new experts, and the expert-level
evidence fixes, so that the verify-first court is expressible as data.

Settled in discussion and binding here: the full-roster prompt is dead
(never send hundreds of summaries to a model); no dynamic tool-wiring
(retrieval and checking happen as experts/judges, not agent loops); the
numbering atlas is out of scope entirely.

## The candidate-scope seam (executor contract change)

One new mechanism carries everything: a judge may scope an expert child's
invocation to an explicit candidate set.

- `IdentifierPlugin.identify(claimed, assets, ctx)` gains a keyword-only
  `scope: CandidateScope | None = None`. `CandidateScope` is a small
  frozen model: an ordered list of episode-id frozensets (the candidates
  to consider), plus free-form per-candidate hint text (e.g. the
  retriever's matched-term evidence). `None` means unscoped — exactly
  today's behavior; every existing expert ignores the parameter unless it
  declares support.
- Experts declare `accepts_scope: bool` as a class attribute (default
  False). The executor refuses a court document that scopes a
  non-accepting expert (loader-time registry validation, same place
  config models are checked).
- Only judges can set a scope, only for their own children, via their
  `JudgeContext` — a new `evaluate_child(handle, scope=...)` affordance.
  Experts never construct scopes; court documents never contain them
  (they are runtime data, not configuration).
- **Caching**: the scope joins the expert fingerprint. A scoped
  evaluation is a different question than an unscoped one and than a
  differently-scoped one; the fingerprint payload gains a canonical
  serialization of the scope (sorted ids, hint text hashed). Cache reuse
  semantics are otherwise unchanged.
- **Claimed-key rule**: unchanged. A scoped expert's `ok` result must
  still cover the claimed key or the executor stamps the derived zero.
  The `check` judge (below) relies on this: scoping to a single non-claimed
  candidate still produces a claimed-key entry, honestly derived.

## New judges (control-flow family)

All are ordinary judge packages under `src/impostarr_judge_*/`, registered
via `impostarr.judges`, importing only `impostarr.plugins.*`. Each is
`order_sensitive` except `discard-outliers`.

- **`feed`** — two children: a *source* and a *consumer* (an
  `accepts_scope` expert). Evaluates the source, takes its top-k
  candidates (`k` in config, default 8; ordering by confidence with the
  adapter's key-repr tie-break), scopes the consumer to them, and returns
  the consumer's report with the source's report attached as a child (so
  the ruling tree shows what the shortlist was). If the source abstains
  or errors, `feed` falls through to evaluating the consumer unscoped
  (config `on_empty: unscoped | abstain`, default `unscoped`).
- **`check`** — two children: a *subject* and a *checker* (an
  `accepts_scope` expert). Evaluates the subject; if its top candidate's
  confidence ≥ `min_confidence` (config, required), scopes the checker to
  that single candidate. If the checker corroborates (its confidence for
  that candidate ≥ `corroborate_at`, config, default 0.8), returns the
  subject's report annotated as checked. If the checker refutes or the
  subject was under threshold, returns per `on_fail: discard | pass-through`
  (default `discard`: an abstain-shaped report whose evidence names what
  was discarded and why — the surrounding `tier`/`fallback` then
  continues).
- **`gate`** — unary. Passes the child's report through iff its
  claimed-key (or top-candidate, config `on: claimed | top`) confidence
  ≥ `min` (required). Below the gate: an abstain-shaped report ("gated:
  confidence 0.42 < 0.9"), which sequencing judges treat as
  not-an-answer. This puts thresholds *inside* the DAG; core routing's
  thresholds are unchanged and still operator-owned.
- **`discard-outliers`** — n-ary, pure. Screens children before fusion:
  drops reports whose claimed-key confidence is an outlier against the
  sibling distribution (same MAD-style screen the `logodds` judge's
  `reject_outliers` flag applies today, promoted to a composable node),
  then delegates fusion of the survivors to `fuse_with` (a judge name,
  like `tier` does). The `logodds` flag stays for back-compat but its
  docstring points here. Discards are recorded as evidence annotations,
  as the logodds judge does now.

Single-witness alternates (baseline jobs 3 and 6): handled as `logodds`
config in this change — an alternate carried by exactly one expert is
discounted by `uncorroborated_alt_discount` (default 0.5; 1.0 disables)
unless another non-abstaining expert also scores that key. Recorded as
the first graduate of backlog item 3's correlation-discounting line; a
full correlation-aware judge remains that spike's deliverable.

## New experts

- **`claim-verifier`** (`src/impostarr_expert_claim_verifier/`) — LLM,
  single-shot, any OpenAI-compatible endpoint (this is the expert class
  where the local-model floor genuinely holds: the task is "does this
  transcript match this one episode"). Input: the transcript/subs
  evidence and the claimed episode's reference text (title + overview
  today; richer reference text per episode is a data question outside
  this spec). Output: one claimed-key candidate whose confidence encodes
  confirm/refute (yes ≈ 0.9+, no ≈ 0.1−, with verbatim quotes as
  evidence); `unsure` maps to mid confidence, honestly. No roster, no
  alternates, no declared numbers. Abstains when the reference or
  evidence is missing (evidence-integrity invariant applies: never a
  fabricated zero).
- **`retriever`** (`src/impostarr_expert_retriever/`) — pure code, no
  LLM, no network. Scores the transcript/subs text against every stored
  episode overview with a lexical scheme (BM25-class; implementation may
  hand-roll — no new heavy dependency) and emits ranked candidates with
  scores normalized to confidences and matched-term evidence. Exists to
  be the `feed` source; its confidences are retrieval scores, not
  identification opinions, and the reference court never routes on them
  directly.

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
  text when it fits the configured budget, else uniform sampling across
  the runtime (never head-only). Theme-song stoplisting is deliberately
  deferred: the theme dominates because of head-truncation; it becomes a
  change only if the harness still shows theme-driven matches afterward.
- Expert version bumps per the cache rules (changed behavior must not
  replay cached rows).

## The reference court

The default court document becomes the verify-first shape (existing court
package, new document; the old flat court remains expressible):

```yaml
court:
  - judge: tier
    hears:
      - label: verify
        judge: gate
        config: {min: 0.85, on: claimed}
        hears:
          - expert: claim-verifier
      - label: identify
        judge: discard-outliers
        config: {fuse_with: logodds}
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

Tier semantics are unchanged: a confident `verify` answer ends the trial
(the common, correct-library case runs one small LLM call); otherwise
the identify tier runs with shortlists instead of the roster. The
`check` judge does not appear in the default court — it exists for
operator courts expressing the cheap-but-unreliable pattern — but ships
tested like every judge.

## Acceptance

Every change lands with an evaluate-harness scorecard against the S05
baseline (14/20, run log `runs.jsonl` label "baseline: default court
(logodds), post-numbering-refactor, no refsubs"):

- Expert fixes alone (flat court): fewer wrong-pick 0.9s; quote
  annotations visible in rulings.
- Reference court: ≥ baseline matched count at a fraction of baseline
  token cost (the verifier call replaces two roster calls per file);
  target 20/20 on the correct season.
- Impostor answers file (mismatched expectations over the same media):
  the verify tier must refute mislabels, not wave them through — the
  false-negative check the correct season cannot provide.
- Unit/behavioral tests per judge and expert as established by the
  existing judge/expert test suites; executor tests for the scope seam
  (fingerprint inclusion, loader refusal of scoping non-accepting
  experts, claimed-key rule under scope).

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
