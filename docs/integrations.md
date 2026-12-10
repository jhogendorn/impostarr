# Integration facts

Hard-won behaviour of the external services Impostarr talks to. Every item
here was discovered against a live system after passing mocked tests — treat
this file as the record so it isn't rediscovered painfully.

## Sonarr

- **History `eventType` must be numeric.** `eventType=downloadFolderImported`
  returns **400**; `eventType=3` works. The string form is what the API docs
  imply and what mocks happily accept.
- **`sortKey=id` is not supported.** Sonarr silently substitutes `date` and
  echoes `sortKey: "date"` in the response, so any pagination logic assuming
  id ordering is quietly wrong. We sort by `date` descending and page until a
  full page yields no records above the watermark (date order and id order are
  not guaranteed identical, so a mid-page early exit could skip records).
- **Query params must be alphabetical.** Non-canonical ordering can return a
  301 to an HTML page; a client without `follow_redirects` then fails on JSON
  parsing with an opaque error.
- **Episodes carry `tvdbId` per episode.** This is how per-episode deep links
  are built (`thetvdb.com/dereferrer/episode/<id>`). Our own `Episode` model
  originally omitted the field, which led to the repeated but wrong conclusion
  that per-episode links were impossible.
- **Blocklisting requires grab history.** `POST /history/failed/{id}` is
  history-record based, so files imported by a library rescan (rather than a
  grab) cannot be blocklisted. Discovery captures grab metadata when it
  exists; `replace` falls back to delete + re-search and records the job as
  unblocklistable.
- **There is no atomic "reassign this episode file" operation.** Remap is a
  choreography: hardlink into staging → delete the original episodeFile
  record → `ManualImport` the staged file with `importMode: move`. Deleting an
  episodeFile deletes the file on disk, so the hardlink must exist first.
- **Sonarr races its own post-add scan.** Firing an explicit `RescanSeries`
  right after adding a series can import the same file twice, leaving an
  orphaned episodefile row. Wait for the episode list's `hasFile`/
  `episodeFileId` mapping to be stable across two polls instead.
- **Video-only files are permanently unimportable** — `HasAudioTrack`
  rejects them, with nothing useful in the Info-level log.
- Library rescan imports do **not** produce `downloadFolderImported` history
  events, so the poll path never sees them; backfill is the correct discovery
  mechanism for pre-existing libraries.

## OpenSubtitles

- **A `User-Agent` is mandatory.** Requests without one get a 403
  `kong-user-agent-block` from their gateway.
- **Login is rate limited to ~1 req/s per IP.** Concurrent plugin calls will
  stampede it; we single-flight token acquisition behind a lock and back off
  once on 429.
- **All API calls need global pacing.** Even with login single-flighted,
  concurrent search/download calls draw 429s. We serialise API requests behind
  a lock with a minimum inter-request interval (default 1.1s) and retry once
  on 429.
