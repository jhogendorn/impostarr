# maparr: one reference point for every way an episode is named

Status: draft for review, 2026-09-03. Supersedes
`docs/specs/2026-09-03-numbering-atlas-design.md` (the in-app atlas), § 5
of `docs/specs/2026-09-03-episode-identity-collation.md`, and the parts of
its § 6 that ask providers by number: the `search(series,
number_in_own_system, language)` signature of § 6.1 (a source fetches the
`resources` links maparr hands it), § 6.2 entirely, the `atlas.record()`
step of § 6.3 (maparr has no write API, § 2), the `(tvdb id, episode id,
language)` index of § 6.5 (keyed by maparr id now), and § 6.7's sentence
that whisper-subs asks in tvdb tuples from the roster (it asks by maparr
id, § 7 row 4). What stands in § 6 is the verification in § 6.3, the
certainty and provenance on the result in § 6.4, the content-hash cache
and manual drop-in precedence in § 6.5, and the provider order in § 6.6.
The measurements in the collation's § 2 to § 4 are the evidence this
design rests on and stay where they are, with one interpretation
superseded: § 2 and § 4 read gestdown's `5/16` answer as addic7ed
numbering equal to TVDB on that row; § 6.1 below records what the
listing actually shows.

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

Facts proved by content rather than read from a listing (a subtitle whose
text shows that addic7ed's `S05E16` page holds "Delorean Story-An") stay
with the consumer that proved them, in its own cache keyed by maparr id.
maparr says where to look; it never learns what was found there.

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
  "production_code": null,
  "runtime": 24,
  "aka": [
    {"season": 5, "episode": 16},
    {"season": 4, "episode": 16},
    {"season": 4, "episode": 9},
    {"absolute": 74}
  ],
  "alt": {
    "tvdb":      {"id": 560991, "season": 5, "episode": 16, "absolute": 74, "join": "spine", "url": "https://thetvdb.com/series/american-dad/episodes/560991"},
    "tvmaze":    {"id": 14200,  "season": 4, "episode": 16, "join": "title", "url": "https://www.tvmaze.com/episodes/14200/american-dad-4x16-delorean-story-an"},
    "scene":     {"season": 4, "episode": 16, "join": "spine", "unverified": false},
    "addic7ed":  {"season": 4, "episode": 9, "join": "title", "url": "https://api.gestdown.info/subtitles/get/03252928-d96f-4daa-a37c-5f250a677022/4/9/English"},
    "sonarr":    {"main": {"id": 699, "join": "spine"}}
  },
  "resources": {
    "subtitles": {
      "addic7ed": [
        {"language": "en", "url": "https://api.gestdown.info/subtitles/get/03252928-d96f-4daa-a37c-5f250a677022/4/9/English"},
        {"language": "en", "url": "https://api.gestdown.info/subtitles/get/03252928-d96f-4daa-a37c-5f250a677022/5/16/English"},
        {"language": "en", "url": "https://api.gestdown.info/subtitles/get/03252928-d96f-4daa-a37c-5f250a677022/4/16/English"}
      ],
      "opensubtitles": [
        {"language": "en", "url": "https://api.opensubtitles.com/api/v1/subtitles?parent_imdb_id=397306&season_number=5&episode_number=16&languages=en"},
        {"language": "en", "url": "https://api.opensubtitles.com/api/v1/subtitles?parent_imdb_id=397306&season_number=4&episode_number=16&languages=en"},
        {"language": "en", "url": "https://api.opensubtitles.com/api/v1/subtitles?parent_imdb_id=397306&season_number=4&episode_number=9&languages=en"}
      ]
    }
  }
}
```

Rules:

- `id` and `show` are maparr ids (§ 5).
- `numbering` names the lane the top-level `season`, `episode` and
  `absolute` are expressed in. It is a property of the show (§ 3.2),
  chosen once by preference order `tvdb`, `anidb`, `tvmaze`: the first of
  those the show has. Every episode of a show is expressed in the show's
  lane, so the top-level numbers of one show's episodes never mix lanes.
  A number the lane does not supply is `null`: `season` and `episode`
  when the lane numbers by absolute only, `absolute` when the lane has no
  absolute number for the item. maparr never derives an absolute number
  from position (collation § 3).
- `title`, `synopsis`, `air_date`, `production_code`, `runtime` are
  top-level values taken from the lane's source, falling back to any
  source that has them, `null` when none does. No v1 source supplies a
  production code (§ 6.1); the field is in the shape so consumers need
  not change when Wikipedia or TMDB arrive (§ 11).
- `aka` is the distinct numberings across every system in `alt`, in the
  order first seen: `{season, episode}` pairs and `{absolute}` values as
  separate elements. It is the collapse of the differing numberings and
  the field a consumer queries to learn what a bare number can mean on
  this show, a seasonless "episode 74" included.
- `alt` holds one entry per system whose listing joined to the item
  (§ 6.2): the system's own id where it has one, its `season`/`episode`
  and/or `absolute`, a link where the system has a page, and `join`, the
  mechanism that put the entry on this row: `spine` when the entry
  arrived on the listing that minted the row (Sonarr in v1, which carries
  `tvdb`, `scene` and its own id together), else `id`, `title` or `date`
  for pass 0, 1 or 2 of § 6.2. `join` is what a consumer weighs an entry
  by: an id join is exact, a title join is strong, a date join is the
  weakest, since dates collide and on 7% of series TVDB's order is not
  air order (collation § 3). It is also how a wrong or missing entry is
  explained from the document alone. Sonarr
  entries are keyed by instance name and carry the id only: Sonarr is a
  handle, not a numbering, since its numbers are TVDB's and appear as the
  `tvdb` entry. `scene` carries `unverified: true` when Sonarr flags the
  TheXEM row as `unverifiedSceneNumbering` (collation A6); the numbers
  are still recorded, the flag is provenance for the consumer to weigh. A
  system that does not know the item, or whose listing did not join to
  it, is absent, not `null`; absence never means "the same number as the
  lane".
- `resources` holds links to things about the item that are not
  numberings, grouped by kind then provider. `subtitles.<provider>` is a
  list of `{language, url}`. For a provider present in `alt` the first
  link is the item's own page. A provider that accepts uploads at
  uploader-declared positions adds one search per `aka` pair after it,
  because that is where stray material for this item can sit:
  OpenSubtitles entirely, and addic7ed outside its editorial listing
  (gestdown's per-episode endpoint answers a position its season listing
  lacks with the strays filed there and title `N/A`; American Dad `5/16`
  holds one such upload, verified live 2026-09-03). maparr says where to
  look; what is found there is the consumer's problem.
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
    "tvdb":     {"id": 73141, "join": "spine", "url": "https://thetvdb.com/series/american-dad"},
    "tvmaze":   {"id": 215,   "join": "id", "url": "https://www.tvmaze.com/shows/215/american-dad"},
    "imdb":     {"id": "tt0397306", "join": "spine", "url": "https://www.imdb.com/title/tt0397306/"},
    "tmdb":     {"id": 1433, "join": "spine"},
    "addic7ed": {"id": "03252928-d96f-4daa-a37c-5f250a677022", "join": "id"},
    "sonarr":   {"main": {"id": 4, "join": "spine"}}
  }
}
```

