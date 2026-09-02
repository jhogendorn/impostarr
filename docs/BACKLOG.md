# Backlog

Agreed work, not yet started: the shape is settled, so a fresh contributor
could start any of these without needing a decision only the owner can make.
Each item records the decisions already made so they don't get re-litigated.

Speculative direction lives in `docs/ROADMAP.md`; ideas graduate from there to
here when their shape is agreed. Ordered roughly by dependency, not priority.

**Standing constraint on everything below:** users are never expected to build
infrastructure. Anything that would otherwise require compilation ships as a
prebuilt artifact from CI (notably a Vulkan-enabled `pywhispercpp` wheel for
Intel/AMD iGPU transcription). "Ready out of the box, no assembly."

## 1. LLM prompt + schema redesign

**Done** (feat/expert-rebuild): every decision below shipped in
`impostarr.llm` (`identify.py`) and the rebuilt `subs-llm`/`transcript-llm`
experts, and was verified live (`docs/integrations.md` § LLM providers —
OpenAI and Anthropic-compat both accept strict `json_schema`; the engine
identified a real quarantined-season episode correctly at 0.90). The
decisions' rationale lives in `docs/llm-identification.md`; the remaining
validation step is the American Dad S05 benchmark re-run (item 10.2).

## 2. Plugin instances, provider groups, tiered execution

**Superseded by `docs/specs/2026-08-19-court-design.md`.** Named instances
became call-site config in court documents; consensus/tiered-execution/
early-exit/`skipped` became the `consensus` and `tier` judges and the
executor contract. Only per-group `failover` (shipped) predates the court.

## 3. Evidence-fusion research spike

**Deliverable form updated by `docs/specs/2026-08-19-court-design.md`:**
surveyed strategies ship as ordinary judge packages, backtested by replaying
stored node reports through verified-pure judges.

Should confident plugins carry more weight? Survey and backtest: linear vs
logarithmic opinion pools, per-plugin calibration (Platt/isotonic) from
accumulated verdict history + human gold labels, Dempster–Shafer (models
abstention natively, matching our contract), IR rank fusion, and correlation
discounting for same-family plugins (the two LLM plugins are not independent
witnesses; nor are two refsub-based ones).

Deliverable: a chosen formula, calibration data requirements, migration path
from the current pooling, and a **backtest harness over stored verdicts**.
Run this only once there is post-fix verdict volume — backtesting against
verdicts produced by the old broken engine is worthless.

The backtest-harness deliverable shipped as the evaluate harness
(`docs/specs/2026-09-03-evaluate-harness.md`), with backtesting realized
as cache-cheap live reruns of the real engine against labeled media rather
than replaying stored node reports.

Concrete evidence to test against: job 14 (American Dad S05E07) scored
`s_claimed` 0.600 under linear pooling with two plugins at 0.90 and one
outlier at 0.00 — the case that motivated the current heuristics.

## 4. Language matrix

- Per-file **language profile** (ffprobe stream tags + whisper detection, all
  tracks recorded in evidence).
- Per-instance **preferred-track policy** (anime commonly wants `ja+en` over
  `ja`); **unwanted-track exclusion** (audio description, commentary, via
  disposition/title); alt-track fallback when all plugins return low
  confidence.
- Capture Sonarr's `originalLanguage` per series.
- New verdict dimension: **correct episode, wrong language** — a flagged
  annotation, not a plain match.
- **Dupe taxonomy** with audio-language sets: true dupe (same languages),
  language variant (legitimate, not remediable), misplacement (same content
  under a different series). Requires language sets on phash corpus rows.
- Dubtitle caveat: subtitles for a dub are usually translated from the
  original script, not transcribed from the dub audio, so same-language
  comparisons on dubs score structurally lower. Record the audio-language /
  refsub-language pairing in evidence so a depressed score is explainable.
- Demo harness gains a language scenario matrix (dubbed, dual-audio,
  non-English embedded subs).

## 5. Telemetry: LLM spend + plugin timing