- **`parent_tvdb_id` search is broken server-side** (returns 400 "Not enough
  parameters" for valid requests). Search strategy is imdb-first
  (`parent_imdb_id`, numeric, no `tt`), then tvdb, then a title `query`, with
  the strategy that served the result logged.
- **The free tier allows 20 downloads/day** — roughly one 20-episode season.
  This is the practical pacing constraint on any wide scan; the daily-quota
  guard persists across restarts.
- An account's username/password is **not** an API key; the REST API also
  needs an app-level consumer key registered separately.
- **Search buckets mix different episodes' subtitles.** Uploads are filed
  under the season/episode the *uploader* claimed, and `feature_details`
  describes that bucket, not the upload's content — so it can never verify
  what a subtitle actually is. Verified live (2026-09-02, American Dad
  S05E16, parent_imdb strategy): of 7 results in the bucket, 5 were provably
  "Bully for Steve" (scene numbering; the title appears in `release` or
  `files[].file_name`), 2 were untitled scene releases, 1 was verifiably the
  requested "Delorean Story-An" — and every one carried
  `feature_details.title: "Delorean Story-An"`. Best-by-download-count
  picked a wrong-episode sub for the *whole cached season* (the
  ground-truth doc's refsub finding). Selection therefore title-verifies
  against `release` + `files[].file_name` (the only signals tied to
  content) and refuses to serve results naming a different roster episode
  or naming nothing — see `impostarr.refsubs`.

## gestdown (addic7ed proxy)

Reference subtitles come from the `resources.subtitles` links maparr puts on
each episode document (`addic7ed` links are gestdown URLs). Facts verified
live 2026-09-03:

- `https://api.gestdown.info`: no auth, no quota; send a `User-Agent`. It is
  tried before OpenSubtitles (`refsubs.providers`).
- Link shape: `GET /subtitles/get/{show uuid}/{S}/{E}/{Language}` (e.g.
  `.../03252928-d96f-4daa-a37c-5f250a677022/5/16/English`) answers
  `{"episode": {"season", "number", "title", ...}, "matchingSubtitles":
  [{"subtitleId", "version", "completed", "downloadUri", "language",
  "downloadCount", "source": "Addic7ed", ...}]}`. The numbers are addic7ed's
  own positions, not TVDB's (American Dad addic7ed `(4, 9)` is TVDB S05E16).
- A position outside addic7ed's editorial listing is answered anyway, with
  strays and `"title": "N/A"`. We skip `N/A` and any `episode.title` that
  does not match the expected episode title (compared on alphanumerics only,
  at a 0.9 similarity ratio with identical digit runs: addic7ed writes
  "Delorean StoryAn" where TVDB has "Delorean Story-An", "Choosy" for
  "Choosey", "1600 Candle" for "1600 Candles"; "Part 1" never matches "Part 2").
- The first `completed` subtitle is downloaded from
  `https://api.gestdown.info` + `downloadUri`.
- Season listings (`/shows/{id}/{season}/{Language}`) are maparr's concern,
  not read here.

## Numbering databases (surveyed live 2026-09-03)

The numbering systems maparr maps between (`docs/specs/2026-09-03-maparr-design.md`).
Each was tested against the American Dad ground truth, where TVDB S05E16 is
"Delorean Story-An" and scene 5x16 is "Bully for Steve" — one query reveals
which order a database follows.

- **TVmaze** (`api.tvmaze.com`, free, no auth): **aired/broadcast order** —
  its S5E16 is "Bully for Steve", its season 5 is the 2009–10 broadcast
  year (18 eps). This is the same order scene releases and the misnumbered
  refsubs use, making it the disambiguation column for exactly the
  confusion class we hit. Joins cleanly: `externals` carries
  `thetvdb`/`imdb`/`tvrage`, episodes carry `airdate` + `name`.
  `?embed=episodes` returns show + all episodes in one call. Also has
  alternate episode orders (`/shows/{id}/alternatelists`: dvd_release,
  verbatim_order, country_premiere...) — American Dad's are UK/AU
  country-premiere lists.
- **episodate** (`episodate.com/api`, free, no auth): also aired order (its
  S5E16 is likewise "Bully for Steve") but with different season splits
  than TVmaze (20 eps in its "season 5") and no external-id links.
  Superseded by TVmaze; not worth a column.
- **epguides / epguides-api**: not tested; epguides.com is aired-order
  tables, the API wrappers are third-party and thinly maintained. The
  canonical *scene* column is TheXEM, which Sonarr already surfaces per
  episode (`scene_season_number`/`scene_episode_number`/
  `scene_absolute_episode_number`).
- **AniDB**: anime-only, absolute-numbering-first, registration + strict
  rate limits. The authority anime scene releases actually follow, so an
  candidate anime numbering system for maparr — but Sonarr's anime instances already map
  absolute/scene via TheXEM, so it earns its integration cost only if the
  Mushoku Tensei probe (backlog item 10.3) shows TheXEM gaps.

## Bazarr

Investigated live (v1.5.6, the `arr` namespace's main instance, 2026-08-19)
as a candidate reference-subtitle meta-provider. **Verdict: not viable** for
fetching subtitles for an arbitrary episode; two structural blockers,
confirmed by reading the running instance's source, not just its docs:

- **No endpoint returns subtitle content.** `GET /api/providers/episodes`
  (manual search) returns picker metadata only — score, provider, matches,
  and a *pickled* subliminal `Subtitle` object; the provider's subtitle body
  is fetched only inside `POST` (manual download), which writes the file
  into the media library. There is no read-only content path.
- **Episodes without a media file do not exist to Bazarr.** Search
  hard-gates on `os.path.exists(episodePath)` and keys the provider query
  off hashing/scanning the actual file; the DB only holds episodes with
  files. Reference subs for a fileless episode are structurally impossible.

What it IS good for: **sidecar inventory**. `GET /api/episodes?seriesid[]=N`
lists every episode's existing subtitle tracks — embedded tracks have
`path: null`, sidecar files carry absolute path + `file_size` + language +
`hi` flag — a clean substitute for walking the library filesystem, provided
Impostarr's mount root matches Bazarr's (`/data` there; path-mapping
otherwise).

Mechanics, verified live: auth via `X-API-KEY` header or `?apikey=` query
(401 otherwise); swagger at `/api/swagger.json` (UI at `/api/`;
`/api/openapi.json` falls through to the SPA); pagination via
`start`/`length` with `length=-1` returning everything; Bazarr does not
rate-limit API consumers (its throttles protect outbound providers).
Deployment note: this homelab runs three instances (`bazarr`, `bazarr-4k`,
`bazarr-anime`), each paired to its own Sonarr; only 3 of the ~40 providers
are enabled in config (`opensubtitlescom`, `podnapisi`, `gestdown`) — the
~40 is library capability, not deployed reality. Caveat on the one gap: no
manual search returned a positive candidate during the investigation (this
instance's `podnapisi` egress has been failing for a week), so the search
response schema is confirmed from source, not from a live hit.

Consequence: per-provider integrations (tvsubtitles.net, addic7ed, subdl)
are back on the table (`docs/BACKLOG.md` item 7), and the sidecar-inventory
read is the one Bazarr integration worth building.

## LLM providers

- No provider exposes remaining credit/balance via API. Spend must be metered
  locally from token usage. Usage-reporting APIs exist (OpenAI organization
  Usage, Anthropic Usage & Cost) but require admin-scoped keys distinct from
  inference keys.
- Anthropic's OpenAI-compatible endpoint means provider failover is a
  `base_url`/model change, not a new client.
- See `docs/llm-identification.md` for what these models can and cannot be
  asked to do reliably.

Live verification of the rebuilt identification engine (2026-08-19, real
job-24 transcript + full 405-episode American Dad roster):

- **OpenAI (`gpt-4o-mini`) accepts `json_schema` + `strict: true`** and the
  engine works end-to-end: correct episode identified at 0.90 with honest
  ranked alternates (0.60/0.30), quotes verbatim from the transcript, model
  echoed in the response body (`gpt-4o-mini-2024-07-18`).
- **Anthropic's OpenAI-compat endpoint (`/v1/chat/completions`, Bearer auth)
  also accepts `json_schema` + `strict: true`** (200, valid JSON, model
  echoed in body). No `json_object` fallback was needed for either deployed
  provider.
- **Model aliases rot, and failover hides the rot.** The deployed failover
  model `claude-3-5-haiku-latest` is retired — every call 404s
  (`not_found_error: model`), meaning production failover had been silently
  broken: the primary always answered, so the dead failover was never
  exercised until probed deliberately. Operator action: point the kit config
  at a current model (verified working: `claude-haiku-4-5-20251001`).
  Broader lesson: a failover provider is only real if something exercises it.
- **Models may decline the numbering cross-check**: `gpt-4o-mini` returned
  `null` season/episode even for single-ref candidates despite declaring
  fields being required-but-nullable. The engine now carries the roster's own
  numbering on single-ref candidates regardless, and the prompt explicitly
  asks for integers on single-ref candidates; expect the cross-check signal
  to be intermittent anyway.
- **ASR disclaimer does not pollute quotes** (`gpt-4o-mini`): with the
  transcript-llm framing (disclaimer prepended to the user message), all
  returned quotes came from the transcript body.

## Container / runtime

- `faster-whisper` (CTranslate2) supports CPU and CUDA only — there is no
  Intel/AMD GPU backend. Non-NVIDIA hosts run CPU, which is why whisper is
  always installed in the image: transcription must degrade to slow, never to
  a dead identifier.
- On CPU, force `compute_type="int8"`; the default float16 falls back to
  float32 and runs several times slower.
- Concurrent workers each lazily loading their own whisper model will OOM a
  4Gi container. The model load is locked and inference is bounded by a
  semaphore.
- `pywhispercpp` ships cp312 manylinux wheels — no source build needed.