## 4. API

```
GET /api/v1/health
GET /api/v1/show/{id}
GET /api/v1/show/?query=<json>
GET /api/v1/show/{id}/episode/
GET /api/v1/show/{id}/episode/?query=<json>
GET /api/v1/episode/{id}
GET /api/v1/episode/?query=<json>
```

- `query` is a JSON object, URL-encoded. It is a partial document: every
  leaf in it must equal the same leaf in a candidate document for the
  candidate to match. Terms are ANDed. The result is always an array,
  empty when nothing matches, never an error for "not found". An empty
  query matches every document; it is a listing, not a health check.
- Any path in the document is queryable: `{"alt":{"sonarr":{"main":{"id":699}}}}`,
  `{"alt":{"tvdb":{"id":560991}}}`, `{"aka":{"season":5,"episode":16}}`,
  `{"aka":{"absolute":74}}`, `{"title":"Bully for Steve"}`,
  `{"air_date":"2009-04-19"}`. A term on an array field (`aka`) matches
  when any element matches. A `title` term compares under the § 6.2
  normalisation, so `the delorean story-an` finds `Delorean Story-An`;
  every other leaf compares exactly.
- `episode/` with no query lists the show's episodes in aired order,
  specials excluded; `?specials=true` includes them. A special is an item
  whose lane season is 0, or on TVmaze an item with no episode number.
