# maparr: one reference point for every way an episode is named

Status: draft for review, 2026-09-03. Supersedes
`docs/specs/2026-09-03-numbering-atlas-design.md` (the in-app atlas) and
§ 5 and § 6 of `docs/specs/2026-09-03-episode-identity-collation.md`. The
measurements in the collation's § 2 to § 4 are the evidence this design
rests on and stay where they are.

## 1. The problem

The same episode is named and numbered differently by every party that
touches it. Measured across the 205 series in this library: 27% of series
carry a different `SxxEyy` label for the same episode between TVDB and
TVmaze, 6% differ in aired order, and on a show like American Dad every
episode after season 1 is off by one season between the two. Subtitle
providers add their own conventions: addic7ed has an editorial numbering
per show, OpenSubtitles files uploads under whatever the uploader claimed.
Sonarr assigns its own ids per instance and numbers by TVDB.

Every failure this project has hit in identification traces to one party's
number being read as another party's: a reference subtitle cached under the
wrong episode for a whole season, a wrong-episode sidecar Bazarr installed
at score 92.78%, an LLM's declared number compared against a roster in a
different convention.

Impostarr's job is content identification: is this file the episode it is
labelled as. It should not also carry the knowledge of how eleven databases
number a show. maparr takes that knowledge out of Impostarr into a service
whose only job is to answer: for this episode, what are all the ways it is
named, numbered and found.

## 2. What maparr is and is not

maparr is a lookup service. For a show or an episode it returns one
document listing every identifier, every numbering and every resource link
it knows for that item across every database and catalogue it reads.

maparr knows nothing about files, media, subtitle content, transcripts or
verdicts. It has no write API for consumers. It is a function of the
listings it reads plus one persisted table, the ids it has minted. It can
be rebuilt from its sources at any time and the ids survive the rebuild.

## 3. Documents

### 3.1 Episode

```json
{
  "id": 26,
  "show": 4,
  "numbering": "tvdb",
  "season": 5,
  "episode": 16,
  "absolute": 74,
  "title": "Delorean Story-An",
  "synopsis": "Stan and Steve build a DeLorean.",
  "air_date": "2009-04-19",
  "production_code": "4AJN09",
  "runtime": 24,
  "aka": [
    {"season": 5, "episode": 16},
    {"season": 4, "episode": 16}
  ],
  "alt": {
    "tvdb":      {"id": 560991, "season": 5, "episode": 16, "url": "https://thetvdb.com/series/american-dad/episodes/560991"},
    "tvmaze":    {"id": 14200,  "season": 4, "episode": 16, "url": "https://www.tvmaze.com/episodes/14200/american-dad-4x16-delorean-story-an"},
    "scene":     {"season": 4, "episode": 16},
    "wikipedia": {"season": 5, "episode": 16, "url": "https://en.wikipedia.org/wiki/American_Dad!_season_5"},
    "addic7ed":  {"season": 5, "episode": 16},
    "sonarr":    {"main": {"id": 699}}
  },
  "resources": {
    "subtitles": {
      "addic7ed": [
        {"language": "en", "url": "https://api.gestdown.info/subtitles/get/03252928-d96f-4daa-a37c-5f250a677022/5/16/English"}
      ],
      "opensubtitles": [
        {"language": "en", "url": "https://api.opensubtitles.com/api/v1/subtitles?parent_imdb_id=397306&season_number=5&episode_number=16&languages=en"},
        {"language": "en", "url": "https://api.opensubtitles.com/api/v1/subtitles?parent_imdb_id=397306&season_number=4&episode_number=16&languages=en"}
      ]
    }
  }
}
```

Rules:

- `id` and `show` are maparr ids (§ 5).
- `numbering` names the lane the top-level `season` and `episode` are
  expressed in. It is chosen by preference order `tvdb`, `anidb`,
  `tvmaze`: the first of those the item has. `season` and `episode` are
  `null` when the lane numbers by absolute only. `absolute` is the aired
  order count and is always present.
- `title`, `synopsis`, `air_date`, `production_code`, `runtime` are
  top-level values taken from the lane's source, falling back to any
  source that has them.
- `aka` is the distinct `(season, episode)` pairs across every system in
  `alt`, in the order first seen. It is the collapse of the differing
  numberings and the field a consumer queries to learn what a bare number
  can mean on this show.
- `alt` holds one entry per system that knows the item: the system's own
  id where it has one, its `season`/`episode` or `absolute`, and a link
  where the system has a page. Sonarr entries are keyed by instance name.
  A system that does not know the item is absent, not `null`.
