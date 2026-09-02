# Numbering atlas: per-series cross-database episode-numbering alignment

## Goal

A per-series service that loads every numbering system we have data for,
aligns them per episode, and answers three questions no single source can:

1. What episode-ids could this `(source, season, episode)` mean? (lookup)
2. What could this *contextless* number mean across all known systems?
   (hypothesis sets — the disambiguation that motivated the design:
   `docs/ROADMAP.md` § Numbering atlas)
3. How aligned are this series' numbering systems overall? (the per-series
   confusion measurement a judge can use as a prior)

v1 delivers the service, its `SeriesContext` exposure, and its types. The
three consumers named on the roadmap (declared-number cross-check prior,
refsub re-filing, expectation-source resolution in the evaluate harness)
are explicitly follow-ups; this spec defines the API they call, not their
integration.

## Constraints carried in from settled decisions

- **Service, not expert** (`docs/ROADMAP.md`): experts identify a file
  from assets; the atlas computes series-level reference data with no
  file involved. Shape and lifecycle mirror `RefSubService`.
- **In-app, extraction-ready seam**: no standalone deployment; the module
  boundary is the seam (roadmap's deployment-shape decision).
- **Mappings, not metadata**: atlas rows hold numbers, ids, and join
  provenance — never provider titles/synopses beyond what joining needs
  transiently. (Licensing constraint; keeps rows extractable to a future
  shared service.)
- **Numbering invariant** (`CLAUDE.md`): every number in and out is
  source-typed; cross-source equality exists only as episode-id
  comparison. The atlas is a *second sanctioned conversion point*
  alongside `normalize.py`: normalize maps sources Sonarr itself carries
  (tvdb/scene/absolute/tmdb-as-tvdb); the atlas maps sources that need
  external fetches. Neither ever compares raw numbers across sources.

## Data sources (v1 columns)

Verified live 2026-09-03 (`docs/integrations.md` § Numbering databases):

1. **tvdb** — Sonarr roster (`season_number`/`episode_number`). Zero
   fetches; the spine of the table (rows are keyed by Sonarr episode-id).
2. **scene** — Sonarr's TheXEM fields (`scene_season_number`/
   `scene_episode_number`/`scene_absolute_episode_number`), nullable.
3. **absolute** — Sonarr's `absolute_episode_number`, nullable.
4. **tvmaze** — aired/broadcast order. Fetched:
   `GET /lookup/shows?thetvdb=<id>` (fallback `?imdb=`), then
   `GET /shows/<id>/episodes`. Joined to the spine on **normalized title,
   then air date** (title match wins; date breaks title ties; an episode
   matching neither is a recorded gap, never a guess). Free, no auth;
   requests go through one client with modest pacing; failures degrade to
   a Sonarr-only atlas with `degraded=True`, never an error to callers.

TMDB and AniDB are out of v1 (roadmap inclusion criteria stand).

## Types

`impostarr/numbering.py` grows:

- `NumberingSource` += `"tvmaze"`. It is **not** added to
  `ResolvableSource` — that alias means "resolvable by `normalize.py`
  from Sonarr fields alone" (rename it `SonarrResolvableSource` in this
  change to say so). Atlas-resolvable sources are the atlas's own
  concern; the two sets overlap but are not equal.

New module `impostarr/atlas.py`:

```python
class AtlasEntry(BaseModel):      # one spine row
    episode_id: int               # Sonarr episode id (the comparison key)
    numbers: dict[NumberingSource, EpisodeNumbering]  # absent = gap
    join_provenance: dict[NumberingSource, Literal["native", "title", "airdate"]]

class SeriesAtlas(BaseModel):
    series_id: int
    entries: list[AtlasEntry]
    degraded: bool                # external column(s) failed to load
    gaps: dict[NumberingSource, int]  # spine rows that source didn't cover

    def lookup(self, n: EpisodeNumbering) -> frozenset[int]: ...
        # episode-ids that source's column maps that number to (usually
        # size 1; 0 = that source doesn't know it)
    def hypotheses(self, season: int, episode: int) -> dict[NumberingSource, frozenset[int]]: ...
        # the contextless-number expansion: what each system would mean
    def ambiguity(self, season: int, episode: int) -> int: ...
        # len of the union of hypotheses minus 1; 0 = all systems agree
    def alignment(self) -> float: ...
        # fraction of spine rows where every present column agrees
```