- Episode ids are global (§ 5), so `episode/{id}` needs no show in the
  path, and `episode/?query=` searches every show: it is how a Sonarr
  episode id or a TVDB episode id resolves without first finding the
  show. `show/{id}/episode/?query=` is the same query confined to one
  show. Seasons have no place in the URL structure.
- `health` answers 200 once the database is open and the last poll of
  every configured Sonarr instance succeeded, with the per-instance poll
  age in the body; it reads no listing and never builds a show.
- Authentication: `X-Api-Key` header. Responses are plain JSON documents
  and arrays, no envelope. Unknown `{id}` is 404. A merged id (§ 5)
  redirects with 301 to the surviving id.

## 5. Ids

maparr mints integer ids for shows and episodes. An id is assigned when a
listing first produces an item that joins to nothing already known, and is
persisted. The id table is the one thing maparr is not a pure function of.
Ids are global: an episode id identifies the episode without its show.

In v1 only Sonarr listings mint episode ids. TVmaze and gestdown entries
that join to no episode are recorded as that system's extras for the show
(§ 6.2) and get no id. Two reasons. The probe joined 97% of rows
(collation § 3), so letting every lane mint would create one phantom
episode per unjoined row, about 480 across this library, each answering
`aka` queries as if it were a real alternative. And it removes merges from
v1: Sonarr instances join to each other on TVDB episode ids (§ 6.2 pass
0), never by title, so two Sonarr listings cannot mint twice for one
episode. Minting from a second lane arrives with AniDB, and with it the
merge rule below, whose redirect mechanism ships in v1 so consumers code
against it from the start.

When a later join proves two ids name one episode, the younger id becomes
an alias of the older: the path redirects with 301, and query results
carry the surviving id. A survivor is never itself aliased to a younger
id, so a chain of redirects always ends at the oldest. A consumer that
stored the younger id is never stranded, provided it reads stored ids
back through `episode/{id}` before comparing them (§ 7).

External ids are values in `alt`, never path ids. Sonarr's ids are per
instance and so cannot be the path id across several instances; TVDB's ids
are absent for items outside TVDB (AniDB-only anime); a typed alias in the
path would only restate `query`. The path id is maparr's own.

## 6. Sources, joins, refresh

### 6.1 Sources in v1

| source | gives | how read |
|---|---|---|
| Sonarr, each configured instance | show and episode ids per instance; series and per-episode tvdb ids, season/episode, absolute, TheXEM scene numbers with `unverifiedSceneNumbering`; title, synopsis, local `airDate`, runtime; series imdb and tmdb ids | polled like any arr companion; the `tvdb` and `scene` columns come from here, maparr never calls TVDB |
| TVmaze | show id and link, per-episode id, aired-order season/number, airdate, name | `lookup/shows?thetvdb=`, `shows/{id}/episodes`; CC BY-SA, 20 calls per 10 s |
| gestdown (addic7ed) | show id and its season list; per-season editorial listing with title, season, number and every version per episode; subtitle page links | `shows/external/tvdb/{id}` for the show, `shows/{show}/{season}/{language}` per season for the listing (verified live 2026-09-03: American Dad 21 seasons, every listed episode titled, 21 calls per language per refresh); `subtitles/get/{show}/{S}/{E}/{lang}` is a resource link only, never a listing read; no auth, no quota |
| OpenSubtitles | nothing read; the resource links are constructed from the show's imdb id and the item's `aka` pairs | |

maparr has its own Sonarr client and models; nothing is shared with
Impostarr's `sonarr/types.py`, whose `Episode` carries none of `airDate`,
`runtime` or `unverifiedSceneNumbering`.

