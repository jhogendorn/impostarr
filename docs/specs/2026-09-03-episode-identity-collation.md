# Episode identity, numbering atlas, reference subtitles: collation

Status: draft for review, 2026-09-03. Collates the numbering-atlas spec
(`docs/specs/2026-09-03-numbering-atlas-design.md`), the evaluate-harness
spec's numbering expectations, the live measurements taken today, and the
reference-subtitle redesign discussion. Where it disagrees with the atlas
spec it says so in § 5; the atlas spec is amended after this is agreed,
not before. `docs/integrations.md` gets the § 3 and § 4 facts once the
direction is settled.

## 1. The principle

- An episode is identified by its full tuple, always: `(source, season,
  episode)` or `(source, absolute)`. A bare `S05E16` is a claim with a
  missing premise.
- Numbers from different sources never compare. Cross-source identity is
  established only by a join on independent evidence: episode title, air
  date, or, for subtitles, content agreement.
- Sonarr's episode id is the row handle in this deployment: the key the
  atlas spine and the actions (remap, replace) use. It is not the identity.
  A row is the set of tuples known to name one episode plus the evidence
  that joined them.
- Consequence for every consumer: never ask a provider for `SxxEyy`. Ask in
  the provider's own system, and bind what comes back to that tuple.

## 2. One episode, all its names

