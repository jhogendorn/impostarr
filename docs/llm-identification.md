# What LLMs can identify, measured

Four experiments run against `gpt-4o-mini` with a real transcript excerpt
from a production job (American Dad S05E17, "Every Which Way But Lose" —
football dialogue). Recorded because the results overturn the obvious design
and explain a season's worth of wrong verdicts.

## The experiments

**1. No episode list; ask for database ids.**

```json
{"title":"The Best Christmas Story Never Told",
 "tvdb_episode_id":123456,"tmdb_episode_id":789012,"imdb_episode_id":"tt1234567",
 "season":6,"episode":3,"confidence":0.9}
```

Every id is a shaped-like-an-id placeholder. The title is wrong too (a
Christmas episode for football dialogue), at 0.9 confidence.

**Never ask a model for database identifiers.** They are arbitrary integers;
recall is nil and fabrication is confident.

**2. Episode list with titles only, opaque refs.**

Wrong episode (S05E05), but confidence dropped to 0.7/0.5/0.4 with an
unprompted "could fit multiple episodes" note. The reasoning shows it
matching *themes* ("losing", "father figure") because titles alone give it
nothing concrete to compare against.

**3. Episode list with titles + synopses, opaque refs, confidence rubric.**

Correct episode at 0.9, alternates at 0.5 and 0.3. ~1,451 prompt tokens,
about **$0.0003 per call**.

**Identification must be matching, not recall.** The synopses are the
load-bearing ingredient — not padding to be optimised away. Cost is
negligible at this granularity even for a 400-episode series.

**4. Same as 3, plus a declared season/episode and numbering convention.**

```
conf=0.85  ref → S05E17 'Every Which Way But Lose'   ← CORRECT
           model says S05E03 (aired-order)            ← MISMATCH
```

The model **selected the right episode and then emitted the wrong number for
it.** This is the root cause of the production false-mismatches: the original
prompt asked only for season/episode numbers, so a model that had identified
the content correctly still returned a wrong number, and we recorded a
confident mismatch.

## Consequences for the design