- Meter spend ourselves: token usage per call × a configurable per-model
  price table, cumulative per provider in `/status` and the header, optional
  budget. **No provider exposes remaining credit via API** — self-metering is
  the baseline; optional reconciliation against provider usage APIs (OpenAI
  organization Usage API, Anthropic Usage & Cost API) needs admin-scoped keys
  that are separate credentials from inference keys and never required.
- `plugin_results` rows gain cost fields (tokens in/out, cost, provider,
  model) and timing (`duration_s`) plus a run-context snapshot (cpu count,
  memory, gpu presence, pool size, transcriber backend + compute type).
  Extraction stages get the same. Reruns already append superseding rows, so
  cost/time per show or per period becomes a query.
- Aggregates endpoint (per provider, per series, per day).
- **Re-home execution budgets.** The pre-court `PluginConfig.daily_budget`
  (per-plugin daily execution cap) was dropped in the court migration —
  verified unused in the live config at the time. Its replacement belongs
  here: operator-level budgets (count- and/or cost-based) configured in
  `impostarr.yml` — never in shareable court documents — and enforced at
  the executor's expert boundary (synthesized `abstain` when exhausted,
  matching the old semantics).
- Feeds ETA estimation for the Active strip, and eventually the shared-DB
  "estimation quantum" in `docs/ROADMAP.md`.

## 6. Auto-action grace delay

Config `auto_grace_delay`: when auto remediation would fire, the job instead
enters quarantine with the proposal and an `apply_at` timestamp; the worker
applies it when the delay elapses unless a human intervenes.

- `apply_at` is already plumbed through the API and the inspect panel renders
  a countdown slot when present (currently always null).
- The **Now** button is always present on the countdown — forcing the
  currently-scheduled action immediately is always allowed.
- Clicking any action button while a countdown is pending **replaces** the
  scheduled action: the countdown re-arms and the Proposed Action section
  updates live (label, icon, tint).
- `Dismiss` cancels the pending auto-apply entirely.
- `approval_required: true` disables auto and the countdown wholesale.

## 7. Transcription quality, cross-matching, refsub sourcing

- **Whisper prompt priming**: pass an `initial_prompt` corpus of show terms
  (character names, locations, jargon) — a large accuracy win on jargon-heavy
  shows. Cheap sources: series/episode overviews (already fetched). Richer:
  TMDB cast, wiki synthesis. Cache per series.
- **Text-panel cross-matching**: clicking a line in one panel fuzzy-matches
  (Levenshtein/LCS/token-set) into the other two and highlights + scrolls to
  the matches. Investigate efficiency: precomputed alignment at extraction
  time vs on-click search; DTW-style sequence alignment; timestamp-anchored
  windowing (now viable since transcripts carry absolute times).
- **Refsub cache independence**: cache keyed only by (external id, season,
  episode, language), independent of job/DB rows, so deleting job data never
  re-spends quota. Add **negative-result caching** (searched, found nothing)
  with a TTL.