addic7ed's numbering is its own convention, not a copy of anyone's.
Verified live 2026-09-03: its American Dad season 4 runs 22 episodes from
TVDB's S05E01 through S06E09, so "Delorean Story-An" is addic7ed `4x9`
against TVDB `S05E16`, TVmaze and scene `4x16`; its season 5 starts at
TVDB's S06E11. It joins on title (pass 1): the listing spells `Delorean
StoryAn` and `Bully for Steeve`, so the first joins under normalisation
and the second does not, and that row simply lacks `addic7ed` in `alt`.
gestdown has no air dates, so pass 2 never applies to it. The collation's
§ 2 and § 4 observation that `5/16` answered with title `N/A` was the
per-episode endpoint serving a stray upload at a position outside the
editorial listing; it is not evidence about the listing.

Later, on the same join rules: Wikipedia episode tables (production codes),
TMDB (non-commercial terms, 6-month cache limit), AniDB (registration,
strict rate limits; the numbering authority for anime and a lane
candidate), tvsubtitles.net (editorial pages with titles).

### 6.2 Joins

Every source's listing is joined to the show's existing episodes:

1. Pass 0: exact matches on a shared external id. Sonarr episodes carry
   TVDB episode ids, so a second Sonarr instance's listing joins on those
   and never reaches the title pass. Shows join the same way, on the TVDB
   series id Sonarr, TVmaze (`externals.thetvdb`) and gestdown
   (`shows/external/tvdb`) all carry.
2. Pass 1: among what pass 0 left, one-to-one matches on normalised title.
   A title that appears more than once on either side is excluded from
   this pass.
3. Pass 2: among what pass 1 left, one-to-one matches on air date, the local
   broadcast date on both sides. A date shared by more than one episode on
   either side is excluded.
4. Unmatched entries on the source side become new episodes (with a new id)
   only when the source is a minting lane (Sonarr in v1, AniDB later, § 5);
   otherwise they are recorded as the source's extras for that show.
   Unmatched episodes on maparr's side simply lack that system in `alt`.
5. No positional or ordinal fallback, ever. Guessing by position is the
   cross-source comparison this service exists to prevent.

Each pass stamps its name on the `alt` entry it produces (`join`, § 3.1);
entries carried by the minting listing are `spine`. Show-level entries
join on ids, so in v1 every show `alt` entry is `spine` or `id`.

Title normalisation: lowercase; drop punctuation; drop a leading article;
canonicalise part markers so `(1)`, `Part I`, `Part 1`, `Pt. 1` are one
token. Same-day two-parters (15 series in this library) join on neither
pass without the last rule.

Conflicts are kept, not resolved: a system that maps one position to two
episodes, or an episode with no position in a system that should have one,
is visible on the documents (as duplicate `alt` values, or absence) and in
maparr's own logs. A two-parter one system lists as one episode and
another as two (collation § 3) joins on neither pass: the single row lacks
the other system, the two rows are that system's extras. Nothing is
invented to paper over them.

### 6.3 Refresh

- Sonarr instances are polled on an interval (default 15 minutes): every
  series and its episodes are re-read in full, cheap because Sonarr is
  local, and maparr diffs each read against its previous one to notice a
  changed show. Sonarr has no changed-since API.
- A show unknown to maparr that appears in a query is built on demand: the
  query's Sonarr instance and id identify the show, Sonarr supplies the
  spine, then TVmaze and gestdown are joined. Builds are serialised per
  (instance, Sonarr series id), so two concurrent queries for one unknown
  show build it once. A query is the only read with a side effect, and
  the side effect is bounded by what Sonarr has.
- TVmaze and gestdown are re-read per show on a longer interval (default
  weekly) and when a Sonarr poll shows the show's episode list changed.
- A refresh replaces a system's entries for the show. History of
  renumbering is out of v1 (§ 11).

## 7. Touchpoints with Impostarr

Two id spaces meet in Impostarr, and the boundary between them is fixed:

- Sonarr ids are the file's identity in Sonarr. `files.series_id`,
  `files.episode_ids` and `files.episode_file_id` stay what discovery
  captured from Sonarr, and every Sonarr call about the file (episode
  files, manual import, blocklist, search) uses them directly. Nothing
  reasons about them.
- maparr ids are what Impostarr reasons with. The claim, every candidate,
  every human verdict, every ruling, every remediation target and every
  phash corpus row carries maparr ids, resolved from the file's Sonarr ids
  at the start of each job (row 3) and stored on the verdict, never on the
  file. No existing column changes meaning, so no migration rewrites
  data; the verdict and corpus tables gain columns.
- A stored maparr id is read back through `episode/{id}` before it is
  compared, displayed or acted on; the 301 yields the survivor (§ 5). Ids
  obtained within one job run compare directly. Ruling trees are history
  and are never rewritten.
- Numbers travel inside Impostarr only as maparr document fragments
  (`alt.<system>` objects, which carry the system name), never as bare
  `season`/`episode` fields on an identity model. This is the numbering
  invariant in `CLAUDE.md` with the type moved out of the process; its
  wording becomes: an episode is a maparr id, a number is an `alt.<system>`
  entry read from a maparr document, and maparr is the one place numbers
  are converted.

Impostarr stores maparr ids, plus the external-id snapshot on corpus rows
(row 10), and nothing else from maparr. It caches no maparr documents:
maparr is local and answers in milliseconds, so Impostarr asks at the
moment it needs an answer. Impostarr displays numbers in the lane its
Sonarr instance displays, `alt.tvdb`, and treats every other numbering as
maparr's business; `alt.sonarr.<instance>` is the handle it acts through
(row 9), never a number.

| # | moment | Impostarr code | call | Impostarr stores or does |
|---|---|---|---|---|
| 1 | discovery: a Sonarr history record or library walk yields a Sonarr episode file with Sonarr episode ids | `discovery.py` | none | `files.*` stay Sonarr's, as today. Discovery never waits on maparr |
| 2 | series context for a job | `pipeline._get_series_context` | `show/?query={"alt":{"sonarr":{"<instance>":{"id":<series>}}}}`, then `show/{id}/episode/` | `SeriesContext.series` and `.episodes` are maparr documents; `SeriesContext.maparr` is the client handle experts resolve titles and numbers through (row 6). The in-process memo may stay as an optimisation with today's restart-only invalidation; it holds nothing Impostarr derived |
| 3 | the claim | `pipeline._build_claimed_ident` | `episode/?query={"alt":{"sonarr":{"<instance>":{"id":<episode>}}}}` per id in `files.episode_ids` | `ClaimedIdent` is `{show, episode_ids}` in maparr ids and nothing else; display reads `alt.tvdb`. An id maparr cannot resolve, or maparr unreachable, is a job error with the reason on the job: not a guess, not a discovery failure |
| 4 | candidate generation | `impostarr_expert_whisper_subs` | `show/{id}/episode/` (adjacent items around the claimed ids in aired order, by radius) | candidate maparr ids; the plugin stops computing distance over `episode_number` |
| 5 | reference subtitles for a candidate | `refsubs.py` | `episode/{id}` → `resources.subtitles` | fetches each link with the provider client, title-verifies against the document's `title` and the show's other titles as today, caches by maparr id, language and content hash. Content agreement between candidates is the collation's § 6.3 design and unchanged here. `refsubs.get()` takes a maparr id; the tvdb-only refusal and the `SxxEyy` cache path go |
| 6 | an expert names an episode | expert code, through `SeriesContext.maparr` | `episode/?query={"title":...}` or `{"alt":{"<system>":{...}}}` | `CandidateIdent` carries maparr ids only. An expert holding a title or a system-qualified number resolves it before emitting; `normalize.py` and the executor's normalize step go, and the claimed-key rule compares id sets exactly as now. A declared number with no system (an LLM's `S05E16`) is evidence, not a candidate: the expert may attach the `aka` hypothesis set to `evidence`, and never emits an id chosen from it |
| 7 | a human submits a verdict | `api/routes.py` verdict endpoint, `InspectModal` | the UI lists `show/{id}/episode/` for the picker; a typed number resolves through `show/{id}/episode/?query={"alt":{"tvdb":{...}}}` | `HumanIdent` carries maparr ids. A typed number is in the lane the UI displays, so it resolves there, never through `aka` |
| 8 | inspect panel, queue labels | `web/src` via `api/routes.py` | `episode/{id}` for `title` and the `alt.tvdb` number, at render time | nothing stored; labels are never copied into Impostarr rows |
| 9 | remediation | `remediate.py` | `episode/{id}` → `alt.sonarr.<instance>.id`, for every target id | `replace` blocklists and searches the file's own Sonarr episode ids (row 1, no maparr call). `remap` translates each target maparr id on the verdict to its Sonarr episode id and imports to that set; a target with no `alt.sonarr.<instance>` entry is a logged refusal, not an import |
| 10 | dupe detection corpus | `pipeline.py` and `api/routes.py` (`_write_phash_corpus_for_verdict`, the human path) | `episode/{id}` → `alt` | `PhashCorpusEntry` keys on maparr id and carries a snapshot of the item's `alt` external ids (`tvdb.id`, `tvmaze.id`), no numbers, so rows stay portable to another library (`docs/ROADMAP.md` § Shared identification database); `season`, `episodes` and `numbering_source` go |
| 11 | evaluate harness expectations | `docs/specs/2026-09-03-evaluate-harness.md` | `episode/?query=` | `--expect tvdb:S05E16` becomes `{"alt":{"tvdb":{"season":5,"episode":16}}}`; `--expect maparr:26` is accepted directly; PASS/FAIL is a maparr-id-set comparison |
| 12 | startup | `main.py` | `GET /api/v1/health` | maparr unreachable: workers do not start; `/status` reports it. Hard dependency, fail closed |

What leaves Impostarr: `impostarr/numbering.py`, `normalize.py` and the
executor's normalize step, the `source`, `season` and `episodes` fields on
`CandidateIdent`, `ClaimedIdent` and `HumanIdent`, the `season`,
`episodes` and `numbering_source` columns on `PhashCorpusEntry`, the
Sonarr roster in `SeriesContext`, `_season_and_numbers`, and every
provider-position rule in `refsubs.py`. The expert plugin contract changes
shape (ids in place of numbers), so it is a contract version bump for
external experts.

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
- maparr down at Impostarr startup: workers do not start (§ 7 row 12).
  Down while running: each job that reaches row 3 errors with the reason;
  discovery and the file rows are unaffected, and the jobs rerun once
  maparr answers.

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
  episodes by systems, cells coloured by `join`, gaps and conflicts
  visible.
- A hosted, community instance; the schema is mappings-only so a local
  instance could sync from one later.
- Bazarr or Sonarr consuming maparr. Nothing in the API is shaped for them
  beyond being plain.

## 12. Testing

- Join rules over recorded listings: an aligned show; American Dad
  (season offset between tvdb and tvmaze, scene equal to tvmaze); two
  Sonarr instances holding one show (pass 0, one id per episode); a
  same-day two-parter (`Emissary (1)` / `Emissary, Part I`); a two-parter
  listed as one episode by one system and two by another; title
  collisions; date collisions; a TVmaze extra that gets no id; the
  recorded American Dad gestdown seasons 4 to 6 (season boundaries
  matching no other system, `Delorean StoryAn` joining under
  normalisation, `Bully for Steeve` not joining and leaving its row
  without `addic7ed`); a stray upload at a position outside the listing
  appearing in `resources` and never in `alt`; every `alt` entry carrying
  the `join` of the pass that made it, `spine` for the minting listing.
- Query semantics: nested equality, array-any on `aka` for both element
  shapes, normalised `title`, AND across terms, empty array on no match,
  empty query as a listing.
- Ids: persistence across a rebuild from the same listings; the redirect
  and the surviving id in query results, driven by a synthetic alias row
  since no v1 source can produce one.
- Sources: respx-mocked Sonarr, TVmaze and gestdown from payloads recorded
  live (`docs/integrations.md`); refresh replacing a system's entries.
- No live-network tests; live verification is a documented manual step,
  as in Impostarr.