- **Opaque refs are the authoritative answer channel.** The model picks from
  a list we supply and answers with our own token; we map it back locally.
  Each roster line is `[e<maparr episode id>] <title> — <synopsis>` (the
  series' episodes in aired order, any season), so a ref *is* the maparr id and
  nothing converts it. Numbering-convention ambiguity (production vs aired
  order, the whole reason shows like American Dad are hard) becomes
  structurally impossible.
- **A declared season/episode + convention is worth requesting anyway**, as
  recorded evidence for a human. Its convention is whatever the model used,
  so it is never compared against any numbering system's number on the ref's
  maparr episode document and never moves confidence. (The original "record
  and penalise" version of this decision penalised *correct* picks throughout
  the S05 benchmark — see the 2026-08-19 re-run below and
  `docs/american-dad-s05-ground-truth.md` — and was removed when experts
  moved to maparr episode ids.)
- **Confidence needs an explicit rubric with anchors.** Without one every
  answer is 0.9. With one, experiment 2 produced honest hedging and
  experiment 3 produced calibrated ranking.
- **Structured reasoning beats prose instruction.** Asking in prose for
  verbatim quotes produced paraphrase; it needs to be a schema field
  (`evidence_quotes`) so the human reviewing a verdict can see what actually
  matched.
- **Constrain output with the API, not with pleading.** `json_schema` +
  `strict` where supported; under `json_object` the model returned refs
  wrapped in brackets (`"[e688]"`).
- **Do not scope the candidate list to the claimed season.** It leaks the
  answer's neighbourhood and makes cross-season misplacement undetectable.

## Evidence selection

Both LLM experts send everything they receive when it fits a budget
(`max_cues` = 600 subtitle cues for subs-llm, `max_segments` = 400 transcript
segments for transcript-llm; a normal episode fits). Over budget they send 4
contiguous blocks of `budget // 4` items, evenly spaced from the start to the
end, separated by a `[...]` line so the model does not read two blocks as
continuous dialogue. The earlier head-only cut (first 80 cues / 100 segments)
was measured on 20 labelled files and kept the cold open and theme song every
episode shares, which is not where the identifying content is. The evidence
reports `cue_count`/`segment_count` (sent) and `cue_total`/`segment_total`
(available).

## Quote verification

Wrong picks came back at 0.95 with "evidence quotes" that occur nowhere in the
input (the candidate's own synopsis, echoed). After the model answers, every
`evidence_quotes` entry is checked against the text actually sent (the
subtitle or transcript text, not the prompt scaffolding). Both sides are
lower-cased, stripped of punctuation and whitespace-collapsed; a quote
verifies if it is a substring, or if its best same-length window in the input
scores at least 90 on rapidfuzz `partial_ratio` (a one-word ASR variant scores
about 98, synopsis-style sentences 47 to 51). Quotes under 12 normalised
characters verify only as exact substrings.

Any candidate with a failed quote carries them as
`evidence["unverified_quotes"]`. That record is all the check does by
default. The expert option `unverified_quote_discount` can multiply the
confidence of a candidate with quotes of which fewer than half verify, and
shipped at 0.5 until it was measured: over 45 answers from two shows it halved
7 of 35 right picks and 2 of 10 wrong ones. Right picks pad real dialogue
with synopsis sentences as often as wrong picks do, and a wrong pick can
quote real dialogue, so the ratio says nothing about the pick. The default is
now 1.0 (record only): recording is valuable, penalising is net harmful, the
same lesson as the numbering cross-check below. A candidate with no quotes is
untouched.
Verification runs before the derived claimed-key candidate is built, so that
candidate's `1 - top confidence` sees the discounted value: an unsupported
assertion refutes the claim only as strongly as it is supported.

## Interpreting the American Dad trial

17 of 20 episodes landed in quarantine. Two independent defects produced
that, and neither was "the files are mislabelled":

1. `whisper-subs` reported `confidence 0.0` for the claimed episode when it
   could not *fetch* that episode's reference subtitles — presenting "I could
   not measure this" as "certainly not this episode". Jobs where the plugin
   abstained entirely came out clean at 0.90; jobs where it partially worked
   were dragged into quarantine. Fixed; see the evidence-integrity invariant
   in `CLAUDE.md`.
2. The LLM plugins' number-only answer channel corrupted correct
   identifications, as above.

The season should be re-run as a calibration benchmark once the prompt
redesign lands. A correctly-labelled season should return overwhelmingly
matched; anything still flagged is then worth a human's attention.

## Post-redesign benchmark (2026-08-19, American Dad S05 re-run)

First live run of the court engine + opaque-ref experts over the calibration
season (20 jobs, rerun after deploy; whisper-subs reused its valid cache,
both LLM experts ran fresh through the whole-series roster).

**Headline: 1/20 matched, 19/20 quarantine — worse than the old engine's
3/20, but for reasons the evidence trees make precisely legible, and the
model is right far more often than the outcomes show.**

- **Correct identifications are common but get buried.** `subs-llm`'s top
  pick equalled the claimed episode on 8/20 jobs; `transcript-llm` on 5/20.
  Three jobs (E16, E17, E19) had expert **consensus with the claim** and
  still quarantined at `s_claimed` 0.62–0.76.
- **The numbering-disagreement penalty is the dominant killer.** The 0.8×
  penalty signature (0.9→0.72, 0.8→0.64) appears throughout — including on
  *correct* picks, because on a numbering-confused show the model's declared
  numbers disagree with TVDB order *by design of the confusion*. 0.72 sits
  under the 0.8 quarantine threshold, so a penalized-but-right expert can
  never clear it alone. Measured verdict on the backlog's "record and
  penalise" decision: **recording is valuable, penalising is net harmful**
  on exactly the shows this tool targets. Recommendation: penalty → 1.0
  (record-only), revisit under calibration (backlog item 3).
- **The whole-series roster cuts both ways.** It makes cross-season
  misplacement detectable (the design goal), and it also lets ASR-noisy or
  generic evidence match confidently across 405 synopses: recurring wrong
  picks landed on S1 Pilot, S2 entries, S6 and S21 episodes. Notably two
  different files were both asserted as S05E05 "Escape From Pearl Bailey"
  (the shortest synopsis in the roster, 97 chars) by both LLM experts —
  synopsis thinness correlates with wrong-pick gravity.
- **whisper-subs contributed a formulaic mid-band** (~0.42–0.64 across ~10
  candidates per job) — honest evidence under the rubric's terms, but it
  dilutes the pool; this deployment still has no OpenSubtitles API key, so
  refsubs come only from the pre-existing cache.
- **The evidence pipeline did its job**: every one of these observations
  came straight from `verdict.ruling` trees via the API — the per-candidate
  quotes, penalties, and derived disputes are all auditable, which is what
  made this diagnosis minutes rather than days.

Next iterations (court-shaped, no engine rework): record-only numbering
cross-check; consider requiring cross-expert corroboration before an alt
key can drive quarantine (a consensus judge over the two LLM experts —
they are not independent witnesses, see backlog item 3's correlation note);
provision the OpenSubtitles key to sharpen whisper-subs.