- **More subtitle providers.** The Bazarr-as-meta-provider investigation is
  **resolved: not viable** (no content-return endpoint; episodes without
  files don't exist to it — see `docs/integrations.md` § Bazarr). So:
  integrate tvsubtitles.net, addic7ed.com, subdl.com alongside
  OpenSubtitles, and build the one Bazarr read that is worth having —
  **sidecar inventory** via `GET /api/episodes` (existing on-disk `.srt`
  paths per episode; zero API cost). Independence caveat on sidecars stands:
  a sidecar was fetched for *that file* based on its claimed identity, so it
  is weak evidence for confirming the same episode and strong evidence only
  for cross-episode comparison.

## 8. UI: icon actions and bulk column design

**Partially shipped** (merge af405bc): ActionBar icons, icon-only row
actions and bulk bar for Reidentify / Mark Correct / Trash and Regrab /
Ignore Mismatch, with the aria-label/tooltip/focus-ring triad; lucide-react
installed ("zzz" rendered as the `Moon` glyph — lucide has no literal zzz).
**Remaining:** Dismiss and Apply Remap in table rows/bulk bar — blocked on
widening the queue-list payload (`JobSummary` lacks `proposed_action`,
`candidates`, `episode_labels`; they're JobDetail-only), i.e. the Content
Identity column decision below. The countdown/Now column still needs item 6.

One icon per action, used both as icon-only buttons in the queue table and
alongside text labels in the inspect panel's action bar, colour-matched:

| Action | Icon | Tone |
| --- | --- | --- |
| Reidentify | circular arrow | slate |
| Mark Correct | tick | green |
| Trash and Regrab | trash can | red |
| Dismiss | X | slate |
| Ignore Mismatch | zzz / sleep | slate |
| Apply Remap | double caret right | indigo |
| Now (force auto-apply) | lightning bolt | indigo |

- Apply Remap in the table needs room for a small searchbar plus the caret;
  if the searchbar gets its own "Content Identity" column, the apply button
  stays with it.
- The auto-apply countdown + Now button get their own column (needs item 6).
- Bulk bar: same icons; **apply stands alone** and applies each selected
  row's *own* top match across the selection, not one shared target.
- Icon-only buttons require `aria-label`, a visible tooltip on hover/focus,
  and a focus ring. Non-negotiable — icon-only controls are exactly where
  discoverability regressions hide.
- No icon library is installed yet (lucide-react or heroicons).

## 9. Deployment follow-ups (29c.sh)

Tracked in the infrastructure repo, recorded here for context:

- Config-checksum pod annotation so config/Secret changes roll the deployment
  (env from a Secret does not live-reload; a manual `rollout restart` was
  needed).
- Revisit `pool_size` (currently 1) and the 6Gi memory limit once the shared
  whisper-model lock and transcription semaphore are proven under load.
- OpenSubtitles VIP decision — the free tier's 20 downloads/day is roughly one
  season per day of reference-subtitle throughput.
- CI-built wheels (including a Vulkan-enabled `pywhispercpp`) per the
  "prebuilt everything" stance in `docs/ROADMAP.md`.

## 10. Live-trial probe sequence

One show at a time, each chosen to stress a specific failure class:

1. **No Heroics** (done) — clean baseline, 6/6 matched.
2. **American Dad S05** (done) — numbering disagreement; surfaced the
   whisper-subs false-zero bug and the LLM number-channel corruption.
   **Re-run this season as the calibration benchmark** after the LLM prompt
   redesign lands; a correctly-labelled season should come back
   overwhelmingly matched, and anything still flagged is a real finding.
3. **Mushoku Tensei** — dupes, misnumbered episodes, Japanese audio. Needs
   the `sonarr-anime` instance added to the kit and language-aware refsubs
   (item 4).
4. **Dubbed foreign** (e.g. Squid Game) — exercises language handling in the
   other direction.
5. Gradual `watch_dirs` widening, gated on throttles and the OpenSubtitles
   quota decision. Expect permission-skip counts in backfill responses to act
   as a drift detector.

## 11. Docker image follow-ups

The image pass of 2026-09-02/03 is documented in `docs/docker-image.md`;
these are the two loose ends whose shape is settled. Anything that would
reopen a decision there (a different ffmpeg, a shell-less base, OCR
tooling) lives in `docs/ROADMAP.md` instead.

- **Lock base image versions in CI.** `docker/Dockerfile` takes
  `PYTHON_VERSION`, `DEBIAN_VERSION`, `NODE_VERSION`, `UV_VERSION` as
  build-args, floating on the stable series by default. CI
  (`.github/workflows/build.yml`) should pass locked values (e.g.
  `PYTHON_VERSION=3.12.11`, `NODE_VERSION=24.7.0`, `UV_VERSION=0.8.4`;
  verified to reach every stage) to both build steps, and something should
  bump them deliberately. Digest pins would need whole-image-ref args
  instead; not chosen.
- **`/api/v1/healthz` reports the external tools.** `ffmpeg -version` and
  `ffprobe -version` once at `create_app()`, result cached and included in
  the healthz payload, non-2xx when either is missing. Today healthz is a
  static `{"status": "ok"}` and a missing tool surfaces on the first job.
  The image-level closure test already exists; this is the running app's
  own readiness signal, and the reason the ffmpeg self-test did not go into
  the container HEALTHCHECK (image properties are fixed at build; a
  healthcheck repeats every 30 s).
