# Impostarr

Post-import content verification for Sonarr: proves files on disk are the
episodes they claim to be, via pluggable identifier plugins and confidence
scoring.

## Architecture

Impostarr is a single Python (FastAPI) service, serving its API/UI and
running an internal worker pool that verifies newly-imported (and, on
backfill, existing) episode files against one or more Sonarr instances.
Verification runs through pluggable identifier plugins (e.g. whisper
transcript-vs-reference-subtitle matching), whose results are combined into
a weighted confidence score that routes each file to matched / quarantine /
inconclusive / auto-remediate (remap or replace via Sonarr's API).

## Quickstart (docker compose)

```sh
cd docker
cp compose.example.env compose.env   # fill in MEDIA_PATH, PUID/PGID, etc.
mkdir -p config assets models
cp ../examples/impostarr.yml config/impostarr.yml   # edit: sonarr instances, plugin keys, ...
docker compose --env-file compose.env up -d
```

The UI/API is then at `http://localhost:8484`. Health check:
`curl http://localhost:8484/api/v1/healthz`.

### Container user (PUID/PGID)

Impostarr follows the same PUID/PGID convention as Sonarr, Radarr, and the
rest of the *arr ecosystem. The image starts as root and immediately drops
privileges (`docker/entrypoint.sh`, via `setpriv`) to a built-in `impostarr`
user, uid/gid 1000 by default — the app itself never runs as root. Set
`PUID`/`PGID` in `compose.env` to your host user's uid/gid (`id -u`/`id
-g`) and the container remaps `impostarr` to match before dropping
privileges, so it can write to `./config`, `./assets`, `./models` however
they're owned on the host, no `chown` needed.

Fallback: if you'd rather not set PUID/PGID, `chown` the volumes to match
the container's built-in default instead: `sudo chown -R 1000:1000 config
assets models`.

## Configuration

Single YAML file, bind-mounted at `/config/impostarr.yml` (path overridable
via `IMPOSTARR_CONFIG`). Every key is optional and documented in the
annotated reference: [examples/impostarr.yml](examples/impostarr.yml). Any
value can also be set via env var (`IMPOSTARR__SECTION__KEY`, or JSON for
list/object-valued keys) — env always wins over the file.

**Breaking change:** the old `plugins:` (external sources + per-plugin
`enabled`/`weight`/`options`) and `scoring:` (fusion/outlier-rejection
tuning) sections are gone, replaced by three sections that match the
[court engine](#plugins): `court: <name>` selects the installed court
(`default` ships in the image: a claim-first `tier` court that hears
whisper-subs, then the claim-verifier behind a `gate`, then subs-llm and
transcript-llm each behind a `check`, stopping as soon as the claimed
episode's fused confidence reaches the 0.8 routing bar — see
[Judges](#judges)); `extensions.sources` is the boot-time pip-install list for
external expert/judge/court packages (renamed from `plugins.sources`,
same venv-overlay mechanism); `experts.<name>` replaces
`plugins.identifiers.<name>.options` for operator-local per-expert config
(endpoints, credentials, model choices) — there is no more per-expert
`enabled`/`weight`/`daily_budget`: which experts run, and how their
opinions are weighted, is now entirely a property of the installed court
document. See [examples/impostarr.yml](examples/impostarr.yml) for the
full annotated shape.

## maparr

Impostarr delegates episode numbering (tvdb/tvmaze/scene/addic7ed/sonarr/...)
to maparr, an external service — there is no fallback mode. `maparr.url` is
required: Impostarr refuses to start with it unset. The worker pool waits
until maparr's health endpoint has answered healthy once, re-polling with a
capped backoff (5s doubling to 60s) while the API keeps serving;
`GET /api/v1/status` exposes the latest poll
(`maparr: {reachable, checked_at, error}`). A job that finds maparr unreachable mid-run
(transport error, timeout, 5xx) goes back to `pending` and its worker
pauses before the next claim; a 4xx, a malformed answer or a Sonarr id
maparr doesn't know fails the job to `error`.

| Option | Default | Meaning |
|---|---|---|
| `url` | `""` (required) | Base URL of the maparr service, e.g. `http://maparr:8585`. |
| `api_key` | `""` | Sent as `X-Api-Key` on every maparr request except health. |
| `cache_ttl_s` | `600` | How long a successful document lookup is memoised in-process before re-fetching. |
| `timeout_s` | `5.0` | Per-request HTTP timeout. |

## Dry run

`dry_run: true` (top-level in `impostarr.yml`) is strongly recommended for
first runs against a real library: no files are touched, no Sonarr state
is changed. Every action that would otherwise mutate something is instead
logged as `DRY-RUN: would ...` — visible live via `GET /api/v1/logs`
(lines highlighted amber) and, for remediation, in the job's
`remediation_log` audit trail.

Scoping: only Sonarr API mutations (delete, search, manual import,
blocklist) and media-library filesystem operations (the hardlink/copy into
staging) are suppressed. Impostarr's own database and asset extraction
(transcripts, framegrabs, phash corpus) still run — those are impostarr's
own artifacts, not the library. Jobs still walk their full step sequence
and transition to `remediated` normally, so the queue flow is observable
end-to-end; the audit trail marks what would have happened instead of
actually happening. When active, the UI shows an amber "DRY RUN" badge in
the header.

## Throttling

Worker-pool scheduling controls, under `throttle:` in `impostarr.yml`:

| Option | Default | Meaning |
|---|---|---|
| `active_hours` | unset (always active) | An `"HH-HH"` hour range (0-23, UTC, both bounds inclusive), e.g. `"22-06"` for overnight-only — wrapping past midnight is fine. Outside the window, workers claim no jobs. |
| `jobs_per_hour` | unset (unlimited) | Max job claims per rolling hour across the whole worker pool. |
| `paused` | `false` | Startup default for the pause flag (see below). |

**Pause/resume**: `POST /api/v1/pause` and `POST /api/v1/resume` flip a
runtime-only flag — no config file edit or restart needed. This does *not*
persist to `impostarr.yml`; on restart the pool goes back to `paused`'s
configured value. The UI's header shows an amber "Paused" badge and a
Pause/Resume button when active; `GET /api/v1/status` also exposes it
(`paused`).

**Reference-subtitle quota**: OpenSubtitles' own daily download quota
(`refsubs.daily_quota`) usage is surfaced in `GET /api/v1/status`
(`refsubs_quota: {used, limit}`) and shown in the UI header's tooltip.

## Volumes

| Volume    | Contents                                                        | Notes |
|-----------|------------------------------------------------------------------|-------|
| `/config` | `impostarr.yml`, SQLite DB (if no `db.dsn`), watermarks, lock-hashes, plugin venv overlay | Backup-relevant. |
| `/assets` | Extracted artifact blobs: transcripts, framegrabs, refsub cache | Backup-relevant; can grow large — mountable separately (e.g. longhorn/NFS). |
| `/models` | Whisper/LLM model caches                                        | Multi-GB; disposable — mountable separately, no backup needed. |
| `/media`  | Library mount                                                    | Read-only unless remap staging (hardlink + manual import) is used. |
| `/trash`  | Files trashed by the replace action (see `trash` config)         | Backup-optional (a retention buffer, not primary storage). Must be on the SAME filesystem as `/media` for cheap hardlinks — otherwise Impostarr falls back to a full copy. |

## Database

**SQLite is the default — zero configuration required.** With no `db.dsn`
set, Impostarr uses a SQLite file under `/config` (`state_dir`). This is
the right choice for the common case (single instance) and needs nothing
from you.

**PostgreSQL is optional**, needed only if you run multiple Impostarr
replicas against the same database. Set `db.dsn` to a Postgres connection
string (`postgresql+psycopg://...`) and run the `postgres` compose profile
— see the comment block in [docker/compose.yml](docker/compose.yml). The
docker image includes the `postgres` extra (psycopg) already; outside
Docker, install it with `uv sync --extra postgres`.

## Auth

Impostarr does not currently have a requirement for access control: all
actions are admin actions. Users who need authentication should deploy the
app behind an auth service (e.g. [Authentik](https://goauthentik.io/));
Impostarr will attribute actions to the identity the proxy passes through
(`auth.trusted_header` in `impostarr.yml`).

## GPU (transcription backends)

Transcription is a deployment choice, not a fixed dependency — pick the
backend that fits the box this runs on via `workers.transcriber` in
`impostarr.yml` (see the annotated comments in
[examples/impostarr.yml](examples/impostarr.yml)). `whisper-cpp`, `remote`
and `none` work out of the box in the published image; `faster-whisper`
needs one line of config first (below). Choosing a backend whose dependency
is missing degrades to `none` with a log line — it never crashes startup,
and transcript-dependent plugins abstain rather than erroring.

| Backend | Hardware | Setup |
|---|---|---|
| `whisper-cpp` (default) | CPU (any) out of the box; Intel/AMD iGPU via Vulkan | Bundled CPU wheel (`pywhispercpp`, small, no compiler needed). Vulkan iGPU acceleration needs a source build of `pywhispercpp` against a Vulkan-enabled whisper.cpp — **not built by this image**; see [pywhispercpp](https://github.com/absadiki/pywhispercpp) and [whisper.cpp](https://github.com/ggml-org/whisper.cpp)'s Vulkan build docs if you want to build your own image with it. |
| `faster-whisper` | CPU (any); NVIDIA GPU via CUDA | **Not bundled** — it costs 322 MB (ctranslate2, PyAV, onnxruntime) and measured no better at picking the right episode. To use it, add `faster-whisper` to `extensions.sources` in `impostarr.yml`, or build your own image with `--extra whisper`. For CUDA: install the [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) on the host, run the container with `--gpus all` (or the compose equivalent, `deploy.resources.reservations.devices` with driver `nvidia`), set `workers.whisper_device: cuda`. `ctranslate2`'s GPU wheels bundle the CUDA runtime libraries they need, so no separate CUDA base image is required. |
| `remote` | Whatever the remote server has | Set `workers.transcriber_options.base_url` to any OpenAI-compatible `/v1/audio/transcriptions` server (e.g. [speaches](https://github.com/speaches-ai/speaches), faster-whisper-server) running on a box that actually has a GPU. **Recommended when the Impostarr box itself has no usable GPU** — e.g. an Intel iGPU with no Vulkan build available. |
| `none` | N/A | Disables transcription; transcript-dependent plugins (`whisper-subs`) abstain rather than erroring. |

`faster-whisper`/`whisper-cpp` share `workers.whisper_model` (model-size
name); `workers.whisper_device` is faster-whisper-only. `whisper-cpp` and
`remote` read their own settings from `workers.transcriber_options`.

## Plugins

Identifier plugins ("experts", in the court engine's taxonomy) are the
pluggable comparison engines behind Impostarr's verification: each one
inspects a file's extracted assets (transcript, embedded subtitles, frame
hashes, ...) and returns candidate episode identities with confidence
scores. Which experts run for a given file, and how their opinions fuse
into the file's overall verification score, is decided by the installed
**court** (`court:` in `impostarr.yml`, default: `default`) — a document
convening experts and judges, see
[docs/specs/2026-08-19-court-design.md](docs/specs/2026-08-19-court-design.md).
Experts are discovered via a Python entry-point group; operator-local
per-expert options (endpoints, credentials, model choices) are configured
in `impostarr.yml` under `experts.<name>`, overlaid onto whatever the
installed court document authored for that expert (operator wins on
conflict).

Transcriber backends (see GPU section above) are also an entry-point group
(`impostarr.transcribers`), following the same discovery model but with a
factory-function convention instead of a class — see
`src/impostarr/plugins/transcribers.py`.

| Plugin | Compares against | Needs |
|---|---|---|
| [whisper-subs](#whisper-subs) | whisper transcript vs. reference subtitles | transcription + reference subtitles (OpenSubtitles or manual drop-in) |
| [subs-llm](#subs-llm) | embedded subtitles vs. an LLM's episode guess | embedded text subtitles + an OpenAI-compatible endpoint |
| [transcript-llm](#transcript-llm) | whisper transcript vs. an LLM's episode guess | transcription + an OpenAI-compatible endpoint |
| [claim-verifier](#claim-verifier) | whisper transcript vs. the claimed episode's synopsis | transcription + a System One-compatible decision-model endpoint |

### Judges

Judges are the court's interior nodes (`impostarr.judges` entry points):
`linear`, `logodds` and `consensus` fuse their children, `calibrate` remaps
one child's confidences, `tier` and `fallback` hear children in order and
stop early, and `gate` and `check` decide whether a child's answer counts.

The default court, configs left out:

```yaml
court:
  - judge: tier                     # stop once the claim reaches 0.8
    hears:
      - expert: whisper-subs
      - label: verify
        judge: gate                 # only a confirmation of the claim passes
        hears:
          - judge: calibrate
            hears: [{expert: claim-verifier}]
      - label: subs-llm-checked
        judge: check                # the verifier checks subs-llm's alternate
        hears: [{expert: subs-llm}, {expert: claim-verifier}]
      - label: transcript-llm-checked
        judge: check
        hears: [{expert: transcript-llm}, {expert: claim-verifier}]
```

The claim-verifier speaks only to confirm: a high score is evidence for an
episode, a low one is not evidence against it. Without a decision-model
endpoint it abstains, the gate is silent, each `check` lets its LLM expert
through, and the court routes as the plain tier over whisper-subs, subs-llm
and transcript-llm did. The full document, with the measurements behind
each number, is `src/impostarr_court_default/court.yml`.

**gate** — one child. Passes the child's report through when its
claimed-key confidence is decisive, otherwise abstains (recording the
confidence in the report's `evidence.gated`), so a `tier` above hears
nothing from it.

| Option | Default | Meaning |
|---|---|---|
| `pass_above` | required | Pass when the claimed-key confidence is at least this. |
| `pass_below` | unset | Also pass when it is at most this; unset, a low answer never passes. |

**check** — two children, a subject and a checker (an expert that accepts a
scope, e.g. claim-verifier). Takes the subject's top in-series candidate,
asks the checker about that candidate only, and adopts the subject's answer
when the checker corroborates it. The verdict (`corroborated`, `claimed`,
`under_threshold`, `refuted`, `unscored`, `checker_abstained`,
`checker_error`) is recorded in the report's `evidence.checked`.

| Option | Default | Meaning |
|---|---|---|
| `min_confidence` | required | The subject's top candidate is checked only at or above this. |
| `corroborate_at` | 0.8 | Checker score that corroborates the candidate. |
| `on_fail` | `discard` | `refuted`, `unscored` (the checker was asked and did not back the candidate): `discard` abstains, `pass-through` adopts the subject anyway. |
| `on_unchecked` | `discard` | The same choice for `under_threshold`, `checker_abstained` and `checker_error` (the checker gave no opinion). |
| `skip_claimed` | false | Adopt a subject whose top candidate is the claim without asking the checker. |

### whisper-subs

Compares a whisper transcript of the file's audio against reference
subtitles for nearby episodes.

| Option | Default | Meaning |
|---|---|---|
| `min_lines` | 20 | Minimum transcript segments required to attempt a comparison; shorter transcripts abstain. |
| `min_compared` | 10 | Reference-subtitle line count below which the match confidence is discounted (a near-empty reference is weak evidence even at a high match ratio). |
| `match_at` | 0.8 | A comparison at or above this is a match. If none of the 10 episodes nearest the claim reaches it, the wide pass runs. |
| `wide_window` | 60 | Episodes nearest the claim compared by the wide pass (cached and keyless references only, never the OpenSubtitles quota); `0` disables. |

Needs reference subtitles to compare against: either OpenSubtitles
credentials (`refsubs.username`/`refsubs.password`/`refsubs.api_key`) for
automatic fetching, or a manual SRT drop-in directory
(`refsubs.manual_dir`, layout `<tvdb_id>/SxxEyy.<lang>.srt`, falling back to
the legacy unsuffixed `SxxEyy.srt` when no language-tagged file exists).

**Language-aware fetching**: reference subtitles are fetched in the
transcript's own detected language first, then `refsubs.languages`
(fallback preference order, default `["en"]`) — so e.g. a Japanese-audio
file is compared against Japanese reference subtitles instead of always
assuming English. Cache paths and manual drop-ins are language-scoped
accordingly (see above). The language actually compared is recorded per
candidate as evidence (`refsub_language`).

### subs-llm

Sends the file's embedded subtitle text to an OpenAI-compatible chat
endpoint and asks it which episode the cues belong to. The model picks from
a whole-series episode list (titles + synopses) and answers with opaque
refs that map back to episode ids locally — it is never trusted with
season/episode numbers, which are requested only as a recorded cross-check.
Evidence carries the model's verbatim supporting quotes
(`evidence_quotes`), the model's declared numbers (recorded verbatim,
never scored — numbering conventions differ per source), and
provider/model provenance from the response body.

| Option | Default | Meaning |
|---|---|---|
| `base_url` | `https://api.openai.com/v1` | OpenAI-compatible endpoint — any OpenAI-compatible server works (e.g. [Ollama](https://ollama.com/), LocalAI, llama.cpp server, vLLM); point this at one to run without a paid API. |
| `model` | `gpt-4o-mini` | Model name passed to the endpoint. |
| `api_key` | `""` | Bearer token; leave empty for endpoints that don't require one (e.g. local Ollama). |
| `max_cues` | 600 | Most subtitle cues sent per request. A file within the budget is sent whole; a longer one is sampled as 4 evenly spaced blocks (never the head alone). |
| `timeout_s` | 60 | HTTP request timeout. |
| `unverified_quote_discount` | 1.0 | Confidence multiplier (0 to 1) for a candidate whose evidence quotes mostly do not occur in the text sent; 1.0 (the default) only records. Failed quotes are listed in the candidate's evidence either way. |
| `providers` | unset | Optional ordered failover list (`[{name, base_url, model, api_key}, ...]`), taking precedence over `base_url`/`model`/`api_key` above when set — see [LLM provider failover](#llm-provider-failover). |

Needs embedded text subtitles in the media file (image-based subs like
PGS/VobSub aren't supported) and an OpenAI-compatible endpoint — Ollama
works, and needs no API key.

### transcript-llm

Sibling of `subs-llm`, same LLM episode-identification contract and config
shape (including `providers` failover), but identifies from the whisper
*transcript* instead of embedded subtitles — useful when a file has no
embedded subs, as long as transcription ran. The prompt is tuned for ASR
noise (states that the text is an automatic-speech-recognition transcript
and to expect errors).

| Option | Default | Meaning |
|---|---|---|
| `base_url` / `model` / `api_key` / `timeout_s` / `providers` | same as subs-llm | see subs-llm above |
| `min_segments` | 20 | Minimum transcript segments required to attempt identification; shorter transcripts abstain. |
| `unverified_quote_discount` | 1.0 | Same as subs-llm. |
| `max_segments` | 400 | Most transcript segments sent per request. A transcript within the budget is sent whole; a longer one is sampled as 4 evenly spaced blocks (never the head alone). |

Disabled by default (it duplicates subs-llm's job whenever embedded subs
are also available) — enable it for libraries where transcription is
configured but embedded subtitles usually aren't.

### claim-verifier

Asks a decision model one question per candidate episode: "is this transcript
the dialogue of the episode this synopsis describes?". The claimed episode and
up to `neighbours` same-season episodes either side are asked in one request;
each answer becomes a claimed-key candidate whose confidence is the model's
probability. A decision model is non-generative (state and typed questions in,
a probability per question out), so there is no prompt to drift.

Needs a System One-compatible decision-model endpoint and abstains without
one (`base_url` empty). It also abstains on a missing or short transcript, on a
claim naming more than one episode, and when the claimed episode has no
synopsis. A failed request is an error, never a "no".

A high score is evidence for an episode; a low score is not evidence against
it (on a show with thin synopses the true episode scored as low as 0.24).
Under a `check` judge it is asked about one candidate, the LLM expert's
alternate, instead of the claim and its neighbours.

It is slow without a GPU: on an 8-core CPU-only host with a 4-bit 9B model a
question took a median of 160 s (63 calls). The default court asks one
question for a file that no reference subtitle settled and one more per LLM
alternate, so the model sets the pace only for those files. A server with one
slot answers one question at a time; anything else sharing it waits.

| Option | Default | Meaning |
|---|---|---|
| `base_url` | empty | Full URL of the endpoint. Empty means not configured. |
| `model` | `clef-flash` | Model name sent with the request. |
| `max_chars` | 3000 | Transcript characters sent; longer transcripts are sampled in three slices. |
| `neighbours` | 1 | Episodes either side of the claim also asked about. |
| `min_segments` | 20 | Minimum transcript segments; shorter transcripts abstain. |
| `timeout_s` | 600 | How long to wait for the model's answer. Connecting has its own 10 s limit, so an unreachable host fails fast. |

### LLM provider failover

`subs-llm` and `transcript-llm` share an ordered-provider chat client: set
`providers` (instead of the single `base_url`/`model`/`api_key`) to try
several OpenAI-compatible endpoints in order, e.g. a local Ollama first and
a paid API as fallback. A provider is skipped in favor of the next one only
when it looks unavailable (auth/quota errors, a persistent 5xx, or a
transport failure) — a bad or unparseable reply from a *reachable* provider
is not retried against a different one; it surfaces as an error instead, so
a broken prompt/response contract doesn't get silently papered over.
Evidence records which provider actually served each result (`provider`).

### Writing a plugin

`whisper-subs`, `subs-llm`, and `transcript-llm` are themselves ordinary
third-party-style plugins bundled with Impostarr for convenience, not
special-cased code: each lives in its own package under `src/`
(`src/impostarr_expert_whisper_subs/`, `src/impostarr_expert_subs_llm/`,
`src/impostarr_expert_transcript_llm/`), registers its own entry point,
defines its own config model, and imports only from `impostarr.plugins.*`
(plus, for the two LLM plugins, the shared `impostarr.llm` client) — mostly
what an external plugin package looks like. Use any of the three as a
reference implementation.

Plugins are discovered via the `impostarr.experts` entry-point group.
Subclass `IdentifierPlugin` (`impostarr.plugins.base.IdentifierPlugin`), set
`name`, `version`, and optionally `config_model` (a pydantic `BaseModel` —
its fields become the `options` block in `impostarr.yml`), and implement:

```python
async def identify(self, claimed: ClaimedIdent, assets: AssetBundle, ctx: SeriesContext) -> PluginResult: ...
```

Return a `PluginResult` with `status`: `"ok"` with `candidates` (must
include at least one candidate with `ident.series == "claimed"` — this is
how a plugin votes "yes, this is what it's labelled"), `"abstain"` with a
`reason` when the plugin has nothing to go on (e.g. no transcript), or
`"error"` with a `reason` on failure — never raise out of `identify`.

A minimal SRT cue parser is available as public API for plugins that need
one: `impostarr.plugins.subtitles.parse_srt` (used by both bundled
plugins) — no need to write your own.

Register the entry point in your plugin package's `pyproject.toml`:

```toml
[project.entry-points."impostarr.experts"]
my-plugin = "my_package.my_plugin:MyPlugin"
```

Install it by adding a pinned pip spec to `extensions.sources` in
`impostarr.yml` (e.g. `git+https://...@v1.0#subdirectory=my-plugin`) —
Impostarr installs it into a dedicated venv overlay at container boot.

Or build your own image on top of this one, if you would rather the image
digest fully determine what runs and keep package resolution off the boot
path:

```dockerfile
FROM ghcr.io/jhogendorn/impostarr
# pip is driven from the base interpreter and targets the app venv, which
# has no pip of its own.
RUN /usr/local/bin/python3.12 -m pip --python /app/.venv/bin/python \
    install --no-cache-dir my-package==1.0
```

Both work: discovery is over entry points on `sys.path`, and it does not
care whether a distribution came from the overlay or the image.
Then add it to a court document's `hears:` (the installed `default` court
or your own — see
[docs/specs/2026-08-19-court-design.md](docs/specs/2026-08-19-court-design.md))
so the executor actually convenes it.

## Demo / e2e

One command spins up a complete, throwaway Impostarr deployment against a
real Sonarr instance and a synthetic library — no copyrighted media
involved, everything is generated locally by ffmpeg:

```sh
bash demo/e2e.sh
```

What it builds: Sonarr + Impostarr (`dry_run: true`, both bundled
identifier plugins enabled) + a stub OpenAI-compatible transcription/chat-
completions server (`demo/stub_services.py`), via `demo/compose.yml`. It
generates a synthetic library (`demo/generate_media.py`, testsrc2 video +
sine audio + embedded/reference subtitles — a TVDB-real series, "Pioneer
One" by default, falling back to another well-known title if SkyHook
lookup fails), seeds it into Sonarr (`demo/seed.sh`), then triggers an
Impostarr backfill and polls until every file is verified.

Five files are placed across a 6-episode season, exercising both plugins
(`whisper-subs` against transcribed audio, `subs-llm` against embedded
subs) through the full outcome matrix:

| File | Contains | Outcome | Demonstrates |
| --- | --- | --- | --- |
| `S01E01` | content 1 (honest) | `matched` | both plugins agree on a correctly-labelled file |
| `S01E02` | content 2, no embedded subs, audio the stub transcriber won't recognize | `inconclusive` | neither plugin has any evidence — zero applicable results |
| `S01E03` | content 6 (mislabeled; `S01E06` left empty on disk) | `remediated` | dry-run auto-remap to the correct, unoccupied slot |
| `S01E04` | content 5 (mislabeled; `S01E05` also honestly holds content 5) | `quarantine` | auto-remap proposes `S01E05` but refuses — the target is already occupied by a competing honest file; also produces `dupe_info` (near-identical phash) against `S01E05` |
| `S01E05` | content 5 (honest) | `matched` | the competitor `S01E04`'s remap can't displace |

The `S01E04`/`S01E03` cases assert a `DRY-RUN`-prefixed remediation log:
the `S01E03` job's `manual_import` step names `S01E06`, and the `S01E04`
job's `occupied_check` step names `S01E05` and leaves a `proposed_action`
(`remap` → `S01E05`) on the verdict even though it was refused. The
`S01E01` job additionally asserts both `whisper-subs` and `subs-llm`
produced an `ok` `plugin_results` entry, proving `subs-llm` actually ran.

The stack is left running afterwards for interactive inspection at
`http://localhost:8484` — open the queue, click into the remediated job,
and look at its ruling tree and remediation log. Pass `--down` for CI
mode (tears the stack down after asserting).

Teardown: `(cd demo && docker compose down -v)`. Every run starts by
wiping `demo/volumes/` and rebuilding from scratch, so re-running is always
safe.

## Evaluate harness

`python -m impostarr.evaluate` runs the real engine — extraction, experts,
judges, routing — against media already on disk, entirely locally: no
deployed Impostarr, no worker pool, no API server, no queue. It's the
tune-deploy-rerun-read loop, systematized: edit a court document or plugin
code in the working tree, run one command against files you already know
the right answer for, read a scorecard. The only external dependency
beyond whatever the experts you're running need (LLM providers,
OpenSubtitles) is a live Sonarr, read-only, to say what a file is claimed
as (exactly as production discovery does), and a running maparr, which
turns that claim and your expectation into the same episode ids.

```sh
# single file
uv run python -m impostarr.evaluate /media/tv/Show/S05E18.mkv \
    --expect tvdb:S05E18 --config eval.yml

# batch
uv run python -m impostarr.evaluate --answers s05.yml --config eval.yml

# compare recent runs
uv run python -m impostarr.evaluate --compare [N] --config eval.yml
```

`--config` is required for all three forms. All three also accept `--court
path/to/court.yml` (score against a court document by path, without
touching `src/impostarr_court_default/court.yml`), `--label "..."`
(recorded with the run), `--verbose` (per-expert detail under each file's
summary row), and `--allow-degraded` (see Preflight, below).

### Eval config

`--config` is an ordinary Impostarr YAML, loaded through the same
`config.py` machinery production uses — but a few things about it are
forced or refused on every evaluate run, since this is a measurement tool
and not a second deployment:

- `dry_run: true` and `approval_required: true` are forced regardless of
  what the file says: dry-run keeps every Sonarr/media-library mutation
  from happening, and approval-required keeps `scoring.route()` from ever
  auto-remediating.
- A config with `db.dsn` set is refused at startup — evaluation always
  writes to the `state_dir` SQLite scratch DB, never a shared or
  production database:
  `evaluate: refusing to run with db.dsn set -- evaluation always uses the
  state_dir SQLite scratch DB, never a shared/production database`.
- A config with `extensions.sources` non-empty is refused at startup — v1
  scores the working tree's own court and plugins only, never an
  operator's installed extension venv:
  `evaluate: refusing to run with extensions.sources set -- evaluate
  scores the working tree's own court only (v1)`.
- Anything but exactly one `sonarr` instance is refused at startup (an
  instance selector isn't worth the surface until a second labeled
  library exists): `evaluate: exactly one sonarr instance is required,
  got N`.
- `assets_dir` defaults to `<state_dir>/assets` whenever the config leaves
  it at the packaged default (`/assets`, which doesn't exist outside the
  container image); an explicit `assets_dir` is left alone.
- `maparr.url` is required, same as production — the CLI shares
  `bootstrap.build_engine` with `main.create_app`, which refuses an empty
  url. The evaluate preflight (below) also checks maparr's health endpoint.
- **`path_mappings` must cover every media path you evaluate.** The
  harness resolves a local file to what Sonarr claims it is by
  translating the local path to its Sonarr-side path via the instance's
  `path_mappings` (the same longest-prefix logic `discovery.py` uses, in
  reverse) — there is no fallback for an uncovered path. `path_mappings`
  defaults to an empty list, so this bites even when your local and
  Sonarr paths are literally identical (e.g. running the harness directly
  on the Sonarr host against `/tv`): you still need an explicit identity
  mapping (`sonarr: /tv` / `local: /tv`), or every file fails with `path
  mapping: no mapping covers local path ... (configured local roots: [])`.

The scratch DB and `assets_dir` persist by design: a second run against
the same file hits the engine's own fingerprint caches (asset extraction,
plugin results), so only changed layers re-execute.

### Answers file (batch)

```yaml
files:
  - path: /media/tv/American Dad!/Season 05/....S05E18....mkv
    expect: "tvdb:S05E18"
  - path: ...
    expect: "tvdb:S05E19"
  - path: ...
    expect: "maparr:26+27"   # a two-episode file, by maparr episode id
```
One `files:` list of `{path, expect}` pairs. Paths are local filesystem
paths, translated through `path_mappings` exactly as above; a path
matching zero or multiple Sonarr episode files is a per-file error and
the batch continues, not an abort. Sonarr connection details live in
`--config` only — the answers file carries no endpoints or credentials,
just truth.

### Expectation tuples

Both `--expect` and the answers file's `expect:` use the same syntax:

- `maparr:26`, or `maparr:26+27` for a multi-episode file — the maparr
  episode ids themselves.
- `system:SxxEyy`, or `system:SxxEyy-Ezz` for a range — e.g. `tvdb:S05E18`,
  `tvmaze:S04E16`, `scene:S04E16`, `addic7ed:S04E09`, `tvdb:S05E01-E02`.
  `system` is one of maparr's numbered `alt` entries (`tvdb`, `tvmaze`,
  `scene`, `addic7ed`). Each number is resolved by asking maparr which
  episode of the claimed file's show carries it
  (`show/{id}/episode/?query={"alt":{"<system>":{"season":S,"episode":E}}}`),
  and must match exactly one episode, or that file is a per-file error.

The scorecard compares maparr episode ids on both sides: the expectation's,
and the claim stored on the verdict (`verdicts.claimed_episode_ids`), never
Sonarr's ids.

A bare `SxxEyy`, with no system, is rejected —
`evaluate: 'S05E18' has no source: a bare SxxEyy is a claim, not a key --
use 'system:SxxEyy', e.g. 'tvdb:S05E18', or 'maparr:<episode id>'` —
because different databases genuinely disagree show-by-show about what
"S05E16" means for a given series: a number only means something under the
system that numbered it. `declared` (a self-reported number) and any system
maparr has no numbers for are rejected as `unresolvable source`.

### Preflight

The engine degrades gracefully by design — missing ffmpeg, no configured
transcriber, an LLM expert with no configured key all just abstain or
skip rather than crash, which is exactly what a resilient daemon wants and
exactly what would corrupt a measurement: a degraded run scores a
different engine than the one you're tuning. Before running any file, the
harness checks that maparr answers its health endpoint, ffmpeg/ffprobe on
`PATH`, that the configured transcriber
actually imports, and that every LLM-backed expert your court wires has a
configured key — and refuses to run, naming what's missing:
`evaluate: preflight failed, missing: ... -- pass --allow-degraded to run
anyway`. With `--allow-degraded`, the run proceeds and the degradation is
recorded in the scorecard and the run log, so a degraded run can never be
mistaken for a clean one.

### runs.jsonl and --compare

Every batch (`--answers`) run appends one line of JSON — label, git
describe, court reference, per-file results, aggregates, degradations —
to `<state_dir>/runs.jsonl`. A single-file run prints its scorecard the
same way but doesn't log, since a one-off spot check isn't the kind of run
`--compare` is meant to trend against. `--compare [N]` (default 5) renders
the last N logged runs side by side, reading `state_dir` from the same
`--config` you'd use to run.

## Development

- Tool versions via [mise](https://mise.jdx.dev/) (`mise.toml`: Python 3.12, Node 24).
- Python deps/venv via [uv](https://docs.astral.sh/uv/):
  ```sh
  uv sync
  uv run pytest -v
  uv run ruff check .
  ```
- Frontend (`web/`):
  ```sh
  cd web
  npm ci
  npm test
  npm run build
  ```
- Docker image smoke test (builds the image, runs it with throwaway
  volumes and a minimal config, checks `/api/v1/healthz` and the UI):
  ```sh
  bash docker/smoke.sh
  ```