`lookup` on a `"declared"`-source number raises `ValueError`: declared
numbers have no column and never resolve (invariant). `alignment()` is
the judge-prior scalar; `ambiguity()` the per-number one.

## Service

```python
class NumberingAtlasService:
    def __init__(self, http: httpx.AsyncClient) -> None: ...
    async def get(self, series: dict, episodes: list[dict]) -> SeriesAtlas: ...
```

- Inputs are the already-fetched Sonarr series/episodes dicts (the same
  ones `SeriesContext` carries) — the atlas never talks to Sonarr itself.
- Cached in-memory per series id for the service's lifetime, alongside
  the existing series-context cache (same invalidation story: process
  restart). No DB tables in v1; the mappings-not-metadata constraint is
  what keeps adding persistence later cheap.
- Never raises to callers: any tvmaze failure logs and yields the
  Sonarr-only atlas with `degraded=True` (mirrors `RefSubService`'s
  never-raise contract).

Exposure: `SeriesContext` gains an `atlas` field (populated in
`pipeline._get_series_context`, excluded from serialization like
`refsubs`), so experts/judges/harness reach it the same way they reach
refsubs. Court documents never reference the atlas directly — it is
context, not a node.

## Join rules (tvmaze → spine)

- Title normalization: lowercase, strip punctuation/whitespace (the
  `_title_tokens` treatment in `refsubs.py`, factored to a shared helper).
- Pass 1: unique normalized-title matches.
- Pass 2: among the unmatched remainder, exact air-date matches (date
  only, provider timezones make times unreliable).
- Anything still unmatched on either side: gap, counted in `gaps`,
  logged at debug with both sides' labels. **No positional/ordinal
  fallback** — guessing by position is exactly the cross-source
  comparison the invariant forbids.
- A tvmaze episode matching *multiple* spine rows (title collisions,
  e.g. "Pilot" specials): dropped as unmatchable, counted as a gap —
  never assigned to all of them.

## Error handling

- tvmaze HTTP failure / show not found / zero joins: degraded atlas,
  logged once per series per process.
- Malformed Sonarr episode dicts (missing fields): that row joins by
  what's present; missing native numbers are themselves gaps.
- The service is read-only everywhere: no writes to DB, disk, or Sonarr.

## Testing

- Join rules: unit tests over fixture rosters — aligned show (ambiguity
  0 everywhere), American Dad-shaped show (tvmaze season offset vs tvdb;
  assert `hypotheses`/`ambiguity`/`alignment` report the confusion),
  title collisions, date-only matches, gaps on both sides.
- Service: respx-mocked tvmaze (fixtures mirror the live payloads
  recorded in `docs/integrations.md`), cache behavior, degraded path,
  never-raise.
- Types: `lookup` refusing `"declared"`; `SonarrResolvableSource` rename
  keeping `normalize.py`/`plugins.base` behavior byte-identical
  (existing tests are the guard).
- No live-network tests; live verification stays a documented manual step
  per the integrations-doc convention.

## Follow-ups (out of v1, integration points defined above)

- Judge prior: a judge reading `atlas.alignment()`/`ambiguity()` to
  weight declared-number agreement per series.
- Refsub re-filing: `refsubs.py` using `lookup` on release-string numbers
  to cache a wrong-bucket subtitle under the episode it actually is.
- Evaluate-harness expectation sources: `--expect tvmaze:S5E16` resolved
  via `lookup` (the harness spec's "unresolvable source" error retires
  for atlas-known sources).
- TMDB/AniDB columns; persistence of atlas rows toward the shared
  identification database.