- `resources` holds links to things about the item that are not
  numberings, grouped by kind then provider. `subtitles.<provider>` is a
  list of `{language, url}`. For a provider with an editorial listing
  (addic7ed via gestdown) the link is the item's page. For a provider that
  files uploads by declared number (OpenSubtitles) the links are one search
  per `aka` pair, because that is where uploads for this item sit. maparr
  says where to look; what is found there is the consumer's problem.
- There is no field for "which other items this one is confusable with".
  That is a query on `aka` (§ 4).

### 3.2 Show

```json
{
  "id": 4,
  "numbering": "tvdb",
  "title": "American Dad!",
  "year": 2005,
  "synopsis": "...",
  "episodes": 401,
  "alt": {
    "tvdb":     {"id": 73141, "url": "https://thetvdb.com/series/american-dad"},
    "tvmaze":   {"id": 215,   "url": "https://www.tvmaze.com/shows/215/american-dad"},
    "imdb":     {"id": "tt0397306", "url": "https://www.imdb.com/title/tt0397306/"},
    "tmdb":     {"id": 1433},
    "addic7ed": {"id": "03252928-d96f-4daa-a37c-5f250a677022"},
    "sonarr":   {"main": {"id": 4}}
  }
}
```

## 4. API

```
GET /api/v1/show/{id}
GET /api/v1/show/?query=<json>
GET /api/v1/show/{id}/episode/
GET /api/v1/show/{id}/episode/{id}
GET /api/v1/show/{id}/episode/?query=<json>
```

- `query` is a JSON object, URL-encoded. It is a partial document: every
  leaf in it must equal the same leaf in a candidate document for the
  candidate to match. Terms are ANDed. The result is always an array,
  empty when nothing matches, never an error for "not found".
- Any path in the document is queryable: `{"alt":{"sonarr":{"main":{"id":699}}}}`,
  `{"alt":{"tvdb":{"id":560991}}}`, `{"aka":{"season":5,"episode":16}}`,
  `{"title":"Bully for Steve"}`, `{"air_date":"2009-04-19"}`. A term on an
  array field (`aka`) matches when any element matches.
- `episode/` with no query lists the show's episodes in aired order,
  specials excluded; `?specials=true` includes them.
- Seasons have no place in the URL structure.
- Authentication: `X-Api-Key` header. Responses are plain JSON documents
  and arrays, no envelope. Unknown `{id}` is 404. A merged id (§ 5)
  redirects with 301 to the surviving id.

## 5. Ids

maparr mints integer ids for shows and episodes. An id is assigned when a
listing first produces an item that joins to nothing already known, and is
persisted. The id table is the one thing maparr is not a pure function of.

When a later join proves two ids name one episode, the younger id becomes
an alias of the older: the path redirects, and query results carry the
surviving id. A consumer that stored the younger id is never stranded.

External ids are values in `alt`, never path ids. Sonarr's ids are per
instance and so cannot be the path id across several instances; TVDB's ids
are absent for items outside TVDB (AniDB-only anime); a typed alias in the
path would only restate `query`. The path id is maparr's own.

## 6. Sources, joins, refresh

### 6.1 Sources in v1

| source | gives | how read |
|---|---|---|
| Sonarr, each configured instance | show and episode ids per instance; tvdb ids, season/episode, absolute, TheXEM scene numbers with `unverifiedSceneNumbering`; title, synopsis, local `airDate`, runtime; series imdb and tmdb ids | polled like any arr companion; the `tvdb` and `scene` columns come from here, maparr never calls TVDB |
| TVmaze | show id and link, per-episode id, aired-order season/number, airdate, name | `lookup/shows?thetvdb=`, `shows/{id}/episodes`; CC BY-SA, 20 calls per 10 s |
| gestdown (addic7ed) | show id, per-episode season/episode and title where addic7ed has a title, subtitle page links | `shows/external/tvdb/{id}`, `subtitles/get/{show}/{S}/{E}/{lang}`; no auth, no quota |
| OpenSubtitles | nothing read; the resource links are constructed from the show's imdb id and the item's `aka` pairs | |

Later, on the same join rules: Wikipedia episode tables (production codes),
TMDB (non-commercial terms, 6-month cache limit), AniDB (registration,
strict rate limits; the numbering authority for anime and a lane
candidate), tvsubtitles.net (editorial pages with titles).

### 6.2 Joins

Every source's listing is joined to the show's existing episodes:

