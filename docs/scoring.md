# Scoring: fusion strategies and outlier rejection

> Fusion now lives in the judge packages (`impostarr_judge_linear`,
> `impostarr_judge_logodds`) rather than in `impostarr/scoring.py` — see
> `docs/specs/2026-08-19-court-design.md` for the court/judge architecture.
> This document is the **`logodds` judge's design rationale**: the problem
> it solves, why log-odds pooling plus outlier rejection fixes it, and the
> worked example (job 14) both were and still are measured against. Where
> the prose below says "plugin," read "expert" (a court's leaf node); where
> it says `ScoringConfig`/`settings.scoring`, read the `logodds` judge's own
> `config:` block in the installed court document (`docs/specs/
> 2026-08-19-court-design.md`'s "Court document grammar" section) — the
> Python-level defaults are unchanged, just relocated.
>
> **Migration caveat: per-child `weight` under `logodds` never existed.**
> Today's (pre-court) `scoring.aggregate()` accepted a per-plugin `weight`
> for *both* fusion strategies, but in practice only `linear`'s weighting
> was ever exercised in production or tests — every job that actually ran
> through the default `logodds` engine did so with every plugin at
> `weight=1.0`. The `logodds` judge deliberately has no `weights` config at
> all (every `ok` child contributes at weight 1.0); `linear` is the
> *weighted* judge (`config: {weights: {...}}`) — so nobody migrating a
> `logodds`-based deployment loses weighting they were silently relying on,
> and anyone who genuinely needs per-child weighting under log-odds pooling
> should say so as a feature request against `impostarr_judge_logodds`,
> not assume today's dead knob carries forward.

The rest of this document is kept as originally written, describing the
pre-court `scoring.aggregate()` engine (`ScoreSheet.s_claimed`/`s_alt`
pooled from per-plugin confidences, then routed by `scoring.route()`
against `Thresholds`) — the note above explains how each piece maps onto
the `logodds` judge today.

## The problem: linear pooling and confident agreement

The original (and still available) pooling is a weighted arithmetic mean:
`sum(weight * confidence) / sum(weight)`. It treats every plugin's opinion
as equally informative regardless of how decisive it is. That's fine when
plugins mostly agree, but it lets one hedging or wrong plugin drag down two
independently confident ones — because a mean has no concept of
"decisiveness."

Production case (job 14, American Dad S05E07): two independent plugins
(`subs-llm`, `transcript-llm`) each reported 0.90 confidence on the claimed
episode. A third (`whisper-subs`) reported 0.00 on it — not because the
episode was wrong, but because it had matched against a reference subtitle
for a *different* episode (a numbering disagreement, confirmed in this
show's data). Linear pooling: `(0.90 + 0.90 + 0.00) / 3 = 0.600` — squarely
in the quarantine mid-band, discarding two confident agreements because of
one mis-sourced input.

## Evidence integrity: plugins report only what they measured

Fusion and outlier rejection (below) make aggregate scoring more robust to
a bad input outvoting good ones, but they are mitigations, not a substitute
for plugins reporting honestly in the first place. The rule: **an
identifier plugin must never turn "I could not measure this" into a
numeric confidence.** A confidence of `0.0` means "I compared this and
found no similarity" — it must not also mean "I didn't compare this at
all." Those are different facts and collapsing them into the same number
is indistinguishable to the scorer, which will treat a fabricated 0.0 as
real disconfirming evidence.

Concretely: `whisper-subs` used to emit a `confidence=0.0` candidate for
the claimed episode whenever its reference-subtitle fetch failed, even if
it had successfully compared several *other* episodes in the window. This
is exactly the job 14 case above — the plugin never actually compared the
claimed episode's content to anything, so the resulting `0.00` was not
"a mismatch," it was an unmeasured claim reported as a certain one. It has
since been fixed to return `status="abstain"` (reason: "no reference
subtitles for the claimed episode") whenever the claimed episode's own
reference subtitle is unavailable, instead of emitting any candidates —
because without a claimed-episode comparison, its other candidates'
scores are unanchored (not interpretable as better-or-worse than the
claim), making the whole result unusable for routing.

This does not apply when a comparison genuinely happened and scored low
(e.g. empty/garbage reference content, or several episodes clustering in
a narrow band because the show's dialogue is formulaic) — that is real
evidence and is reported as measured, not suppressed. The distinction is
never "was the confidence low," it's "did a comparison happen at all."

The same reasoning applies to the LLM-based plugins' derived claimed
candidate (`subs-llm`, `transcript-llm`: `confidence = max(0, 1 -
llm_confidence)`) — but that candidate is a real inference (the LLM
asserted a *different* episode, which implicitly disputes the claim), and
it is only built after a successful LLM response; provider failure or
abstention short-circuits before it's ever constructed.

## `fusion: "logodds"` (default)

Instead of averaging confidences directly, each confidence is converted to
log-odds (`logit(p) = ln(p / (1-p))`), the log-odds are combined via a
weighted mean, and the result is mapped back through the logistic function
(`sigmoid`). Log-odds space is where Bayesian-style evidence combination
naturally lives: `logit(0.9) ≈ 2.20` and `logit(0.99) ≈ 4.60` — the last
9% carries almost twice the "evidence weight" of the first 90%, because
`logit` is unbounded and steep near 0 and 1. A near-0.5 (hedging) report
contributes almost nothing (`logit(0.5) = 0`); confident reports dominate.

Confidences are clamped to `[eps, 1-eps]` before the transform (`eps`,
default `0.02`) since `logit(0)`/`logit(1)` are `-inf`/`+inf`.

Job 14 under logodds *alone* (no outlier rejection): `logit(0.9) = 2.197`
(×2) and `logit(0.02) = -3.892` (whisper-subs' 0.00 clamped to eps) →
mean log-odds `≈ 0.167` → `sigmoid(0.167) ≈ 0.542`. Better than 0.600's
naive read might suggest relative to how decisive the two 0.9s are, but
still short of the 0.8 quarantine threshold — a single dissenting report,
even down-weighted by log-odds geometry, still has real pull when it's
one-in-three votes. Fusion strategy alone isn't enough; see below.

`fusion: "linear"` is kept, byte-for-byte, as the original weighted mean —
for back-compat and as the strategy to diff against when comparing
behavior.

## Outlier rejection

Independently of the fusion strategy, `outlier_rejection` (default `true`)
detects a specific pattern per candidate: if at least `outlier_min_agreeing`
(default `2`) plugins report that candidate at `>= outlier_high` (default
`0.8`) **and every other reporting plugin** is at `<= outlier_low` (default
`0.2`), the low reporters are excluded from that candidate's pool entirely
(not down-weighted — removed), and the exclusion is recorded on the
`ScoreSheet` as `outliers_excluded`: a list of
`{"plugin": ..., "confidence": ..., "candidate": ...}` records, so the
evidence view can show *why* a low report didn't move the score.

Rationale: a plugin scoring ~0 on a candidate that two *independent*
plugins call a ~90%+ match is far more likely to be looking at the wrong
input entirely (e.g. it matched against a reference subtitle that is
actually for a different episode) than to be correctly catching a mismatch
the other two both missed. This is exactly the American Dad numbering-
disagreement failure mode: `whisper-subs`' reference subtitle was
mis-sourced, not the file.

The rule is evaluated per candidate key, not globally — a plugin can be
treated as an outlier on the claimed key while its report on some other
candidate (if any) is left untouched, since the "≥2 agree, rest are near
zero" pattern is specific to that one candidate's evidence.

Job 14 with logodds + outlier rejection (the default `ScoringConfig()`):
`whisper-subs`' 0.00 is excluded from the claimed key's pool. Only the two
0.90 reports remain → `s_claimed ≈ 0.9` → **matched**, clearing the 0.8
quarantine threshold.

| Mode                          | s_claimed | Outcome            |
|--------------------------------|-----------|---------------------|
| linear (original baseline)     | 0.600     | quarantine (mid-band) |
| logodds alone                  | ≈0.542    | quarantine (mid-band) |
| logodds + outlier rejection    | ≈0.900    | **matched**            |

## Uncorroborated alternates

`uncorroborated_alt_discount` (default `0.5`, `1.0` disables;
`docs/specs/2026-09-03-court-vocabulary-design.md`). With at least two
`ok` children, a non-claimed key reported by exactly one of them is
*uncorroborated*: its fused confidence is multiplied by the discount
(`evidence["uncorroborated"] = {reporter, discount}`), and that reporter's
derived claimed-key dispute (the executor's derived zero, or an LLM
expert's `1 - top_confidence`) leaves the claimed key's pool when its top
pick is the uncorroborated key (`evidence["uncorroborated_disputes_
excluded"]`), unless the disputes are all the claimed key has.

One exception, `corroborate_at` (default `0.8`): a lone reporter that
measured the claimed key itself (no derived mark) and scored the
alternate at or above `corroborate_at` is a measured match, not an
opinion, and is not discounted; nor is it diluted when another expert
names the same key more weakly (an LLM's 0.35 third pick would otherwise
pool a 0.892 measurement down to 0.678; `evidence["measured_match"]`).
Measured on American Dad S05 whisper-subs
scores: true episode 0.86-0.94, every other compared episode <= 0.643.
So a whisper-subs match at 0.904 outranks one LLM's self-reported 0.95
(discounted to 0.475, below `thresholds.alt`), and an LLM pick only
becomes a credible remap when a second expert names the same episode.

A measured match also outranks alternates nobody measured, however many
experts share them: a file is one episode, so once one alternate is
measured at `corroborate_at`, every other non-claimed key without a
measured match of its own is discounted (`evidence["outranked"] = {by,
discount}`) and the disputes resting on it leave the claimed key's pool.
Measured on the mislabel set once the LLM experts were sent the whole
episode: both then agreed on the same wrong cross-season episode (0.95
and 0.85, real quotes) against whisper-subs' 0.904 for the true one, and
their agreement alone made the wrong episode the proposed remap.

`route()` then counts only the experts whose own top pick is the
alternate (`ScoreSheet.alt_support`: distinct experts by plugin name, heard
through `ok` nodes only, so an LLM answer a `check` discarded backs
nothing) against `auto_min_evidence` before
auto-applying a remap, and proposes (never applies) a credible remap in the
`[auto, quarantine)` review band.

## Configuration

```yaml
scoring:
  fusion: logodds        # "linear" | "logodds"
  eps: 0.02               # confidence clamp for the logit transform (logodds only)
  outlier_rejection: true
  outlier_high: 0.8        # >= this, per agreeing plugin, to count toward outlier_min_agreeing
  outlier_low: 0.2         # <= this, for every non-agreeing plugin, to be excluded
  outlier_min_agreeing: 2  # how many plugins must agree at outlier_high to trigger rejection
```

All fields are optional; the defaults above (logodds + outlier rejection on)
are also `ScoringConfig()`'s own Python-level defaults.

## Calibration caveat

Both of these are heuristics layered on top of confidences that are
themselves **uncalibrated** — the LLM-based plugins (`subs-llm`,
`transcript-llm`) report a "confidence" that has no guarantee of matching
observed accuracy (a model saying "90% confident" is not necessarily right
90% of the time). Log-odds pooling and outlier rejection make the
aggregate more robust to *known* failure shapes (one bad input outvoting
two good ones) but do not fix the underlying calibration problem. Proper
calibration (e.g. reliability curves against verified outcomes, temperature
scaling, or isotonic regression per plugin) is tracked as future work — the
evidence-fusion spike in `docs/BACKLOG.md` and the `calibrate` judge in
`docs/specs/2026-08-19-court-design.md` — and should eventually replace
`eps`/`outlier_*` as
hand-picked constants with values derived from measured plugin behavior.