Verified live today against Sonarr, TVmaze, gestdown, OpenSubtitles (via
Bazarr's manual search) and Wikipedia:

| | Delorean Story-An | Bully for Steve |
|---|---|---|
| tvdb (Sonarr roster) | S05E16, id 699 | S06E16 |
| scene (TheXEM, via Sonarr) | S04E16 | S05E16 |
| tvmaze | S04E16 | S05E16 |
| Wikipedia (broadcast) | S05E16, overall 74 | S06E16, overall 94 |
| absolute (Sonarr) | 74 | 94 |
| production code | 4AJN09 | 5AJN11 |
| air date | 2009-04-19 | 2010-04-25 |
| OpenSubtitles bucket that held it | S05E16 | S05E16 |
| addic7ed (gestdown) | S05E16, title `N/A`, content confirmed | not probed |

TVmaze and TheXEM fold the seven-episode 2005 run into season 1 (TVmaze
S01E08 is tvdb S02E01), so every later season is one lower than TVDB and
Wikipedia. Wikipedia's season 6 holds nine 4AJN and nine 5AJN episodes, so
production season and broadcast season do not line up either.

The OpenSubtitles S05E16 bucket held uploads from both conventions: one
titled "Delorean Story-An" and two titled "Bully for Steve". That is exactly
what `hypotheses(declared S05E16)` on the atlas predicts, `{tvdb: 699,
scene: Bully's id}`, and what title verification then separates.

## 3. Measured: how numbering systems disagree

Probe: all 205 Sonarr series, TVDB default order (Sonarr) against TVmaze
aired order, joined on air date with title as tiebreak; 16,029 episodes
joined, 3% unjoined on each side, 7 series absent from TVmaze. Script and
results: session scratchpad `numbering_probe.py` / `numbering_probe.json`.

| disagreement | series | episodes | driver |
|---|---|---|---|
| grouping only: same sequence, different `SxxEyy` label | 53 of 198 (27%) | 1,981 (12%) | season boundaries in 10 series (American Dad 394 of 401, Futurama 32, MythBusters, NOVA, Build it Bigger); counting and placement elsewhere (a two-parter as one or two, a three-part special filed in another season, a miniseries numbered inside or beside a season) |
| order: aired sequence differs, same-day ties excluded | 12 of 198 (6%) | 1 to 29 pairs per series | anthologies where order is editorial (Inside the Actors Studio, UFO Files, NOVA); animation aired out of production order (Gumball, Ren & Stimpy, Stripperella, Clone High, Robot Chicken, Samurai Pizza Cats, Avatar) |
| TVDB's own order is not air-date order | 14 of 205 (7%) | Angry Beavers 108 inversions, the rest 1 to 50 | TVDB chose production order; on Angry Beavers TVmaze made the same choice, so the databases agree with each other and not the calendar |
| same-day two-parters | 15 series | | TVDB `Emissary (1)` / TVmaze `Emissary, Part I`, both 1993-01-03: a date join cannot order them and a naive title join does not match them |

Other measurements:

- Absolute numbers: TVDB supplies them on every episode for 95 series
  (46%), on none for 62, partially for 48. Sonarr uses them only for
  anime-type series; all 205 here are `standard`. Where present they agree
  with Wikipedia's overall count on the American Dad row.
- TheXEM scene numbering: present on 7 series, each differing from TVDB
  somewhere. Sonarr also carries `unverifiedSceneNumbering` per episode.
- `airDateUtc` is not the broadcast date: American Dad S05E16 is
  `2009-04-20T02:00:00Z` UTC and `2009-04-19` in `airDate` and on TVmaze.

Consequences:

1. Grouping dominates. A title-plus-date join absorbs all of it.
2. Order disagreement is real, rare, and concentrated. It rules out any
   positional or ordinal fallback (the atlas spec already forbids one).
3. An absolute number is one more typed column. It is immune to grouping,
   exposed to order and to counting, and never synthesised from rank.
4. Titles survive every renumbering. Variation is cosmetic (leading
   article, punctuation, part markers) and normalisation handles it. Gaps
   are untitled, generic (`Pilot`, `Part 1`) and non-English titles.
5. Production codes exist (`4AJN09`) and are ordering-independent, but only
   databases carry them (TVDB, TMDB, Wikipedia), coverage is uneven outside
   US network scripted and animation, and no subtitle source or release
   name ever has one. They join databases to each other, never subtitles
   to databases. Not in v1.

## 4. Measured: subtitle providers as numbering systems

- **OpenSubtitles.com.** Buckets are uploader declarations;
  `feature_details` describes the bucket, not the upload. Archer S01E04's
  bucket has as its top-scored candidate a release named
  `Archer.2009.S01E04.Diversity.Hire...`, which is S01E03. American Dad's
  S05E16 bucket held two "Bully for Steve" uploads beside the correct one.
  Numbering source: `declared`, per upload, never a column. Titles appear
  only in release names, sometimes (3 of 14 Archer candidates named the
  episode).
- **gestdown (addic7ed proxy).** Public REST, no auth, no download quota,
  30 ms lookups, no media file needed. `GET /shows/external/tvdb/{id}`
  resolves the show; `GET /subtitles/get/{show}/{S}/{E}/English` returns
  the episode title and every version with a download link. Editorial
  per-episode structure, so its numbering is a system (`addic7ed`). Titles
  are present for some shows (Archer: "Killing Utne") and `N/A` for others
  (American Dad S05). Content check: its S05E16 DSNP subtitle contains
  "Delorean" and not "Bully", so addic7ed numbering equals TVDB on that
  row. Rate limits and library-wide title coverage unverified.
- **Bazarr 1.6.0** (the homelab now runs 1.6.0, not the 1.5.6 the docs
  record). Provider search needs the media file on disk and downloads write
  into the library; those limits are confirmed in source and undeclared
  upstream (feature requests live on featureupvote, unreadable from here).
  New since August: `GET /api/subtitles/contents?subtitlePath=` returns the
  cues of any subtitle on Bazarr's disk. Sidecar inventory on the main
  instance: 13,944 episodes with a file, 2,237 (16%) with an external
  English sidecar, 11,001 embedded-only, because the profile accepts
  embedded English. History provenance joins to 195 of 2,240 sidecars.
  Bazarr's automatic download for Archer S01E04 (opensubtitlescom, score
  92.78%) installed Diversity Hire content: token-set Jaccard 0.89 against
  gestdown's S01E03 and 0.23 against its S01E04. Its scoring is title-aware
  only when the provider is, and OpenSubtitles.com is not. Manual search
  (`GET /api/providers/episodes`) returns both providers' candidates with
  `release_info` in about 1 s without downloading, but needs the file.
  Bazarr and Impostarr share one OpenSubtitles account and its 20
  downloads a day. Decision: Bazarr is not in the fetch path. Its sidecars
  can join later as content-only voters. The wrong sidecar it installed is
  a separate defect Impostarr could report.