1. Pass 1: one-to-one matches on normalised title. A title that appears more
   than once on either side is excluded from this pass.
2. Pass 2: among what pass 1 left, one-to-one matches on air date, the local
   broadcast date on both sides. A date shared by more than one episode on
   either side is excluded.
3. Unmatched entries on the source side become new episodes (with a new id)
   only when the source is a lane candidate (`tvdb`, `anidb`, `tvmaze`);
   otherwise they are recorded as the source's extras for that show.
   Unmatched episodes on maparr's side simply lack that system in `alt`.
4. No positional or ordinal fallback, ever. Guessing by position is the
   cross-source comparison this service exists to prevent.

Title normalisation: lowercase; drop punctuation; drop a leading article;
canonicalise part markers so `(1)`, `Part I`, `Part 1`, `Pt. 1` are one
token. Same-day two-parters (15 series in this library) join on neither
pass without the last rule.

Conflicts are kept, not resolved: a system that maps one position to two
episodes, or an episode with no position in a system that should have one,
is visible on the documents (as duplicate `alt` values, or absence) and in
maparr's own logs. Nothing is invented to paper over them.

### 6.3 Refresh

- Sonarr instances are polled on an interval (default 15 minutes) and a
  show unknown to maparr that appears in a query is built on demand: the
  query's Sonarr instance and id identify the show, Sonarr supplies the
  spine, then TVmaze and gestdown are joined.
- TVmaze and gestdown are re-read per show on a longer interval (default
  weekly) and when Sonarr reports the show changed.
- A refresh replaces a system's entries for the show. History of
  renumbering is out of v1 (§ 11).

## 7. Touchpoints with Impostarr

Impostarr stores maparr ids and nothing else from maparr. It caches no
maparr documents: maparr is local and answers in milliseconds, so Impostarr
asks at the moment it needs an answer. Impostarr displays and reasons about
numbers in the lane of its own source Sonarr instance,
`alt.sonarr.<instance>`, and treats every other numbering as maparr's
business.

| # | moment | Impostarr code | call | Impostarr stores or does |
|---|---|---|---|---|
| 1 | discovery: a Sonarr history record or library walk yields a Sonarr episode file with Sonarr episode ids | `discovery.py` | `show/?query={"alt":{"sonarr":{"<instance>":{"id":<series>}}}}` then `episode/?query={"alt":{"sonarr":{"<instance>":{"id":<episode>}}}}` per episode id | `files.episode_ids` become maparr ids; `files.episode_file_id` stays Sonarr's, it is the file's identity in Sonarr. An id maparr cannot resolve is a discovery error, not a job |
| 2 | series context for a job | `pipeline._get_series_context` | `show/{id}`, `show/{id}/episode/` | `SeriesContext.series` and `.episodes` are maparr documents. The in-process memo may stay as an optimisation; it holds nothing Impostarr derived |
| 3 | the claim | `pipeline._build_claimed_ident` | none beyond 2 | `ClaimedIdent` carries maparr ids plus the Sonarr-lane `season`/`episodes` for display, read from `alt.sonarr.<instance>` |
| 4 | candidate generation | `impostarr_expert_whisper_subs` | `show/{id}/episode/` (adjacent items around the claimed id, by radius) and `episode/?query={"aka":{...}}` for each claimed pair | candidate maparr ids; the plugin stops computing distance over `episode_number` |
| 5 | reference subtitles for a candidate | `refsubs.py` | `episode/{id}` → `resources.subtitles` | fetches each link with the provider client, verifies by title and content agreement as today, caches by maparr id, language and content hash. `refsubs.get()` takes a maparr id; the tvdb-only refusal and the `SxxEyy` cache path go |
| 6 | an expert produces a title or a number | `dag/executor.py` at the leaf boundary, replacing `normalize.py` | `episode/?query={"title":...}` or `{"aka":{...}}`, or `{"alt":{"<system>":{...}}}` when the expert names a system | `CandidateIdent` carries maparr ids; the claimed-key rule compares id sets exactly as now. An LLM's declared number is an `aka` query: every item it could mean, never a resolution |
| 7 | a human submits a verdict | `api/routes.py` verdict endpoint, `InspectModal` | the UI lists `show/{id}/episode/` for the picker; a typed number resolves through `aka` | `HumanIdent` carries maparr ids |
| 8 | inspect panel, queue labels | `web/src` via `api/routes.py` | `episode/{id}` for title and Sonarr-lane number, at render time | nothing stored; labels are never copied into Impostarr rows |
| 9 | remediation | `remediate.py` | `episode/{id}` → `alt.sonarr.<instance>.id` | remap imports to that Sonarr episode; replace blocklists and searches by it |
| 10 | dupe detection corpus | `pipeline.py` phash writes | none | `PhashCorpusEntry` keys on maparr id; `numbering_source` goes |
| 11 | evaluate harness expectations | `docs/specs/2026-09-03-evaluate-harness.md` | `episode/?query=` | `--expect tvdb:S05E16` becomes `{"alt":{"tvdb":{"season":5,"episode":16}}}`; `--expect maparr:26` is accepted directly; PASS/FAIL is a maparr-id-set comparison |
| 12 | startup | `main.py` | `GET /api/v1/show/?query={}` as a liveness check | maparr unreachable: workers do not start; `/status` reports it. Hard dependency, fail closed |

What leaves Impostarr: `impostarr/numbering.py`, `normalize.py`, the
`ResolvableSource` and `source` fields on `CandidateIdent`,
`ClaimedIdent`, `HumanIdent` and `PhashCorpusEntry`, the Sonarr roster in
`SeriesContext`, `_season_and_numbers`, and every provider-position rule in
`refsubs.py`. The expert plugin contract changes shape (ids in place of
numbers), so it is a contract version bump for external experts.

What stays in Impostarr unchanged in kind: every provider client that
fetches subtitle content, the title and content verification of what was
fetched, the content-hash cache, the never-raise contract, and every Sonarr
call that is about files rather than metadata: history, episode files,
manual import, blocklist, search.

## 8. Deployment

- One container beside Impostarr in its Helm chart and in `demo/`'s
  compose. SQLite on its own volume. Same image rules as Impostarr
  (`docs/docker-image.md`).
- maparr config: Sonarr instances (`name`, `url`, `api_key`), source
  toggles (`tvmaze`, `gestdown`), refresh intervals, database path, API
  key.
- Impostarr config gains `maparr: {url, api_key}`. There is no fallback
  mode without it.
- Stack: Python 3.12, FastAPI, SQLAlchemy 2, Alembic, `uv`, so the client
  conventions, the Docker rules and the skills lift across from Impostarr.
  A new repository under `~/ws/`.

## 9. Failure modes

- A source unreachable at refresh: the show keeps its last entries for that
  system and the refresh is retried on the next interval. Documents do not
  carry a stale flag in v1.
- A show a query names that Sonarr no longer has: 404 after the next
  Sonarr poll removes it; its episodes remain resolvable by id until then.
- A join that produces a conflict: both entries are kept (§ 6.2).
- maparr down: Impostarr fails closed (§ 7 row 12).

## 10. Licensing

- TVDB data reaches maparr only through Sonarr, under Sonarr's own
  arrangement. maparr never calls TVDB. Synopses and titles from that path
  are TVDB content and stay in the local instance; a hosted maparr would
  drop them.
- TVmaze is CC BY-SA: attribution in the document's `url` fields and in the
  README, and maparr's own data carries the licence forward.
- TMDB, when added, is non-commercial with a 6-month cache limit, so its
  entries refresh within that window.
- Positions and ids are facts; the table of them is the TheXEM position.

## 11. Out of v1

- History of renumbering (validity intervals on `alt` entries), so a 2012
  release can be read in 2012's TVDB numbering.
- Wikipedia, TMDB, AniDB, tvsubtitles sources.
- A UI beyond the API. The one screen worth having is the per-show grid,
  episodes by systems, gaps and conflicts visible.
- A hosted, community instance; the schema is mappings-only so a local
  instance could sync from one later.
- Bazarr or Sonarr consuming maparr. Nothing in the API is shaped for them
  beyond being plain.

## 12. Testing

- Join rules over recorded listings: an aligned show; American Dad
  (season offset between tvdb and tvmaze, scene equal to tvmaze); a
  same-day two-parter (`Emissary (1)` / `Emissary, Part I`); title
  collisions; date collisions; a source with extras.
- Query semantics: nested equality, array-any on `aka`, AND across terms,
  empty array on no match.
- Ids: persistence across a rebuild from the same listings; merge on a late
  join with the redirect and the surviving id in query results.
- Sources: respx-mocked Sonarr, TVmaze and gestdown from payloads recorded
  live (`docs/integrations.md`); refresh replacing a system's entries.
- No live-network tests; live verification is a documented manual step,
  as in Impostarr.