- **Content agreement.** Same episode 0.89, different episode 0.23, on one
  pair each (Archer S01E03/E04, token-set Jaccard over cue text). The
  threshold is measured before it is fixed; the American Dad S05 ground
  truth (`docs/american-dad-s05-ground-truth.md`, 20 verified episodes) is
  the calibration set.
- **Not yet verified:** subdl.com (keyed API, uploader-filed, so
  `declared`), podnapisi (JSON API, no auth, egress from the homelab was
  failing in August), tvsubtitles.net (scraping, editorial per-episode
  pages with titles, so a candidate column). addic7ed.com direct is
  redundant with gestdown.

## 5. The atlas spec, reviewed against the above

Keep as written: service not expert; spine keyed by Sonarr episode id;
one-to-one title-then-date joins; no positional fallback; `lookup`,
`hypotheses`, `ambiguity`, `alignment` and the `declared` symmetry;
degraded-never-raise; mappings not metadata; `season: int | None` for
season-independent numberings; the `SonarrResolvableSource` rename.

Amend:

- **A1. Join on `airDate`, not `airDateUtc`.** The model field the spec adds
  becomes `air_date` (Sonarr's local broadcast date string). Date-only on
  the UTC field mis-joins every US evening broadcast by one day (§ 3).
- **A2. Title normalisation gains two rules.** Strip a leading article
  (`The Delorean Story-An` is the scene name, `Delorean Story-An` the
  roster). Canonicalise part markers: `(1)`, `Part I`, `Part 1`, `Pt. 1`
  all become one token. Without this, same-day two-parters (15 series here)
  match on neither pass and both halves become gaps.
- **A3. Provenance gains `"content"`, and the service gains `record()`.**
  A tuple joined to a row by subtitle content agreement (§ 6.3) is
  recorded on the row with provenance `content`. The atlas stays read-only
  toward every provider; it accepts facts from the one component that
  verifies subtitle content, through `record(episode_id, AtlasNumber)`.
- **A4. Column rule.** A provider is a column only if it has an editorial
  per-episode structure: `tvmaze` (spec), `addic7ed` (from gestdown),
  later `tvsubtitles`. Uploader-filed buckets (OpenSubtitles, subdl) are
  `declared` and never columns. `NumberingSource` grows `addic7ed`
  alongside `tvmaze`.
- **A5. Persistence split.** Database columns stay in memory and rebuild
  on restart, as the spec says. Content-joined cells cost quota and must
  not be lost: they persist with the subtitle cache entry that proved them
  and replay into the atlas on load. No DB tables in v1 still holds.
- **A6. Scene column carries `unverifiedSceneNumbering`.** Sonarr flags
  TheXEM rows it is unsure of; the column should not present them as
  native fact.
- **A7. Wording.** "Cross-source equality exists only as episode-id
  comparison" becomes "cross-source identity is established only by a join
  on independent evidence; the episode id is the row those joins land on".
  Same rule, stated as the mechanism rather than the key.

Nothing in the measurements contradicts the spec's join order or its
refusal to guess. TVmaze equalling TheXEM on American Dad is not a defect;
two columns agreeing is information.

## 6. Reference subtitles: the collated design

### 6.1 Source contract

One class per provider, all the same contract:

- `numbering_source`: the system the provider speaks (`addic7ed`,
  `tvsubtitles`, or `declared` for uploader-filed providers).
- `search(series, number_in_own_system, language) -> list[Candidate]`.
  `series` carries the external ids and the roster; the number is a full
  tuple in the provider's own system, or `None` where the provider is
  searched by title.
- `fetch(candidate) -> str`.
- cost class: free, or metered against a daily quota.

A `Candidate` carries: provider, the provider's tuple for it, a title if
the provider attaches one (page title or release name), uploader, provider
id or URL, and cost. It carries no belief about which roster row it is.

### 6.2 Asking in the provider's system

For roster row R and provider P: if the atlas holds P's tuple for R, ask
for that. Otherwise ask P for the digits of R's tvdb tuple as a hypothesis,
and on a series the atlas reports as misaligned, for each tuple in
`hypotheses()` as well. Nothing returned is bound to R until § 6.3.

### 6.3 Verification: binding content to a row

- **Title anchor.** A candidate's title matches R's roster title
  (normalised as in A2) and no other roster title: title-verified for R. It
  matches another roster row Y: re-filed as a candidate for Y, not
  discarded. This is the roadmap's refsub re-filing item.
- **Content agreement.** Two candidates with independent labels (different
  providers; provider and manual drop-in; provider and a title-verified
  candidate) agree above the threshold: bound to R as `certain`. One
  title-verified candidate alone: bound as `title-only`. Agreement with no
  title anywhere: a same-content cluster, kept unresolved for a later
  anchor.
- **Content-only voters.** Bazarr sidecars, embedded tracks, hash-matched
  uploads. They describe the file they came with, not the claimed episode,
  so they may raise certainty of a binding and never create one.
- **Recording.** A binding calls `atlas.record(R, (P, tuple),
  provenance="content")`. The next lookup for R on P asks the right number
  directly.

### 6.4 What a caller gets

The subtitle path plus provenance: sources, their tuples, similarity,
certainty (`certain`, `title-only`, `manual`). whisper-subs compares
against it as today; a judge can weight `title-only` below `certain`.
Absent any binding the service abstains, as now.

### 6.5 Cache

Generation `v3`. Entries are keyed by content hash; an index maps
`(tvdb id, episode id, language)` to entries with their certainty and
provenance. Manual drop-ins are served first and exempt from verification,
as today. Deleting job rows never re-spends quota (backlog item 7).
Negative results (searched, nothing bindable) cache with a TTL.

### 6.6 Providers, in build order

1. gestdown, first: free, titled where addic7ed has titles, no file needed.
2. OpenSubtitles.com, kept: search is unmetered, downloads are the quota.
3. subdl, podnapisi, tvsubtitles, each after a live probe on the same
   two rows as § 2.

Bazarr is out of the fetch path (§ 4).

### 6.7 Unchanged

Language order and per-language exhaustion; the never-raise contract;
manual drop-in precedence; whisper-subs asking in tvdb tuples from the
roster, since the roster is where its candidates come from.

## 7. Sequencing

1. Atlas v1 as specified, with A1, A2, A6, A7 folded in and A3's
   `record()` present but unused.
2. Reference subtitles: source contract, gestdown, verifier, cache v3,
   provenance on the result.
3. `record()` wiring, persistence of content cells (A5), re-filing.
4. Judge prior from `alignment()`; evaluate-harness `tvmaze:` and
   `addic7ed:` expectations; further providers.

## 8. Open questions

- The agreement measure and threshold. Token-set Jaccard separated 0.89
  from 0.23 on one pair; shingles or time-aligned windows may separate
  better on short or heavily-edited subtitles. Calibrate on the American
  Dad S05 ground truth.
- gestdown rate limits, and what fraction of library episodes it titles.
- Whether `addic7ed` numbering is consistent enough across shows to be one
  column, or needs the same per-series treatment as scene.
- Reporting Bazarr's wrong sidecars, or leaving them.
- A production-code column: needs a TVDB v4 or TMDB key, and only confirms
  database-to-database joins.
